"""Notifications: macOS native + optional Discord, Telegram, generic Webhook, and custom hook."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import (
    LOG_FILE,
    SECRETS_FILE,
    STATE_DIR,
    NotificationConfig,
    load_secrets,
    log,
)


def _macos_notify(title: str, message: str) -> bool:
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    try:
        proc = subprocess.run(
            ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
            capture_output=True,
            timeout=10,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _http_post_json(url: str, payload: Dict[str, object], headers: Optional[Dict[str, str]] = None) -> Tuple[bool, str]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", "User-Agent": "ios-auto-resign/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            return 200 <= resp.status < 300, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (urllib.error.URLError, OSError) as exc:
        return False, str(exc)


def _should_skip_duplicate(status: str, detail: str, state_dir: Path) -> bool:
    last_file = state_dir / "last-push"
    if status != "failed" or not last_file.is_file():
        return False
    try:
        return last_file.read_text(encoding="utf-8").strip() == f"failed|{detail}"
    except OSError:
        return False


def _record_last_push(status: str, detail: str, state_dir: Path) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "last-push").write_text(f"{status}|{detail}\n", encoding="utf-8")
    except OSError:
        pass


def _should_macos_notify(status: str, state_dir: Path, force: bool) -> bool:
    if force or status == "ok":
        return True
    marker = state_dir / f"noted-{datetime.now().strftime('%Y-%m-%d')}"
    if marker.is_file():
        return False
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass
    return True


def dispatch_notifications(
    cfg: NotificationConfig,
    status: str,
    detail: str,
    secrets_file: Path = SECRETS_FILE,
    state_dir: Path = STATE_DIR,
    log_file: Path = LOG_FILE,
    force: bool = False,
) -> List[Tuple[str, bool, str]]:
    """Send status notifications to all enabled channels. Returns list of (channel, ok, info)."""
    results: List[Tuple[str, bool, str]] = []

    if not force and _should_skip_duplicate(status, detail, state_dir):
        log("Same failure as last time; skipping duplicate notification.", log_file=log_file)
        return results

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    now_display = datetime.now().strftime("%Y-%m-%d %H:%M")
    emoji = "✅" if status == "ok" else "⚠️"
    headline = f"{emoji} iOS re-sign {'OK' if status == 'ok' else 'FAILED'} — {now_display}"

    # 1. macOS native notification
    if cfg.macos and _should_macos_notify(status, state_dir, force=force):
        ok = _macos_notify("iOS Auto-Resign", detail)
        results.append(("macos", ok, "sent" if ok else "osascript failed"))

    secrets = load_secrets(secrets_file)
    any_remote_succeeded = False

    # 2. Discord webhook
    if cfg.discord:
        url = secrets.get("DISCORD_WEBHOOK_URL", "")
        if url:
            ok, info = _http_post_json(url, {"content": f"**{headline}**\n{detail}"})
            results.append(("discord", ok, info))
            any_remote_succeeded = any_remote_succeeded or ok
        else:
            results.append(("discord", False, "DISCORD_WEBHOOK_URL missing in notify.env"))

    # 3. Telegram Bot API
    if cfg.telegram:
        token = secrets.get("TELEGRAM_BOT_TOKEN", "")
        chat_id = secrets.get("TELEGRAM_CHAT_ID", "")
        if token and chat_id:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            ok, info = _http_post_json(url, {"chat_id": chat_id, "text": f"{headline}\n{detail}"})
            results.append(("telegram", ok, info))
            any_remote_succeeded = any_remote_succeeded or ok
        else:
            results.append(("telegram", False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing in notify.env"))

    # 4. Generic webhook
    if cfg.webhook:
        url = secrets.get("WEBHOOK_URL", "")
        if url:
            headers: Dict[str, str] = {}
            auth = secrets.get("WEBHOOK_AUTH_HEADER", "")
            if auth:
                headers["Authorization"] = auth
            payload = {
                "event": "ios-auto-resign",
                "status": status,
                "detail": detail,
                "at": now_iso,
                "at_display": now_display,
            }
            ok, info = _http_post_json(url, payload, headers=headers)
            results.append(("webhook", ok, info))
            any_remote_succeeded = any_remote_succeeded or ok
        else:
            results.append(("webhook", False, "WEBHOOK_URL missing in notify.env"))

    # 5. Custom shell command hook (receives JSON payload on stdin)
    if cfg.custom_command.strip():
        payload_str = json.dumps(
            {
                "event": "ios-auto-resign",
                "status": status,
                "detail": detail,
                "at": now_iso,
                "at_display": now_display,
            }
        )
        try:
            proc = subprocess.run(
                ["/bin/bash", "-lc", cfg.custom_command],
                input=payload_str + "\n",
                capture_output=True,
                text=True,
                timeout=20,
            )
            ok = proc.returncode == 0
            results.append(("custom_command", ok, "ok" if ok else f"exit {proc.returncode}"))
            any_remote_succeeded = any_remote_succeeded or ok
        except (OSError, subprocess.SubprocessError) as exc:
            results.append(("custom_command", False, str(exc)))

    if not force and (any_remote_succeeded or (not cfg.discord and not cfg.telegram and not cfg.webhook and not cfg.custom_command)):
        _record_last_push(status, detail, state_dir)

    return results
