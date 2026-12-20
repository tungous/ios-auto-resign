"""Provisioning profile inspection, UTC expiry calculation, stashing, and Team ID detection."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

DEFAULT_PROFILE_DIRS: Tuple[Path, ...] = (
    Path.home() / "Library" / "Developer" / "Xcode" / "UserData" / "Provisioning Profiles",
    Path.home() / "Library" / "MobileDevice" / "Provisioning Profiles",
)

_TEST_SUFFIXES = (".tests", ".uitests", "tests", "uitests")


@dataclass(frozen=True)
class ProvisioningProfile:
    path: Path
    name: str
    uuid: str
    team_id: str
    app_identifier: str  # e.g. "TEAMID.com.example.app"
    bundle_id: str       # e.g. "com.example.app"
    creation_date: datetime
    expiration_date: datetime
    is_xcode_managed: bool = False

    @property
    def expiration_epoch(self) -> float:
        return self.expiration_date.timestamp()


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_mobileprovision(path: Path) -> Optional[ProvisioningProfile]:
    """Parse a .mobileprovision CMS-signed file without invoking Keychain/security."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None

    start = raw.find(b"<?xml")
    end = raw.find(b"</plist>")
    if start == -1 or end == -1 or end < start:
        return None

    try:
        data = plistlib.loads(raw[start : end + len(b"</plist>")])
    except Exception:
        return None

    entitlements = data.get("Entitlements") or {}
    app_id = str(entitlements.get("application-identifier", ""))
    teams = data.get("TeamIdentifier") or []
    team_id = str(teams[0]) if teams else ""
    if not team_id and "." in app_id:
        team_id = app_id.split(".", 1)[0]

    bundle_id = app_id.split(".", 1)[1] if "." in app_id else app_id
    creation = data.get("CreationDate")
    expiration = data.get("ExpirationDate")
    if not isinstance(creation, datetime) or not isinstance(expiration, datetime):
        return None

    return ProvisioningProfile(
        path=path,
        name=str(data.get("Name", "")),
        uuid=str(data.get("UUID", path.stem)),
        team_id=team_id,
        app_identifier=app_id,
        bundle_id=bundle_id,
        creation_date=_to_utc(creation),
        expiration_date=_to_utc(expiration),
        is_xcode_managed=bool(data.get("IsXcodeManaged", False)),
    )


def existing_profile_dirs(profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS) -> List[Path]:
    return [d for d in profile_dirs if d.is_dir()]


def list_profiles(profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS) -> List[ProvisioningProfile]:
    profiles: List[ProvisioningProfile] = []
    for directory in existing_profile_dirs(profile_dirs):
        for path in sorted(directory.glob("*.mobileprovision")):
            parsed = parse_mobileprovision(path)
            if parsed is not None:
                profiles.append(parsed)
    return profiles


def _matches_bundle(profile: ProvisioningProfile, bundle_ids: Sequence[str], include_prefix_extensions: bool) -> bool:
    targets: Set[str] = {b.lower() for b in bundle_ids if b}
    if not targets:
        return False
    p_bid = profile.bundle_id.lower()
    if p_bid in targets:
        return True
    if include_prefix_extensions:
        for base in targets:
            if p_bid.startswith(base + "."):
                suffix = p_bid[len(base) :]
                if any(suffix.endswith(ts) for ts in _TEST_SUFFIXES):
                    continue
                return True
    return False


def matching_profiles(
    bundle_ids: Sequence[str],
    team_id: str = "",
    profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS,
    include_prefix_extensions: bool = True,
) -> List[ProvisioningProfile]:
    """Return cached profiles matching the app (and optionally its non-test extensions)."""
    results: List[ProvisioningProfile] = []
    for p in list_profiles(profile_dirs):
        if team_id and p.team_id and p.team_id != team_id:
            continue
        if _matches_bundle(p, bundle_ids, include_prefix_extensions):
            results.append(p)
    return results


def earliest_expiry(
    bundle_ids: Sequence[str],
    team_id: str = "",
    profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS,
    include_prefix_extensions: bool = True,
) -> Optional[datetime]:
    """Earliest ExpirationDate across the latest profile for each matched bundle ID.

    If multiple cached profiles exist for the SAME bundle ID, Xcode uses the newest
    one for that bundle ID; across DIFFERENT bundle IDs (e.g. main app + widget),
    the app breaks as soon as the EARLIEST one expires.
    """
    matches = matching_profiles(
        bundle_ids=bundle_ids,
        team_id=team_id,
        profile_dirs=profile_dirs,
        include_prefix_extensions=include_prefix_extensions,
    )
    if not matches:
        return None

    newest_per_bundle: Dict[str, datetime] = {}
    for p in matches:
        key = p.bundle_id.lower()
        prev = newest_per_bundle.get(key)
        if prev is None or p.expiration_date > prev:
            newest_per_bundle[key] = p.expiration_date

    # If explicit bundle_ids were requested (e.g. app + widget), verify none are missing.
    for req in bundle_ids:
        if req and req.lower() not in newest_per_bundle:
            return None

    return min(newest_per_bundle.values())


@dataclass
class ProfileStash:
    backup_dir: Path
    moved: List[Tuple[Path, Path]]  # (original_path, backup_path)


def stash_profiles(
    bundle_ids: Sequence[str],
    team_id: str = "",
    profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS,
    include_prefix_extensions: bool = True,
) -> ProfileStash:
    """Move matching cached profiles into a temp dir so xcodebuild mints fresh +7d ones."""
    backup_dir = Path(tempfile.mkdtemp(prefix="ios-auto-resign-profiles."))
    moved: List[Tuple[Path, Path]] = []
    matches = matching_profiles(
        bundle_ids=bundle_ids,
        team_id=team_id,
        profile_dirs=profile_dirs,
        include_prefix_extensions=include_prefix_extensions,
    )
    for idx, prof in enumerate(matches):
        dst = backup_dir / f"{idx}_{prof.path.name}"
        shutil.move(str(prof.path), str(dst))
        moved.append((prof.path, dst))
    return ProfileStash(backup_dir=backup_dir, moved=moved)


def restore_profiles(stash: ProfileStash) -> int:
    """Restore stashed profiles back to their original locations after a failed build."""
    restored = 0
    for orig, backed in stash.moved:
        if backed.is_file():
            orig.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(backed), str(orig))
            restored += 1
    shutil.rmtree(stash.backup_dir, ignore_errors=True)
    return restored


def discard_stash(stash: ProfileStash) -> None:
    shutil.rmtree(stash.backup_dir, ignore_errors=True)


def detect_team_ids(profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS) -> List[str]:
    """Discover Apple Development Team IDs without exposing emails or certificate material."""
    found: List[str] = []

    def add(tid: str) -> None:
        tid = tid.strip().upper()
        if re.fullmatch(r"[A-Z0-9]{10}", tid) and tid not in found:
            found.append(tid)

    # 1. From existing cached provisioning profiles (fast, no keychain prompt)
    for p in list_profiles(profile_dirs):
        if p.team_id:
            add(p.team_id)

    # 2. From local Apple Development certificates in Keychain (extract OU= only)
    try:
        proc = subprocess.run(
            ["security", "find-certificate", "-a", "-c", "Apple Development", "-p"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout:
            certs = re.findall(
                r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                proc.stdout,
                flags=re.DOTALL,
            )
            for pem in certs:
                subj = subprocess.run(
                    ["openssl", "x509", "-noout", "-subject"],
                    input=pem,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if subj.returncode == 0:
                    m = re.search(r"OU\s*=\s*([A-Z0-9]{10})", subj.stdout)
                    if m:
                        add(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass

    return found


def format_local_dt(dt: Optional[datetime]) -> str:
    if dt is None:
        return "unknown"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def count_unique_app_ids(team_id: str = "", profile_dirs: Sequence[Path] = DEFAULT_PROFILE_DIRS) -> Set[str]:
    ids: Set[str] = set()
    for p in list_profiles(profile_dirs):
        if team_id and p.team_id != team_id:
            continue
        if p.bundle_id:
            ids.add(p.bundle_id)
    return ids
