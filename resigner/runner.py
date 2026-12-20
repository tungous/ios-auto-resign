"""Build, early-renewal profile rotation, install, and scheduled `auto` runner."""

from __future__ import annotations

import fcntl
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from .config import (
    LOCK_FILE,
    LOG_FILE,
    SECRETS_FILE,
    STATE_DIR,
    AppConfig,
    Config,
    install_age_days,
    log,
    touch_install_marker,
)
from .discovery import discover_embedded_extensions, find_target_device
from .notify import dispatch_notifications
from .profiles import (
    DEFAULT_PROFILE_DIRS,
    discard_stash,
    earliest_expiry,
    format_local_dt,
    restore_profiles,
    stash_profiles,
)


@contextmanager
def _exclusive_lock(lock_file: Path = LOCK_FILE) -> Iterator[bool]:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_file.open("w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        yield False
        return
    try:
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        yield True
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def diagnose_build_error(output: str) -> str:
    """Return a short human-readable hint for common xcodebuild/devicectl failures."""
    if "No Accounts" in output or "Invalid credentials in keychain" in output:
        return "Xcode is signed out — open Xcode → Settings → Accounts and sign back in."
    if "Your development team" in output and "maximum number of registered" in output:
        return "Hit Apple's free-account App ID / device limit (max 10 App IDs per 7 days)."
    if "Personal development teams, including" in output and "do not support" in output:
        return "App uses a capability not supported on a free Apple ID (e.g. Remote Push/APNs, iCloud, Associated Domains)."
    if "CoreDeviceError error 4000" in output:
        return "Lost connection to iPhone (off Wi-Fi or went to sleep)."
    if "CoreDeviceError error 4016" in output:
        return "iPhone is locked / needs unlock before installing."
    if "Developer Mode" in output:
        return "Enable Developer Mode on iPhone: Settings → Privacy & Security → Developer Mode."
    return ""


def _derived_data_dir(app: AppConfig, state_dir: Path = STATE_DIR) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", app.bundle_id or app.name)
    return state_dir / "builds" / safe


def _find_built_app(build_dir: Path, app: AppConfig) -> Optional[Path]:
    products_dir = build_dir / "Build" / "Products" / f"{app.configuration}-iphoneos"
    if not products_dir.is_dir():
        return None
    if app.product_name:
        exact = products_dir / app.product_name
        if exact.is_dir():
            return exact
    scheme_guess = products_dir / f"{app.scheme}.app"
    if scheme_guess.is_dir():
        return scheme_guess
    candidates = sorted(products_dir.glob("*.app"))
    return candidates[0] if candidates else None


def is_app_due(
    app: AppConfig,
    cfg: Config,
    now: Optional[datetime] = None,
    state_dir: Path = STATE_DIR,
    profile_dirs=DEFAULT_PROFILE_DIRS,
) -> Tuple[bool, str]:
    """Determine if an app needs renewal based on earliest profile expiry and install age."""
    now_dt = now or datetime.now(timezone.utc)
    exp = earliest_expiry(
        bundle_ids=app.all_bundle_ids,
        team_id=cfg.team_id,
        profile_dirs=profile_dirs,
        include_prefix_extensions=not bool(app.extension_bundle_ids),
    )
    age = install_age_days(app.bundle_id, now=now_dt.timestamp(), state_dir=state_dir)

    if exp is None:
        return True, "no cached profile found"
    if exp <= now_dt:
        return True, f"profile expired ({format_local_dt(exp)})"
    remaining_secs = (exp - now_dt).total_seconds()
    if remaining_secs < cfg.min_remaining_days * 86400:
        hours = max(0, int(remaining_secs // 3600))
        return True, f"{hours}h left (until {format_local_dt(exp)})"
    if age is not None and age >= cfg.threshold_days:
        return True, f"{age}d since last install"
    return False, f"valid until {format_local_dt(exp)}"


def resign_one(
    app: AppConfig,
    cfg: Config,
    udid: str,
    state_dir: Path = STATE_DIR,
    log_file: Path = LOG_FILE,
    profile_dirs=DEFAULT_PROFILE_DIRS,
) -> Tuple[bool, str]:
    """Stash profiles, build with -allowProvisioningUpdates, verify fresh profile, and install."""
    project_path = Path(app.project_path)
    if not project_path.exists():
        msg = f"Project path not found: {project_path}"
        log(f"ERROR: {msg}", log_file=log_file)
        return False, msg

    # Optional pre-build command (e.g. `xcodegen generate`)
    if app.pre_build.strip():
        log(f"Running pre-build for {app.name}: {app.pre_build}", log_file=log_file)
        pre = subprocess.run(
            ["/bin/bash", "-lc", app.pre_build],
            cwd=str(project_path.parent),
            capture_output=True,
            text=True,
        )
        if pre.returncode != 0:
            log(f"ERROR: pre-build failed for {app.name}: {pre.stderr.strip()}", log_file=log_file)
            return False, f"pre-build failed for {app.name}"

    include_prefix = not bool(app.extension_bundle_ids)
    stash = stash_profiles(
        bundle_ids=app.all_bundle_ids,
        team_id=cfg.team_id,
        profile_dirs=profile_dirs,
        include_prefix_extensions=include_prefix,
    )
    if stash.moved:
        log(f"Stashed {len(stash.moved)} cached profile(s) for {app.name}", log_file=log_file)

    build_dir = _derived_data_dir(app, state_dir=state_dir)
    flag = "-workspace" if app.project_type == "workspace" else "-project"
    cmd = [
        "xcodebuild",
        flag,
        str(project_path),
        "-scheme",
        app.scheme,
        "-configuration",
        app.configuration,
        "-destination",
        "generic/platform=iOS",
        "-derivedDataPath",
        str(build_dir),
        "-allowProvisioningUpdates",
        f"DEVELOPMENT_TEAM={cfg.team_id}",
    ]
    if app.has_widgets or app.clean_build:
        cmd.append("ENABLE_DEBUG_DYLIB=NO")
    cmd.extend(app.extra_xcodebuild_args)
    if app.clean_build or app.has_widgets:
        cmd.append("clean")
    cmd.append("build")

    log(f"Building {app.name} ({app.scheme})…", log_file=log_file)
    try:
        build_proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        restore_profiles(stash)
        log(f"ERROR: xcodebuild timed out for {app.name}", log_file=log_file)
        return False, "xcodebuild timed out"

    combined_out = (build_proc.stdout or "") + "\n" + (build_proc.stderr or "")
    try:
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(combined_out[-8000:] + "\n")
    except OSError:
        pass

    if build_proc.returncode != 0:
        restored = restore_profiles(stash)
        hint = diagnose_build_error(combined_out)
        log(
            f"ERROR: xcodebuild failed for {app.name} (restored {restored} profile(s)). {hint}".strip(),
            log_file=log_file,
        )
        return False, hint or "xcodebuild failed (see log)"

    built_app = _find_built_app(build_dir, app)
    if built_app is None:
        restore_profiles(stash)
        log(f"ERROR: built .app not found for {app.name} under {build_dir}", log_file=log_file)
        return False, "built .app bundle not found"

    # Check if any newly added widget/extension exists inside PlugIns
    embedded_exts = discover_embedded_extensions(built_app)
    check_ids = list(app.all_bundle_ids)
    for ext_id in embedded_exts:
        if ext_id not in check_ids:
            check_ids.append(ext_id)

    exp = earliest_expiry(
        bundle_ids=check_ids,
        team_id=cfg.team_id,
        profile_dirs=profile_dirs,
        include_prefix_extensions=include_prefix,
    )
    if exp is None:
        restore_profiles(stash)
        log(f"ERROR: no cached profile found for {app.name} after build", log_file=log_file)
        return False, "no provisioning profile found after build"

    discard_stash(stash)
    exp_text = format_local_dt(exp)
    log(f"{app.name} profile valid until {exp_text}", log_file=log_file)

    log(f"Installing {app.name} onto {udid}…", log_file=log_file)
    try:
        inst_proc = subprocess.run(
            ["xcrun", "devicectl", "device", "install", "app", "--device", udid, str(built_app)],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        log(f"ERROR: devicectl install timed out for {app.name}", log_file=log_file)
        return False, "devicectl install timed out"

    inst_out = (inst_proc.stdout or "") + "\n" + (inst_proc.stderr or "")
    try:
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(inst_out[-4000:] + "\n")
    except OSError:
        pass

    if inst_proc.returncode != 0:
        hint = diagnose_build_error(inst_out)
        log(f"ERROR: install failed for {app.name}. {hint}".strip(), log_file=log_file)
        return False, hint or "devicectl install failed (see log)"

    touch_install_marker(app.bundle_id, state_dir=state_dir)
    log(f"{app.name} installed OK (until {exp_text})", log_file=log_file)
    return True, f"{app.name} until {exp_text}"


def run_apps(
    cfg: Config,
    apps: List[AppConfig],
    state_dir: Path = STATE_DIR,
    log_file: Path = LOG_FILE,
    secrets_file: Path = SECRETS_FILE,
    profile_dirs=DEFAULT_PROFILE_DIRS,
    send_notifications: bool = True,
) -> int:
    """Re-sign and install the given apps. Returns 0 on full success, 1 otherwise."""
    if not apps:
        log("No apps configured.", log_file=log_file)
        return 0

    with _exclusive_lock(state_dir / "run.lock") as acquired:
        if not acquired:
            log("Another ios-auto-resign run is already in progress; skipping.", log_file=log_file)
            return 0

        installed = 0
        notes: List[str] = []
        failures: List[str] = []

        # Cache device lookup per target UDID during this run
        device_cache: dict = {}

        for app in apps:
            target_udid = app.device_udid or cfg.default_device_udid
            if target_udid not in device_cache:
                device_cache[target_udid] = find_target_device(target_udid)
            dev, dev_err = device_cache[target_udid]
            if dev is None:
                log(f"Device unavailable for {app.name}: {dev_err}", log_file=log_file)
                failures.append(f"{app.name} ({dev_err})")
                continue

            ok, info = resign_one(
                app=app,
                cfg=cfg,
                udid=dev.udid,
                state_dir=state_dir,
                log_file=log_file,
                profile_dirs=profile_dirs,
            )
            if ok:
                installed += 1
                notes.append(info)
            else:
                failures.append(f"{app.name}: {info}")

        if installed == len(apps):
            detail = f"Re-signed {installed} app(s): " + "; ".join(notes)
            if send_notifications:
                dispatch_notifications(
                    cfg.notifications,
                    status="ok",
                    detail=detail,
                    secrets_file=secrets_file,
                    state_dir=state_dir,
                    log_file=log_file,
                )
            return 0

        detail = f"Installed {installed}/{len(apps)}. Failed: " + "; ".join(failures)
        if send_notifications:
            dispatch_notifications(
                cfg.notifications,
                status="failed",
                detail=detail,
                secrets_file=secrets_file,
                state_dir=state_dir,
                log_file=log_file,
            )
        return 1


def run_auto(
    cfg: Config,
    state_dir: Path = STATE_DIR,
    log_file: Path = LOG_FILE,
    secrets_file: Path = SECRETS_FILE,
    profile_dirs=DEFAULT_PROFILE_DIRS,
) -> int:
    """LaunchAgent entrypoint: fast no-op when all apps have >= min_remaining_days left."""
    due: List[AppConfig] = []
    for app in cfg.apps:
        is_due, reason = is_app_due(app, cfg, state_dir=state_dir, profile_dirs=profile_dirs)
        if is_due:
            log(f"{app.name}: due for renewal ({reason})", log_file=log_file)
            due.append(app)

    if not due:
        gate = state_dir / "last-check"
        now_ts = time.time()
        if not gate.is_file() or (now_ts - gate.stat().st_mtime) >= 72 * 3600:
            state_dir.mkdir(parents=True, exist_ok=True)
            gate.touch()
            log(f"Nothing due (all apps have >= {cfg.min_remaining_days} days left).", log_file=log_file, also_print=False)
        return 0

    return run_apps(
        cfg=cfg,
        apps=due,
        state_dir=state_dir,
        log_file=log_file,
        secrets_file=secrets_file,
        profile_dirs=profile_dirs,
        send_notifications=True,
    )
