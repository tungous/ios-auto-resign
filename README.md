# ios-auto-resign

Keep free-Apple-ID Xcode iOS apps (and their **Widgets / App Extensions**) alive automatically in the background on macOS — no paid Apple Developer Program, no external dependencies, and no manual 7-day clicking.

## How it works

Free Apple ID provisioning profiles expire **7 days from creation**. Normally Xcode reuses a valid local cached profile until it expires, so reinstalling early doesn't extend it.

`ios-auto-resign` solves this cleanly:
1. A macOS **LaunchAgent** checks every **30 minutes** (and catches up whenever your Mac wakes from sleep).
2. When all profiles have **≥ 4 days left**, it exits in `< 0.2s` without touching Xcode or your iPhone.
3. Once any app's earliest profile (including its widget extensions) drops below **4 days left** (~every 3 days), it:
   - Verifies your iPhone is actually reachable over Wi-Fi or USB.
   - Stashes the cached `.mobileprovision` files aside (and restores them automatically if anything fails).
   - Rebuilds with `xcodebuild -allowProvisioningUpdates` — forcing Apple to mint fresh **+7-day** profiles early.
   - For apps with Widgets/Extensions, builds cleanly with `ENABLE_DEBUG_DYLIB=NO` so WidgetKit never gets stuck on *"Unable to load"*.
   - Installs over Wi-Fi or USB via `xcrun devicectl device install app` (preserving all app data and Home/Lock Screen widgets).

That gives you a **4-day retry window** to catch any moment your Mac is awake on the same Wi-Fi as your iPhone.

---

## Supported projects

- Standard **Xcode projects** (`.xcodeproj` — SwiftUI, UIKit)
- **Xcode workspaces** (`.xcworkspace` — CocoaPods, **Flutter** `ios/Runner.xcworkspace`, **React Native**)
- **XcodeGen** (`project.yml`)
- Apps with **WidgetKit** / App Extensions (`PlugIns/*.appex`)

> **Note:** This tool builds from Xcode source projects. It does **not** re-sign pre-built `.ipa` binaries without source code.

---

## One-time prerequisites

### On your Mac
1. **Xcode** installed from the Mac App Store (Python 3.9+ from Xcode Command Line Tools is used automatically — no Homebrew or `pip` required).
2. Open **Xcode → Settings → Accounts** and sign in with your free Apple ID (Personal Team).

### On your iPhone
1. Plug your iPhone into your Mac via USB once and tap **Trust This Computer**.
2. Enable **Developer Mode**: **Settings → Privacy & Security → Developer Mode → ON** (reboot when prompted).
3. Enable **Wi-Fi debugging**: in Xcode open **Window → Devices and Simulators** → select your iPhone → check **Connect via network**.
4. After the **first** install, trust your developer certificate once: **Settings → General → VPN & Device Management → Developer App → Trust**. *(Subsequent early renewals with the same certificate stay trusted automatically.)*

### Free Apple ID limits to know
- **Max 3 active sideloaded apps** installed on an iPhone at the same time (widgets inside an app don't count as separate apps).
- **Max 10 App IDs per rolling 7 days** (1 app + 1 widget extension = 2 App IDs; renewing existing apps reuses their App IDs).
- **Unsupported capabilities on free accounts:** Remote Push Notifications (APNs — local notifications/reminders still work), iCloud/CloudKit, Sign in with Apple, Associated Domains.

---

## Quick start (2 commands)

```bash
git clone https://github.com/tungous/ios-auto-resign.git ~/Developer/ios-auto-resign
cd ~/Developer/ios-auto-resign
./ios-resign setup
```

The interactive setup wizard walks you through:
1. Auto-detecting your Apple **Team ID**
2. Picking your paired **iPhone**
3. Adding your **Xcode apps** (drag-and-drop project folders; auto-detects `.xcworkspace`/`.xcodeproj`/XcodeGen, schemes, bundle IDs, `.app` names, and widgets)
4. Choosing **notifications**:
   - **macOS native notifications** (built-in)
   - Optional **Discord** webhook
   - Optional **Telegram** bot (`@BotFather` token + `@userinfobot` chat ID)
   - Optional **generic JSON webhook** or **custom command hook**
5. Installing and starting the background **LaunchAgent**

---

## Commands

| Command | Description |
| --- | --- |
| `./ios-resign setup` | Run the interactive step-by-step setup wizard |
| `./ios-resign status` | Show install age, earliest profile expiry, and days remaining |
| `./ios-resign run [app]` | Re-sign and install all apps (or one named app) right now |
| `./ios-resign add` | Add another Xcode app |
| `./ios-resign remove [app]` | Remove an app from your config |
| `./ios-resign doctor` | Check Xcode, Team ID, iPhone reachability, App ID count, and LaunchAgent |
| `./ios-resign test-notify` | Send a test notification to all enabled channels |
| `./ios-resign uninstall` | Stop and remove the background LaunchAgent |

---

## Where files are stored (never inside this repo)

- **Config:** `~/.config/ios-auto-resign/config.json`
- **Notification secrets (`chmod 600`):** `~/.config/ios-auto-resign/notify.env`
- **State & isolated build caches:** `~/.local/state/ios-auto-resign/`
- **LaunchAgent:** `~/Library/LaunchAgents/com.ios-auto-resign.agent.plist`
- **Logs (auto-rotated at 5 MB):** `~/Library/Logs/ios-auto-resign.log`

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `No Accounts` / `Invalid credentials in keychain` | Xcode's session expired (rare, usually every few months). Open **Xcode → Settings → Accounts** and sign back in. |
| `Device unavailable` / `CoreDeviceError 4000` | Mac and iPhone aren't on the same Wi-Fi (or public Wi-Fi like eduroam blocks device-to-device traffic). Plug in via USB or wait until both are on home Wi-Fi — it retries every 30 min. |
| `CoreDeviceError 4016` | Unlock your iPhone once and retry. |
| Widgets say *"Unable to load"* | Make sure `has_widgets: true` is enabled for the app (runs `clean build` with `ENABLE_DEBUG_DYLIB=NO`), then run `./ios-resign run <AppName>`. |
| *"Untrusted Developer"* popup on iPhone | **Settings → General → VPN & Device Management → Developer App → Trust**. |
