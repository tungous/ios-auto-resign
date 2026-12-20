"""Automated unit tests for ios-auto-resign (Python 3.9+ stdlib only)."""

from __future__ import annotations

import os
import plistlib
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from resigner.config import (
    AppConfig,
    Config,
    NotificationConfig,
    load_config,
    load_secrets,
    save_config,
    save_secrets,
)
from resigner.discovery import (
    clean_user_path,
    detect_project,
    discover_embedded_extensions,
    parse_devicectl_json,
)
from resigner.launchd import build_calendar_intervals, render_plist_dict
from resigner.notify import dispatch_notifications
from resigner.profiles import (
    earliest_expiry,
    parse_mobileprovision,
    restore_profiles,
    stash_profiles,
)
from resigner.runner import diagnose_build_error, is_app_due


def _write_fake_profile(
    directory: Path,
    filename: str,
    bundle_id: str,
    team_id: str,
    created: datetime,
    expires: datetime,
    uuid: str = "11111111-2222-3333-4444-555555555555",
) -> Path:
    payload = plistlib.dumps(
        {
            "Name": f"iOS Team Provisioning Profile: {bundle_id}",
            "UUID": uuid,
            "TeamIdentifier": [team_id],
            "CreationDate": created.astimezone(timezone.utc).replace(tzinfo=None),
            "ExpirationDate": expires.astimezone(timezone.utc).replace(tzinfo=None),
            "IsXcodeManaged": True,
            "Entitlements": {
                "application-identifier": f"{team_id}.{bundle_id}",
                "com.apple.developer.team-identifier": team_id,
            },
        },
        fmt=plistlib.FMT_XML,
    )
    # Simulate CMS binary wrapper around embedded XML plist
    path = directory / filename
    path.write_bytes(b"\x30\x82\x01\x00FAKECMSHEADER" + payload + b"\x00FAKECMSTRAILER")
    return path


class TestProfiles(unittest.TestCase):
    def test_parse_and_earliest_expiry_across_app_and_widget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
            _write_fake_profile(pdir, "app.mobileprovision", "com.example.app", "TEAM123456", now, now + timedelta(days=7))
            _write_fake_profile(pdir, "widget.mobileprovision", "com.example.app.widgets", "TEAM123456", now, now + timedelta(days=5))
            # Unrelated uitests profile expiring sooner should NOT mask app/widget when excluded
            _write_fake_profile(pdir, "uitests.mobileprovision", "com.example.app.uitests", "TEAM123456", now, now + timedelta(days=1))

            parsed = parse_mobileprovision(pdir / "app.mobileprovision")
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertEqual(parsed.bundle_id, "com.example.app")
            self.assertEqual(parsed.team_id, "TEAM123456")
            self.assertEqual(parsed.expiration_date, now + timedelta(days=7))

            # Explicit bundle list picks earliest (widget at +5d, ignoring uitests at +1d)
            exp = earliest_expiry(
                ["com.example.app", "com.example.app.widgets"],
                team_id="TEAM123456",
                profile_dirs=(pdir,),
                include_prefix_extensions=False,
            )
            self.assertEqual(exp, now + timedelta(days=5))

            # Prefix mode also ignores .uitests
            exp_prefix = earliest_expiry(
                ["com.example.app"],
                team_id="TEAM123456",
                profile_dirs=(pdir,),
                include_prefix_extensions=True,
            )
            self.assertEqual(exp_prefix, now + timedelta(days=5))

    def test_missing_extension_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
            _write_fake_profile(pdir, "app.mobileprovision", "com.example.app", "TEAM123456", now, now + timedelta(days=7))
            exp = earliest_expiry(
                ["com.example.app", "com.example.app.widgets"],
                team_id="TEAM123456",
                profile_dirs=(pdir,),
                include_prefix_extensions=False,
            )
            self.assertIsNone(exp)

    def test_stash_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
            p1 = _write_fake_profile(pdir, "a.mobileprovision", "com.example.app", "TEAM123456", now, now + timedelta(days=7))
            p2 = _write_fake_profile(pdir, "b.mobileprovision", "com.other.app", "TEAM123456", now, now + timedelta(days=7))

            stash = stash_profiles(["com.example.app"], team_id="TEAM123456", profile_dirs=(pdir,))
            self.assertFalse(p1.exists())
            self.assertTrue(p2.exists())
            self.assertEqual(len(stash.moved), 1)

            restored = restore_profiles(stash)
            self.assertEqual(restored, 1)
            self.assertTrue(p1.exists())


class TestDiscovery(unittest.TestCase):
    def test_parse_devicectl_json_reachability(self) -> None:
        sample = {
            "result": {
                "devices": [
                    {
                        "identifier": "sim-1",
                        "hardwareProperties": {"reality": "simulated", "platform": "iOS", "udid": "SIM-UDID"},
                        "deviceProperties": {"name": "Sim"},
                        "connectionProperties": {"pairingState": "paired", "tunnelState": "connected", "transportType": "wired"},
                    },
                    {
                        "identifier": "dev-wifi",
                        "hardwareProperties": {"reality": "physical", "platform": "iOS", "udid": "UDID-WIFI", "marketingName": "iPhone 17"},
                        "deviceProperties": {"name": "AlicePhone"},
                        "connectionProperties": {"pairingState": "paired", "tunnelState": "disconnected", "transportType": "localNetwork"},
                    },
                    {
                        "identifier": "dev-off",
                        "hardwareProperties": {"reality": "physical", "platform": "iOS", "udid": "UDID-OFF", "marketingName": "iPhone 15"},
                        "deviceProperties": {"name": "OfflinePhone"},
                        "connectionProperties": {"pairingState": "paired", "tunnelState": "unavailable", "transportType": None},
                    },
                ]
            }
        }
        devices = parse_devicectl_json(sample)
        self.assertEqual(len(devices), 2)
        self.assertTrue(devices[0].is_reachable)
        self.assertFalse(devices[1].is_reachable)

    def test_detect_project_workspace_and_flutter_ios_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ios_dir = root / "ios"
            ios_dir.mkdir()
            (ios_dir / "Runner.xcodeproj").mkdir()
            (ios_dir / "Runner.xcworkspace").mkdir()

            det, err = detect_project(root)
            self.assertIsNone(err)
            assert det is not None
            self.assertEqual(det.project_type, "workspace")
            self.assertEqual(det.project_path.name, "Runner.xcworkspace")

    def test_detect_xcodegen_project_yml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "project.yml").write_text("name: Demo\n", encoding="utf-8")
            det, err = detect_project(root)
            self.assertIsNone(err)
            assert det is not None
            self.assertTrue(det.needs_xcodegen)
            self.assertEqual(det.xcodegen_dir, root)

    def test_clean_user_path_drag_and_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "My Cool App"
            spaced.mkdir()
            escaped = str(spaced).replace(" ", r"\ ")
            self.assertEqual(clean_user_path(escaped), spaced.resolve())
            self.assertEqual(clean_user_path(f"'{spaced}'"), spaced.resolve())

    def test_discover_embedded_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Demo.app"
            ext = app / "PlugIns" / "DemoWidgets.appex"
            ext.mkdir(parents=True)
            (ext / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.demo.widgets"}))
            self.assertEqual(discover_embedded_extensions(app), ["com.example.demo.widgets"])


class TestConfigNotifyAndRunner(unittest.TestCase):
    def test_config_and_secrets_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_file = tmp_path / "config.json"
            sec_file = tmp_path / "notify.env"

            cfg = Config(
                team_id="TEAM123456",
                default_device_udid="UDID-1",
                default_device_name="MyPhone",
                apps=[
                    AppConfig(
                        name="Demo",
                        project_path="/tmp/Demo.xcodeproj",
                        project_type="project",
                        scheme="Demo",
                        bundle_id="com.example.demo",
                        extension_bundle_ids=["com.example.demo.widgets"],
                        has_widgets=True,
                    )
                ],
            )
            save_config(cfg, cfg_file)
            loaded = load_config(cfg_file)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.team_id, "TEAM123456")
            self.assertEqual(loaded.apps[0].all_bundle_ids, ["com.example.demo", "com.example.demo.widgets"])

            save_secrets({"DISCORD_WEBHOOK_URL": "https://discord.example/hook"}, sec_file)
            mode = stat.S_IMODE(os.stat(sec_file).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(load_secrets(sec_file)["DISCORD_WEBHOOK_URL"], "https://discord.example/hook")

    def test_is_app_due_logic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pdir = tmp_path / "profiles"
            sdir = tmp_path / "state"
            pdir.mkdir()
            sdir.mkdir()

            now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
            cfg = Config(team_id="TEAM123456", default_device_udid="UDID-1", min_remaining_days=4, threshold_days=3)
            app = AppConfig(
                name="Demo",
                project_path="/tmp/Demo.xcodeproj",
                project_type="project",
                scheme="Demo",
                bundle_id="com.example.demo",
            )

            # 6 days left -> not due
            _write_fake_profile(pdir, "p1.mobileprovision", "com.example.demo", "TEAM123456", now, now + timedelta(days=6))
            due, _ = is_app_due(app, cfg, now=now, state_dir=sdir, profile_dirs=(pdir,))
            self.assertFalse(due)

            # 3 days left (< 4) -> due
            (pdir / "p1.mobileprovision").unlink()
            _write_fake_profile(pdir, "p2.mobileprovision", "com.example.demo", "TEAM123456", now, now + timedelta(days=3))
            due2, _ = is_app_due(app, cfg, now=now, state_dir=sdir, profile_dirs=(pdir,))
            self.assertTrue(due2)

    def test_notification_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sdir = tmp_path / "state"
            log_file = tmp_path / "test.log"
            ncfg = NotificationConfig(macos=True)

            with mock.patch("resigner.notify._macos_notify", return_value=True) as mocked:
                dispatch_notifications(ncfg, status="failed", detail="offline", state_dir=sdir, log_file=log_file)
                dispatch_notifications(ncfg, status="failed", detail="offline", state_dir=sdir, log_file=log_file)
                self.assertEqual(mocked.call_count, 1)

                # Recovery clears dedup
                dispatch_notifications(ncfg, status="ok", detail="all good", state_dir=sdir, log_file=log_file)
                self.assertEqual(mocked.call_count, 2)

    def test_launchd_plist_generation(self) -> None:
        self.assertEqual(build_calendar_intervals(30), [{"Minute": 0}, {"Minute": 30}])
        plist = render_plist_dict(Path("/tmp/ios-resign"), interval_minutes=30, python_exe="/usr/bin/python3")
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", str(Path("/tmp/ios-resign").resolve()), "auto"])

    def test_diagnose_build_error(self) -> None:
        self.assertIn("signed out", diagnose_build_error("error: No Accounts: Add a new account"))
        self.assertIn("capability", diagnose_build_error("Personal development teams, including Foo, do not support Push"))


if __name__ == "__main__":
    unittest.main()
