"""Configuration, secrets, state markers, and rotating logger."""

from __future__ import annotations

import dataclasses
import json
import os
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

CONFIG_DIR = Path.home() / ".config" / "ios-auto-resign"
CONFIG_FILE = CONFIG_DIR / "config.json"
SECRETS_FILE = CONFIG_DIR / "notify.env"
STATE_DIR = Path.home() / ".local" / "state" / "ios-auto-resign"
LOG_FILE = Path.home() / "Library" / "Logs" / "ios-auto-resign.log"
LOCK_FILE = STATE_DIR / "run.lock"

MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB


@dataclass
class AppConfig:
    name: str
    project_path: str
    project_type: str  # "project" or "workspace"
    scheme: str
    bundle_id: str
    product_name: str = ""
    configuration: str = "Debug"
    extension_bundle_ids: List[str] = field(default_factory=list)
    has_widgets: bool = False
    clean_build: bool = False
    pre_build: str = ""
    device_udid: str = ""
    extra_xcodebuild_args: List[str] = field(default_factory=list)

    @property
    def all_bundle_ids(self) -> List[str]:
        seen: List[str] = []
        for bid in [self.bundle_id] + list(self.extension_bundle_ids):
            if bid and bid not in seen:
                seen.append(bid)
        return seen

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppConfig":
        return cls(
            name=str(data["name"]),
            project_path=str(data["project_path"]),
            project_type=str(data.get("project_type", "project")),
            scheme=str(data["scheme"]),
            bundle_id=str(data["bundle_id"]),
            product_name=str(data.get("product_name", "")),
            configuration=str(data.get("configuration", "Debug")),
            extension_bundle_ids=[str(x) for x in data.get("extension_bundle_ids", []) if x],
            has_widgets=bool(data.get("has_widgets", False)),
            clean_build=bool(data.get("clean_build", data.get("has_widgets", False))),
            pre_build=str(data.get("pre_build", "")),
            device_udid=str(data.get("device_udid", "")),
            extra_xcodebuild_args=[str(x) for x in data.get("extra_xcodebuild_args", []) if x],
        )


@dataclass
class NotificationConfig:
    macos: bool = True
    discord: bool = False
    telegram: bool = False
    webhook: bool = False
    custom_command: str = ""

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "NotificationConfig":
        return cls(
            macos=bool(data.get("macos", True)),
            discord=bool(data.get("discord", False)),
            telegram=bool(data.get("telegram", False)),
            webhook=bool(data.get("webhook", False)),
            custom_command=str(data.get("custom_command", "")),
        )


@dataclass
class Config:
    team_id: str
    default_device_udid: str
    default_device_name: str = ""
    min_remaining_days: int = 4
    threshold_days: int = 3
    interval_minutes: int = 30
    notifications: NotificationConfig = field(default_factory=NotificationConfig)
    apps: List[AppConfig] = field(default_factory=list)
    version: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Config":
        return cls(
            version=int(data.get("version", 1)),
            team_id=str(data.get("team_id", "")),
            default_device_udid=str(data.get("default_device_udid", "")),
            default_device_name=str(data.get("default_device_name", "")),
            min_remaining_days=int(data.get("min_remaining_days", 4)),
            threshold_days=int(data.get("threshold_days", 3)),
            interval_minutes=int(data.get("interval_minutes", 30)),
            notifications=NotificationConfig.from_dict(data.get("notifications", {})),
            apps=[AppConfig.from_dict(a) for a in data.get("apps", [])],
        )


def ensure_dirs(
    config_dir: Path = CONFIG_DIR,
    state_dir: Path = STATE_DIR,
    log_file: Path = LOG_FILE,
) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)


def load_config(path: Path = CONFIG_FILE) -> Optional[Config]:
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return Config.from_dict(raw)


def save_config(cfg: Config, path: Path = CONFIG_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_secrets(path: Path = SECRETS_FILE) -> Dict[str, str]:
    secrets: Dict[str, str] = {}
    if not path.is_file():
        return secrets
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            secrets[k] = v
    return secrets


def save_secrets(secrets: Dict[str, str], path: Path = SECRETS_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Notification secrets for ios-auto-resign (chmod 600; never commit)"]
    for k, v in sorted(secrets.items()):
        if v:
            safe_val = v.replace('"', '\\"')
            lines.append(f'{k}="{safe_val}"')
    tmp = path.with_suffix(".env.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, path)


def marker_path(bundle_id: str, state_dir: Path = STATE_DIR) -> Path:
    safe = bundle_id.replace("/", "_")
    return state_dir / f"{safe}.last"


def touch_install_marker(bundle_id: str, state_dir: Path = STATE_DIR) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    m = marker_path(bundle_id, state_dir)
    m.touch()


def install_age_days(bundle_id: str, now: Optional[float] = None, state_dir: Path = STATE_DIR) -> Optional[int]:
    m = marker_path(bundle_id, state_dir)
    if not m.is_file():
        return None
    ts = now if now is not None else time.time()
    delta = max(0.0, ts - m.stat().st_mtime)
    return int(delta // 86400)


def rotate_log_if_needed(log_file: Path = LOG_FILE, max_bytes: int = MAX_LOG_BYTES) -> None:
    try:
        if log_file.is_file() and log_file.stat().st_size > max_bytes:
            backup = log_file.with_suffix(".log.1")
            os.replace(log_file, backup)
    except OSError:
        pass


def log(msg: str, log_file: Path = LOG_FILE, also_print: bool = True) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} {msg}"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        rotate_log_if_needed(log_file)
        with log_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    if also_print:
        print(msg, flush=True)
