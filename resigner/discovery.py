"""Auto-discovery for paired iPhones (via devicectl JSON) and Xcode projects/workspaces."""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class IOSDevice:
    name: str
    marketing_name: str
    udid: str
    identifier: str
    pairing_state: str
    tunnel_state: str
    transport_type: Optional[str]

    @property
    def is_paired(self) -> bool:
        return self.pairing_state == "paired"

    @property
    def is_reachable(self) -> bool:
        # Verified on Xcode 27 / macOS: Wi-Fi devices report pairingState="paired",
        # transportType="localNetwork", and tunnelState="disconnected" (tunnel opens on demand).
        # Offline devices report transportType=None and tunnelState="unavailable".
        if not self.is_paired:
            return False
        if self.transport_type in ("wired", "localNetwork"):
            return True
        return self.tunnel_state == "connected"

    @property
    def display_label(self) -> str:
        conn = self.transport_type or self.tunnel_state or "offline"
        model = f" ({self.marketing_name})" if self.marketing_name else ""
        return f"{self.name}{model} — {self.udid} [{conn}]"


def parse_devicectl_json(payload: Dict[str, Any]) -> List[IOSDevice]:
    devices: List[IOSDevice] = []
    for raw in payload.get("result", {}).get("devices", []):
        hp = raw.get("hardwareProperties") or {}
        dp = raw.get("deviceProperties") or {}
        cp = raw.get("connectionProperties") or {}

        if hp.get("reality") != "physical":
            continue
        platform = str(hp.get("platform", ""))
        if platform and platform.lower() not in ("ios", "ipados"):
            continue

        udid = str(hp.get("udid") or raw.get("identifier") or "")
        if not udid:
            continue

        devices.append(
            IOSDevice(
                name=str(dp.get("name") or "iPhone"),
                marketing_name=str(hp.get("marketingName") or hp.get("deviceType") or ""),
                udid=udid,
                identifier=str(raw.get("identifier") or udid),
                pairing_state=str(cp.get("pairingState") or ""),
                tunnel_state=str(cp.get("tunnelState") or ""),
                transport_type=cp.get("transportType"),
            )
        )
    return devices


def list_ios_devices(timeout: int = 15) -> Tuple[List[IOSDevice], Optional[str]]:
    """Return (devices, error_message) using `xcrun devicectl list devices --json-output -`."""
    try:
        proc = subprocess.run(
            ["xcrun", "devicectl", "list", "devices", "--json-output", "-"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return [], "xcrun not found — install Xcode and run `xcode-select --install`."
    except subprocess.TimeoutExpired:
        return [], "Timed out querying `xcrun devicectl list devices`."
    except OSError as exc:
        return [], f"Failed to run devicectl: {exc}"

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip().splitlines()
        return [], err[-1] if err else f"devicectl exited with code {proc.returncode}"

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return [], f"Could not parse devicectl JSON output: {exc}"

    return parse_devicectl_json(data), None


def find_target_device(target_udid: str = "") -> Tuple[Optional[IOSDevice], Optional[str]]:
    """Find the requested reachable iOS device (or first reachable paired device if unspecified)."""
    devices, err = list_ios_devices()
    if err:
        return None, err

    if target_udid:
        for dev in devices:
            if dev.udid == target_udid or dev.identifier == target_udid:
                if dev.is_reachable:
                    return dev, None
                return None, f"Device '{dev.name}' ({dev.udid}) is currently unreachable ({dev.tunnel_state or 'offline'})."
        return None, f"Configured device {target_udid} not found in devicectl."

    for dev in devices:
        if dev.is_reachable:
            return dev, None
    return None, "No reachable paired iPhone/iPad found (plug in via USB or connect to the same Wi-Fi)."


def clean_user_path(raw: str) -> Path:
    """Handle drag-and-drop paths from macOS Terminal (quotes, backslash-escaped spaces)."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1]
    else:
        s = re.sub(r"\\(.)", r"\1", s)
    return Path(os.path.expanduser(s)).resolve()


@dataclass
class DetectedProject:
    project_path: Path
    project_type: str  # "workspace" or "project"
    needs_xcodegen: bool = False
    xcodegen_dir: Optional[Path] = None
    schemes: List[str] = field(default_factory=list)
    targets: List[str] = field(default_factory=list)
    configurations: List[str] = field(default_factory=list)


def detect_project(input_path: Path) -> Tuple[Optional[DetectedProject], Optional[str]]:
    """Resolve a user-supplied folder, .xcworkspace, .xcodeproj, or project.yml."""
    if not input_path.exists():
        return None, f"Path does not exist: {input_path}"

    if input_path.name == "project.yml" and input_path.is_file():
        return _detect_in_directory(input_path.parent)

    if input_path.suffix == ".xcworkspace" and input_path.is_dir():
        return DetectedProject(project_path=input_path, project_type="workspace"), None

    if input_path.suffix == ".xcodeproj" and input_path.is_dir():
        return DetectedProject(project_path=input_path, project_type="project"), None

    if input_path.is_dir():
        # Check directory itself first, then common `ios/` subdirectory (Flutter / React Native)
        res, err = _detect_in_directory(input_path)
        if res is not None:
            return res, None
        ios_sub = input_path / "ios"
        if ios_sub.is_dir():
            res2, err2 = _detect_in_directory(ios_sub)
            if res2 is not None:
                return res2, None
        return None, err

    return None, f"Unsupported path: {input_path} (expected a folder, .xcodeproj, .xcworkspace, or project.yml)"


def _detect_in_directory(directory: Path) -> Tuple[Optional[DetectedProject], Optional[str]]:
    # Prefer top-level .xcworkspace (CocoaPods / Flutter / RN), ignoring Pods.xcodeproj/etc.
    workspaces = sorted(
        p for p in directory.glob("*.xcworkspace")
        if p.is_dir() and not p.name.startswith(".")
    )
    if workspaces:
        return DetectedProject(project_path=workspaces[0], project_type="workspace"), None

    projects = sorted(
        p for p in directory.glob("*.xcodeproj")
        if p.is_dir() and not p.name.startswith(".") and p.name != "Pods.xcodeproj"
    )
    project_yml = directory / "project.yml"
    if projects:
        return DetectedProject(
            project_path=projects[0],
            project_type="project",
            xcodegen_dir=directory if project_yml.is_file() else None,
        ), None

    if project_yml.is_file():
        return DetectedProject(
            project_path=project_yml,
            project_type="project",
            needs_xcodegen=True,
            xcodegen_dir=directory,
        ), None

    return None, f"No .xcworkspace, .xcodeproj, or project.yml found in {directory}"


def query_xcodebuild_list(project_path: Path, project_type: str) -> Tuple[Dict[str, List[str]], Optional[str]]:
    """Run `xcodebuild -list -json` to discover schemes, targets, and configurations."""
    flag = "-workspace" if project_type == "workspace" else "-project"
    try:
        proc = subprocess.run(
            ["xcodebuild", "-list", "-json", flag, str(project_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"xcodebuild -list failed: {exc}"

    if proc.returncode != 0:
        return {}, (proc.stderr or proc.stdout).strip() or "xcodebuild -list failed"

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {}, f"Could not parse xcodebuild -list JSON: {exc}"

    section = data.get("workspace") if project_type == "workspace" else data.get("project")
    section = section or {}
    return {
        "schemes": list(section.get("schemes") or []),
        "targets": list(section.get("targets") or []),
        "configurations": list(section.get("configurations") or ["Debug", "Release"]),
    }, None


@dataclass
class SchemeBuildInfo:
    bundle_id: str = ""
    product_name: str = ""
    development_team: str = ""
    extension_bundle_ids: List[str] = field(default_factory=list)
    has_widgets: bool = False


def query_scheme_build_info(
    project_path: Path,
    project_type: str,
    scheme: str,
    configuration: str = "Debug",
) -> Tuple[SchemeBuildInfo, Optional[str]]:
    """Inspect build settings for the scheme to auto-detect bundle ID, .app name, and extensions."""
    flag = "-workspace" if project_type == "workspace" else "-project"
    try:
        proc = subprocess.run(
            [
                "xcodebuild",
                "-showBuildSettings",
                "-json",
                flag,
                str(project_path),
                "-scheme",
                scheme,
                "-configuration",
                configuration,
                "-destination",
                "generic/platform=iOS",
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return SchemeBuildInfo(), f"xcodebuild -showBuildSettings failed: {exc}"

    if proc.returncode != 0:
        return SchemeBuildInfo(), (proc.stderr or proc.stdout).strip()

    try:
        entries = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return SchemeBuildInfo(), f"Could not parse build settings JSON: {exc}"

    info = SchemeBuildInfo()
    ext_ids: List[str] = []

    for entry in entries:
        bs = entry.get("buildSettings") or {}
        product_type = str(bs.get("PRODUCT_TYPE", ""))
        bid = str(bs.get("PRODUCT_BUNDLE_IDENTIFIER", ""))
        full_name = str(bs.get("FULL_PRODUCT_NAME", ""))
        team = str(bs.get("DEVELOPMENT_TEAM", ""))

        if product_type == "com.apple.product-type.application" and not info.bundle_id:
            info.bundle_id = bid
            info.product_name = full_name
            info.development_team = team
        elif "app-extension" in product_type or full_name.endswith(".appex"):
            if bid and bid not in ext_ids:
                ext_ids.append(bid)
            info.has_widgets = True

    # Fallback if scheme didn't emit a matching application entry first
    if not info.bundle_id and entries:
        bs = entries[0].get("buildSettings") or {}
        info.bundle_id = str(bs.get("PRODUCT_BUNDLE_IDENTIFIER", ""))
        info.product_name = str(bs.get("FULL_PRODUCT_NAME", ""))
        info.development_team = str(bs.get("DEVELOPMENT_TEAM", ""))

    # Also check sibling targets in project directory for widget extensions if not returned
    # by single-scheme showBuildSettings (Xcode sometimes omits embedded dependency targets).
    if not ext_ids and info.bundle_id:
        ext_ids = _scan_project_for_extensions(project_path.parent, info.bundle_id)
        if ext_ids:
            info.has_widgets = True

    info.extension_bundle_ids = ext_ids
    return info, None


def _scan_project_for_extensions(project_dir: Path, main_bundle_id: str) -> List[str]:
    """Best-effort scan of project.yml or Info.plist files for widget/app extensions."""
    found: List[str] = []

    # Check XcodeGen project.yml
    yml = project_dir / "project.yml"
    if yml.is_file():
        try:
            text = yml.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r"PRODUCT_BUNDLE_IDENTIFIER:\s*([^\s#]+)", text):
                bid = m.group(1).strip().strip("'\"")
                if (
                    bid
                    and bid != main_bundle_id
                    and bid.startswith(main_bundle_id + ".")
                    and not any(bid.lower().endswith(s) for s in (".tests", ".uitests"))
                    and bid not in found
                ):
                    found.append(bid)
        except OSError:
            pass

    # Check .xcodeproj/project.pbxproj for PRODUCT_BUNDLE_IDENTIFIER entries matching extensions
    for pbx in project_dir.glob("*.xcodeproj/project.pbxproj"):
        try:
            text = pbx.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r"PRODUCT_BUNDLE_IDENTIFIER\s*=\s*\"?([A-Za-z0-9._-]+)\"?;", text):
                bid = m.group(1)
                if (
                    bid != main_bundle_id
                    and bid.startswith(main_bundle_id + ".")
                    and not any(bid.lower().endswith(s) for s in (".tests", ".uitests"))
                    and bid not in found
                ):
                    found.append(bid)
        except OSError:
            pass

    return found


def discover_embedded_extensions(app_bundle: Path) -> List[str]:
    """Inspect PlugIns/*.appex/Info.plist inside a built .app to find all embedded extension IDs."""
    plugins_dir = app_bundle / "PlugIns"
    if not plugins_dir.is_dir():
        return []
    ids: List[str] = []
    for appex in sorted(plugins_dir.glob("*.appex")):
        plist_path = appex / "Info.plist"
        if not plist_path.is_file():
            continue
        try:
            data = plistlib.loads(plist_path.read_bytes())
            bid = str(data.get("CFBundleIdentifier", ""))
            if bid and bid not in ids:
                ids.append(bid)
        except Exception:
            continue
    return ids
