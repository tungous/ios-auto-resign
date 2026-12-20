"""macOS LaunchAgent generation, installation, status, and removal."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Tuple

from .config import LOG_FILE

LAUNCH_AGENT_LABEL = "com.ios-auto-resign.agent"
LAUNCH_AGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def build_calendar_intervals(interval_minutes: int) -> List[Dict[str, int]]:
    """Generate StartCalendarInterval entries (e.g. 30 -> minutes 0 and 30)."""
    step = max(5, min(60, int(interval_minutes)))
    if 60 % step == 0:
        return [{"Minute": m} for m in range(0, 60, step)]
    return [{"Minute": 0}, {"Minute": 30}]


def render_plist_dict(
    cli_path: Path,
    interval_minutes: int = 30,
    python_exe: str = "",
    log_file: Path = LOG_FILE,
) -> Dict[str, object]:
    exe = python_exe or sys.executable or "/usr/bin/python3"
    return {
        "Label": LAUNCH_AGENT_LABEL,
        "ProgramArguments": [str(exe), str(cli_path.resolve()), "auto"],
        "StartCalendarInterval": build_calendar_intervals(interval_minutes),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(Path.home()),
        },
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
        "RunAtLoad": False,
    }


def _gui_domain() -> str:
    return f"gui/{os.getuid()}"


def install_launch_agent(
    cli_path: Path,
    interval_minutes: int = 30,
    plist_path: Path = LAUNCH_AGENT_PLIST,
    log_file: Path = LOG_FILE,
) -> Tuple[bool, str]:
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    # Prefer /usr/bin/python3 if available (stable path across Homebrew upgrades),
    # otherwise fall back to current sys.executable.
    py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    data = render_plist_dict(cli_path=cli_path, interval_minutes=interval_minutes, python_exe=py, log_file=log_file)
    plist_path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_XML))

    domain = _gui_domain()
    subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCH_AGENT_LABEL}"], capture_output=True)
    subprocess.run(["launchctl", "enable", f"{domain}/{LAUNCH_AGENT_LABEL}"], capture_output=True)
    proc = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return False, f"launchctl bootstrap failed: {err}"
    return True, f"Loaded {LAUNCH_AGENT_LABEL} ({plist_path})"


def uninstall_launch_agent(plist_path: Path = LAUNCH_AGENT_PLIST) -> Tuple[bool, str]:
    domain = _gui_domain()
    subprocess.run(["launchctl", "bootout", f"{domain}/{LAUNCH_AGENT_LABEL}"], capture_output=True)
    if plist_path.is_file():
        try:
            plist_path.unlink()
        except OSError as exc:
            return False, f"Could not remove {plist_path}: {exc}"
    return True, f"Unloaded and removed {LAUNCH_AGENT_LABEL}"


def is_launch_agent_loaded() -> bool:
    domain = _gui_domain()
    proc = subprocess.run(
        ["launchctl", "print", f"{domain}/{LAUNCH_AGENT_LABEL}"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0
