"""Interactive step-by-step setup wizard and `add` / `remove` / `doctor` commands."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from .config import (
    CONFIG_FILE,
    LOG_FILE,
    SECRETS_FILE,
    STATE_DIR,
    AppConfig,
    Config,
    NotificationConfig,
    ensure_dirs,
    install_age_days,
    load_config,
    load_secrets,
    save_config,
    save_secrets,
)
from .discovery import (
    clean_user_path,
    detect_project,
    list_ios_devices,
    query_scheme_build_info,
    query_xcodebuild_list,
)
from .launchd import (
    LAUNCH_AGENT_LABEL,
    LAUNCH_AGENT_PLIST,
    install_launch_agent,
    is_launch_agent_loaded,
)
from .notify import dispatch_notifications
from .profiles import (
    count_unique_app_ids,
    detect_team_ids,
    earliest_expiry,
    format_local_dt,
)
from .runner import is_app_due, run_apps

BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
RESET = "\033[0m"


def _header(title: str) -> None:
    print(f"\n{BOLD}{CYAN}━━━ {title} ━━━{RESET}")


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        ans = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return ans if ans else default


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        ans = _ask(f"{prompt} ({hint})").lower()
        if not ans:
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False


def _choose_from_list(prompt: str, items: List[str], default_idx: int = 0) -> int:
    for idx, label in enumerate(items, 1):
        mark = "*" if idx - 1 == default_idx else " "
        print(f"  {mark} [{idx}] {label}")
    while True:
        raw = _ask(prompt, str(default_idx + 1))
        if raw.isdigit():
            n = int(raw)
            if 1 <= n <= len(items):
                return n - 1
        print(f"  {YELLOW}Enter a number between 1 and {len(items)}.{RESET}")


def _prompt_add_app(default_team_id: str) -> Optional[AppConfig]:
    print("\nDrag and drop your app folder (or .xcodeproj / .xcworkspace / project.yml) here.")
    raw = _ask("Project path (blank to cancel)")
    if not raw:
        return None

    path = clean_user_path(raw)
    detected, err = detect_project(path)
    if err or detected is None:
        print(f"{RED}Error:{RESET} {err}")
        return None

    pre_build = ""
    if detected.needs_xcodegen and detected.xcodegen_dir is not None:
        print(f"{YELLOW}Found XcodeGen project.yml without a generated .xcodeproj.{RESET}")
        if shutil.which("xcodegen"):
            if _ask_yes_no("Run `xcodegen generate` now to inspect schemes?", default=True):
                proc = subprocess.run(["xcodegen", "generate"], cwd=str(detected.xcodegen_dir))
                if proc.returncode != 0:
                    print(f"{RED}xcodegen generate failed.{RESET}")
                    return None
                detected, err = detect_project(detected.xcodegen_dir)
                if err or detected is None:
                    print(f"{RED}Error after xcodegen:{RESET} {err}")
                    return None
                if _ask_yes_no("Run `xcodegen generate` before each automatic build?", default=False):
                    pre_build = "xcodegen generate"
        else:
            print(f"{RED}xcodegen is not installed (`brew install xcodegen`).{RESET}")
            return None

    print(f"{GREEN}Detected {detected.project_type}:{RESET} {detected.project_path}")

    meta, list_err = query_xcodebuild_list(detected.project_path, detected.project_type)
    if list_err:
        print(f"{YELLOW}Warning:{RESET} Could not auto-list schemes ({list_err}).")
        scheme = _ask("Scheme name")
        if not scheme:
            return None
        configs = ["Debug", "Release"]
    else:
        schemes = meta.get("schemes") or []
        configs = meta.get("configurations") or ["Debug", "Release"]
        if not schemes:
            scheme = _ask("No shared schemes found. Enter scheme name")
            if not scheme:
                return None
        elif len(schemes) == 1:
            scheme = schemes[0]
            print(f"{GREEN}Scheme:{RESET} {scheme}")
        else:
            print("\nAvailable schemes:")
            idx = _choose_from_list("Choose scheme", schemes)
            scheme = schemes[idx]

    configuration = "Debug" if "Debug" in configs else configs[0]
    if len(configs) > 1:
        configuration = _ask("Build configuration", configuration)

    print("Inspecting build settings (bundle ID, product name, widgets)…")
    binfo, berr = query_scheme_build_info(
        detected.project_path, detected.project_type, scheme, configuration
    )
    if berr:
        print(f"{YELLOW}Note:{RESET} Could not auto-read build settings ({berr}).")

    default_name = binfo.product_name.removesuffix(".app") if binfo.product_name else scheme
    name = _ask("Friendly app name", default_name)
    bundle_id = _ask("Main app Bundle ID", binfo.bundle_id)
    if not bundle_id:
        print(f"{RED}Bundle ID is required.{RESET}")
        return None

    product_name = binfo.product_name or f"{scheme}.app"

    ext_ids = list(binfo.extension_bundle_ids)
    has_widgets = binfo.has_widgets
    if ext_ids:
        print(f"{GREEN}Detected app extension(s) / widgets:{RESET} {', '.join(ext_ids)}")
        has_widgets = _ask_yes_no("Does this app include Widgets or App Extensions?", default=True)
    else:
        has_widgets = _ask_yes_no("Does this app include Widgets or App Extensions?", default=False)
        if has_widgets:
            raw_ext = _ask(
                "Extension Bundle ID(s) comma-separated (optional, e.g. com.you.app.widgets)",
                f"{bundle_id}.widgets",
            )
            ext_ids = [x.strip() for x in raw_ext.split(",") if x.strip()]

    if has_widgets:
        print(
            f"{DIM}Widget mode enabled: will use ENABLE_DEBUG_DYLIB=NO + clean build so "
            f"WidgetKit extensions always ship with fresh Metadata.appintents.{RESET}"
        )

    return AppConfig(
        name=name,
        project_path=str(detected.project_path),
        project_type=detected.project_type,
        scheme=scheme,
        configuration=configuration,
        bundle_id=bundle_id,
        product_name=product_name,
        extension_bundle_ids=ext_ids,
        has_widgets=has_widgets,
        clean_build=has_widgets,
        pre_build=pre_build,
    )


def run_setup_wizard(cli_path: Path) -> int:
    ensure_dirs()
    existing = load_config()
    secrets = load_secrets()

    print(f"{BOLD}iOS Auto-Resign — Guided Setup{RESET}")
    print("Keeps free-Apple-ID Xcode apps alive automatically in the background.")
    print(
        f"{DIM}Free Apple ID limits: max 3 active sideloaded apps per iPhone, "
        f"max 10 App IDs per 7 days (renewing existing apps reuses App IDs).{RESET}"
    )

    # 1. Xcode & Team ID
    _header("Step 1/5 — Xcode & Apple Personal Team")
    if not shutil.which("xcodebuild"):
        print(f"{RED}xcodebuild not found.{RESET} Install Xcode from the App Store first.")
        return 1
    print(f"{GREEN}✓{RESET} Xcode CLI tools detected.")
    print("  Make sure your Apple ID is signed in at: Xcode → Settings → Accounts.")

    team_ids = detect_team_ids()
    default_team = existing.team_id if existing and existing.team_id else (team_ids[0] if team_ids else "")
    if len(team_ids) > 1:
        print("\nDetected Team IDs:")
        tidx = _choose_from_list("Choose Team ID", team_ids)
        team_id = team_ids[tidx]
    else:
        if team_ids:
            print(f"{GREEN}✓{RESET} Auto-detected Team ID: {BOLD}{team_ids[0]}{RESET}")
        else:
            print(
                f"{YELLOW}No Team ID auto-detected yet.{RESET} Build once in Xcode or find your "
                "10-character Team ID in Xcode → Target → Signing & Capabilities."
            )
        team_id = _ask("Apple Team ID (10 characters)", default_team).upper()
    if not team_id:
        print(f"{RED}Team ID is required.{RESET}")
        return 1

    # 2. iPhone setup
    _header("Step 2/5 — iPhone Setup & Selection")
    print("One-time checklist on your iPhone:")
    print("  1. Plug iPhone into this Mac via USB and tap 'Trust This Computer'.")
    print("  2. On iPhone: Settings → Privacy & Security → Developer Mode → ON.")
    print("  3. In Xcode: Window → Devices and Simulators → select iPhone → check 'Connect via network'.")
    input("\nPress Enter to scan for paired iPhones… ")

    devices, dev_err = list_ios_devices()
    if dev_err:
        print(f"{YELLOW}Warning:{RESET} {dev_err}")

    default_udid = existing.default_device_udid if existing else ""
    default_dev_name = existing.default_device_name if existing else ""

    if devices:
        print("\nFound physical iOS devices:")
        labels = [d.display_label for d in devices]
        def_i = next((i for i, d in enumerate(devices) if d.udid == default_udid), 0)
        chosen = devices[_choose_from_list("Choose default iPhone", labels, default_idx=def_i)]
        default_udid = chosen.udid
        default_dev_name = chosen.name
    else:
        print(f"{YELLOW}No physical iPhones found right now.{RESET}")
        default_udid = _ask("Enter iPhone UDID manually (or leave blank to auto-pick first reachable)", default_udid)

    # 3. Apps
    _header("Step 3/5 — Add Your Xcode Apps")
    apps: List[AppConfig] = list(existing.apps) if existing else []
    if apps:
        print("Currently configured apps:")
        for a in apps:
            print(f"  • {a.name} ({a.bundle_id})")
        if not _ask_yes_no("Keep existing apps and add more?", default=True):
            apps = []

    while True:
        if len(apps) >= 3:
            print(
                f"{YELLOW}Heads up:{RESET} Free Apple IDs allow at most 3 active sideloaded apps "
                "installed on an iPhone at the same time."
            )
        if not apps or _ask_yes_no("Add an app?", default=(len(apps) == 0)):
            app = _prompt_add_app(team_id)
            if app is not None:
                apps = [a for a in apps if a.name != app.name] + [app]
                print(f"{GREEN}✓ Added {app.name}{RESET}")
            elif not apps:
                if not _ask_yes_no("Try adding an app again?", default=True):
                    break
        else:
            break

    # 4. Notifications
    _header("Step 4/5 — Notifications")
    prev_n = existing.notifications if existing else NotificationConfig()
    notif = NotificationConfig(
        macos=_ask_yes_no("Enable native macOS notifications?", default=prev_n.macos),
        discord=_ask_yes_no("Enable Discord webhook notifications?", default=prev_n.discord),
        telegram=_ask_yes_no("Enable Telegram bot notifications?", default=prev_n.telegram),
        webhook=_ask_yes_no("Enable generic JSON webhook notifications?", default=prev_n.webhook),
        custom_command=prev_n.custom_command,
    )

    if notif.discord:
        secrets["DISCORD_WEBHOOK_URL"] = _ask(
            "Discord Webhook URL", secrets.get("DISCORD_WEBHOOK_URL", "")
        )
    if notif.telegram:
        print(f"{DIM}Create a bot via @BotFather, then get your chat_id from @userinfobot.{RESET}")
        secrets["TELEGRAM_BOT_TOKEN"] = _ask(
            "Telegram Bot Token", secrets.get("TELEGRAM_BOT_TOKEN", "")
        )
        secrets["TELEGRAM_CHAT_ID"] = _ask(
            "Telegram Chat ID", secrets.get("TELEGRAM_CHAT_ID", "")
        )
    if notif.webhook:
        secrets["WEBHOOK_URL"] = _ask("Webhook URL (POST JSON)", secrets.get("WEBHOOK_URL", ""))
        auth = _ask(
            "Optional Authorization header (blank for none)",
            secrets.get("WEBHOOK_AUTH_HEADER", ""),
        )
        if auth:
            secrets["WEBHOOK_AUTH_HEADER"] = auth

    cfg = Config(
        team_id=team_id,
        default_device_udid=default_udid,
        default_device_name=default_dev_name,
        min_remaining_days=existing.min_remaining_days if existing else 4,
        threshold_days=existing.threshold_days if existing else 3,
        interval_minutes=existing.interval_minutes if existing else 30,
        notifications=notif,
        apps=apps,
    )
    save_config(cfg)
    if secrets:
        save_secrets(secrets)
    print(f"\n{GREEN}✓ Saved config to {CONFIG_FILE}{RESET}")

    if _ask_yes_no("Send a test notification now?", default=True):
        res = dispatch_notifications(cfg.notifications, status="ok", detail="Test notification from ios-auto-resign!", force=True)
        for ch, ok, info in res:
            mark = f"{GREEN}✓{RESET}" if ok else f"{RED}✗{RESET}"
            print(f"  {mark} {ch}: {info}")

    # 5. LaunchAgent & optional initial run
    _header("Step 5/5 — Background Automation (LaunchAgent)")
    print(
        "The LaunchAgent checks every 30 minutes (and catches up when your Mac wakes).\n"
        "When all profiles have ≥4 days left it exits in <0.2s without touching the phone.\n"
        "Once <4 days remain (~every 3 days), it retries every 30 minutes until your iPhone is reachable."
    )
    if _ask_yes_no("Install and start the background LaunchAgent now?", default=True):
        ok, msg = install_launch_agent(cli_path=cli_path, interval_minutes=cfg.interval_minutes)
        if ok:
            print(f"{GREEN}✓{RESET} {msg}")
        else:
            print(f"{RED}✗{RESET} {msg}")

    if apps and _ask_yes_no("Run your first re-sign & install now?", default=True):
        rc = run_apps(cfg, apps)
        if rc == 0:
            print(
                f"\n{GREEN}All done!{RESET} On your iPhone (first time only):\n"
                "  Settings → General → VPN & Device Management → Developer App → Trust."
            )
        return rc

    print(f"\n{GREEN}Setup complete!{RESET} Useful commands:")
    print(f"  {cli_path.name} status   — check expiry dates")
    print(f"  {cli_path.name} run      — re-sign & install now")
    print(f"  {cli_path.name} doctor   — diagnose Xcode/iPhone/profiles")
    return 0


def run_add_app() -> int:
    cfg = load_config()
    if cfg is None:
        print("No config found yet. Run `./ios-resign setup` first.")
        return 1
    app = _prompt_add_app(cfg.team_id)
    if app is None:
        return 1
    cfg.apps = [a for a in cfg.apps if a.name != app.name] + [app]
    save_config(cfg)
    print(f"{GREEN}✓ Added {app.name} to {CONFIG_FILE}{RESET}")
    return 0


def run_remove_app(app_name: Optional[str] = None) -> int:
    cfg = load_config()
    if cfg is None or not cfg.apps:
        print("No apps configured.")
        return 1
    if app_name:
        new_apps = [a for a in cfg.apps if a.name.lower() != app_name.lower()]
        if len(new_apps) == len(cfg.apps):
            print(f"App not found: {app_name}")
            return 1
        cfg.apps = new_apps
        save_config(cfg)
        print(f"Removed {app_name}.")
        return 0

    labels = [f"{a.name} ({a.bundle_id})" for a in cfg.apps]
    idx = _choose_from_list("Choose app to remove", labels)
    removed = cfg.apps.pop(idx)
    save_config(cfg)
    print(f"Removed {removed.name}.")
    return 0


def print_status(cfg: Config) -> int:
    if not cfg.apps:
        print("No apps configured. Run `./ios-resign add` or `./ios-resign setup`.")
        return 0

    now = datetime.now(timezone.utc)
    print(f"{'APP':<16} {'AGE':<8} {'PROFILE UNTIL':<18} {'LEFT':<10} {'STATE'}")
    print("-" * 68)
    for app in cfg.apps:
        age = install_age_days(app.bundle_id, now=now.timestamp())
        age_s = f"{age}d" if age is not None else "never"
        exp = earliest_expiry(
            bundle_ids=app.all_bundle_ids,
            team_id=cfg.team_id,
            include_prefix_extensions=not bool(app.extension_bundle_ids),
        )
        exp_s = format_local_dt(exp)
        if exp is None:
            left_s = "-"
            state = f"{YELLOW}MISSING{RESET}"
        else:
            hrs = int((exp - now).total_seconds() // 3600)
            if hrs <= 0:
                left_s = "expired"
                state = f"{RED}EXPIRED{RESET}"
            else:
                left_s = f"{hrs // 24}d {hrs % 24}h"
                due, _ = is_app_due(app, cfg, now=now)
                state = f"{YELLOW}DUE{RESET}" if due else f"{GREEN}OK{RESET}"
        print(f"{app.name:<16} {age_s:<8} {exp_s:<18} {left_s:<10} {state}")
    return 0


def run_doctor() -> int:
    print(f"{BOLD}iOS Auto-Resign — Doctor{RESET}\n")

    # 1. Tools
    for tool in ("xcodebuild", "xcrun", "security", "openssl"):
        ok = shutil.which(tool) is not None
        mark = f"{GREEN}✓{RESET}" if ok else f"{RED}✗{RESET}"
        print(f"  {mark} {tool}: {shutil.which(tool) or 'missing'}")
    xcg = shutil.which("xcodegen")
    print(f"  {DIM}• xcodegen (optional): {xcg or 'not installed'}{RESET}")

    # 2. Team IDs
    teams = detect_team_ids()
    if teams:
        print(f"  {GREEN}✓{RESET} Detected Apple Team ID(s): {', '.join(teams)}")
    else:
        print(f"  {YELLOW}!{RESET} No Apple Development Team ID detected (sign in via Xcode → Settings → Accounts)")

    # 3. Devices
    devices, dev_err = list_ios_devices()
    if dev_err:
        print(f"  {RED}✗{RESET} devicectl error: {dev_err}")
    elif not devices:
        print(f"  {YELLOW}!{RESET} No physical iPhones paired yet")
    else:
        for d in devices:
            mark = f"{GREEN}✓{RESET}" if d.is_reachable else f"{YELLOW}!{RESET}"
            print(f"  {mark} Device: {d.display_label}")

    # 4. Config & Limits
    cfg = load_config()
    if cfg is None:
        print(f"  {YELLOW}!{RESET} Config: not found ({CONFIG_FILE}) — run `./ios-resign setup`")
    else:
        print(f"  {GREEN}✓{RESET} Config: {CONFIG_FILE} ({len(cfg.apps)} app(s), team {cfg.team_id})")
        if len(cfg.apps) > 3:
            print(f"  {YELLOW}!{RESET} {len(cfg.apps)} apps configured — free Apple IDs cap 3 active sideloaded apps on one iPhone")
        app_ids = count_unique_app_ids(team_id=cfg.team_id)
        print(f"  {DIM}• Cached unique App IDs for team {cfg.team_id}: {len(app_ids)} / 10 free weekly limit{RESET}")

    # 5. LaunchAgent
    loaded = is_launch_agent_loaded()
    mark = f"{GREEN}✓{RESET}" if loaded else f"{YELLOW}!{RESET}"
    print(f"  {mark} LaunchAgent ({LAUNCH_AGENT_LABEL}): {'loaded' if loaded else 'not loaded'} ({LAUNCH_AGENT_PLIST})")
    print(f"  {DIM}• Log file: {LOG_FILE}{RESET}")

    if cfg and cfg.apps:
        print()
        print_status(cfg)
    return 0
