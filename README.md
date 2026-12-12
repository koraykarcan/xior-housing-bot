<div align="center">

<img src="docs/images/banner.svg" alt="Xior Housing Bot — Chrome and Telegram room availability monitor" width="100%"/>

# Xior Housing Bot (Beta)

**Monitor any Xior Student Housing RentCafe residence across Europe via Google Chrome and receive instant Telegram alerts the moment a room becomes available.**

[![CI](https://github.com/koraykarcan/xior-housing-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/koraykarcan/xior-housing-bot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/koraykarcan/xior-housing-bot?include_prereleases&color=7c3aed)](https://github.com/koraykarcan/xior-housing-bot/releases)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3b82f6.svg)](https://www.python.org/downloads/)
[![License: GPL-3.0-or-later](https://img.shields.io/badge/license-GPL--3.0--or--later-6366f1.svg)](LICENSE)

[Quick Start](#quick-start) •
[Choose Your City](#choose-your-city--residences) •
[Telegram Setup](#telegram-setup) •
[Configuration](#configuration) •
[How It Works](#how-it-works) •
[Running 24/7](#running-247) •
[Security & Privacy](#privacy--security) •
[Troubleshooting](#troubleshooting)

</div>

---

> [!WARNING]
> **This bot is in beta.** It is less stable than a simple website monitor: it has to sign in to Xior's portal through Chrome, and reading rooms after a real sign-in has so far only been tested against a simulated portal. Expect errors, keep checking the portal yourself, and please [report problems](https://github.com/koraykarcan/xior-housing-bot/issues).

> [!IMPORTANT]
> **Prerequisites:** Xior's Yardi RentCafe booking portals reject plain HTTP requests and require authentication to view room tables. You need:
> 1. **Google Chrome** installed on the machine running `xiorbot`.
> 2. **Your own Xior account** (register on your residence's Xior portal). **Always use a unique password** dedicated exclusively to your Xior account.

---

## Features

| Capability | Details |
| :--- | :--- |
| **Any City & Country** | Works with any Xior RentCafe portal (`https://*.securerc.co.uk/onlineleasing/...`) across Europe — add as many residences as you want via CLI or GUI. |
| **Live Location Discovery** | `xiorbot locations` queries Xior's public residence catalog in Chrome (Belgium, Denmark, Germany, Netherlands, Poland, Portugal, Spain, Sweden) and can resolve RentCafe portal links. |
| **Real Chrome Engine** | Uses `undetected-chromedriver` in off-screen (invisible) or visible window mode, with automatic Apple Silicon support, 12-hour browser recycling, and orphan-free process shutdown. |
| **Column-Safe Table Parsing** | Parses RentCafe room tables strictly by `data-label` / header name — never by fixed cell index — so hidden or reordered columns never corrupt room details. |
| **Zero-Loss Telegram Alerts** | Records a clean baseline on first run (no flood), reports rooms that appeared while the bot was offline after restarts, and marks changes seen only after at least one recipient receives them — without ever resending duplicates. |
| **Fail-Loud & Lockout-Safe** | Unknown page states raise explicit errors (never reported as "no rooms"). A wrong password stops login attempts immediately and alerts the admin once to prevent account lockout. |
| **Challenge-Aware Backoff** | If a CAPTCHA or anti-bot challenge page appears, the bot backs off and alerts the admin — it never attempts to solve or bypass challenges. |
| **CLI + Desktop GUI** | Run interactively from a terminal, headless as a background service, or through the built-in Tkinter desktop app (packaged as a Windows `.exe` on Releases). |

---

## Desktop GUI

<div align="center">
  <img src="docs/images/gui-screenshot.png" alt="Xior Housing Bot desktop GUI running with demo data" width="90%"/>
  <br/>
  <sub><i>Real capture of the <code>xiorbot gui</code> desktop window populated with demo data. Telegram token and Xior password are masked by default.</i></sub>
</div>

---

## Quick Start

### Option A: Windows Desktop App (No Python Needed)

1. Make sure **Google Chrome** is installed.
2. Download `xiorbot.exe` (and optionally verify it with `SHA256SUMS.txt`) from the newest entry on the [Releases page](https://github.com/koraykarcan/xior-housing-bot/releases).
3. Double-click `xiorbot.exe` to open the desktop window.
4. Enter your **Telegram Bot Token**, **Admin Chat ID**, **Xior email**, and **unique Xior password**.
5. Click **Browse Locations** (or **+ Add Property**) to add one or more Xior residences, click **Save**, click **Test Telegram**, then click **▶ Start Monitoring**.

### Option B: Python Installation (Windows, macOS, Linux)

Requires **Python 3.11+** and **Google Chrome**.

```bash
git clone https://github.com/koraykarcan/xior-housing-bot.git
cd xior-housing-bot
python -m venv .venv

# Activate the virtual environment:
# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

pip install -e ".[gui]"
```

Run the interactive setup wizard:

```bash
xiorbot init
```

Verify Telegram and run a one-off check:

```bash
xiorbot test-telegram
xiorbot check
```

Start continuous monitoring (or launch the desktop window):

```bash
xiorbot run
# or:
xiorbot gui
```

---

## Choose Your City & Residences

`xiorbot` has **no hardcoded default city or country**. You can discover residences across Europe live from Xior's website or paste any residence's RentCafe portal URL directly.

### 1. Discover cities and residences live

```bash
# List all countries, cities, and residences from xiorstudenthousing.eu
xiorbot locations

# Filter by country and/or city and resolve RentCafe portal links (up to 10 residences)
xiorbot locations --country Netherlands --city Eindhoven --resolve
```

Example output (real command run against Xior's live catalog):

```text
Live Xior locations (1 country/countries, 1 cities, 2 residences):

Netherlands:
  Eindhoven (2):
    - Zernikestraat  [https://www.xiorstudenthousing.eu/netherlands/eindhoven/zernikestraat-student-accommodation/]
      portal: https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx
    - Kronehoefstraat  [https://www.xiorstudenthousing.eu/netherlands/eindhoven/kronehoefstraat-student-accommodation/]
      portal: https://kronehoefstraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlekrons-kronehoefstraat-1-11f-eindhoven-200/guestlogin.aspx

Tip: Filter with --country / --city and pass --resolve to look up RentCafe portal links,
or add any residence portal URL directly with `xiorbot add-property`.
```

You can also pass `--json` for machine-readable output, or `--configured` to print your currently saved properties without opening Chrome.

### 2. Add or remove residences

Some Xior residences only show their RentCafe (`securerc.co.uk`) URL after clicking **Book now** / **Apply** / **Login** on Xior's website. Copy that `https://*.securerc.co.uk/onlineleasing/...` link from your browser address bar and add it directly:

```bash
xiorbot add-property \
  --name "My Residence" \
  --url "https://example-xiorstudenthousing.securerc.co.uk/onlineleasing/example-slug/guestlogin.aspx"
```

Tracking parameters (such as `_yTrackUser`, `_yTrackVisit`, `_yTrackReqDT`, and `utm_*`) are stripped automatically. To remove a property:

```bash
xiorbot remove-property --name "My Residence"
```

### 3. One-off read-only check

`xiorbot check` fetches once, prints what it sees, sends **no** Telegram messages, and changes **no** saved state. It works even without Telegram configured:

```bash
xiorbot check --url "https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx"
```

Without Xior account credentials configured, it verifies reachability and stops cleanly at the login page:

```text
Note: No Xior account credentials configured; check will stop at the login page.

Checking: Ad-hoc Property
URL:      https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx
Status:   LOGIN REQUIRED (Stopped at login page (no Xior account credentials provided).)
Page URL: https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx
```

---

## Telegram Setup

1. Open Telegram and start a chat with **[@BotFather](https://t.me/BotFather)**.
2. Send `/newbot`, choose a display name and username (ending in `bot`), and copy the **HTTP API token** (looks like `123456789:AA...`).
3. Open your new bot in Telegram and send `/start`.
4. Run `xiorbot init` and choose **Auto-detect Admin Chat ID** — or send `/start` to your bot while `xiorbot run` is active so your chat ID is logged/forwarded to the admin.
5. Verify delivery with:
   ```bash
   xiorbot test-telegram
   ```

> [!NOTE]
> Sending `/start` from an unknown Telegram account **never** auto-subscribes that user. Instead, the admin receives a rate-limited notification with the sender's chat ID so you can decide whether to add them to `users`.

---

## Configuration

Config and state live in your OS per-user directories via [`platformdirs`](https://pypi.org/project/platformdirs/) (or pass `--config PATH` to any command):

- **macOS**: `~/Library/Application Support/xiorbot/config.json`
- **Linux**: `~/.config/xiorbot/config.json`
- **Windows**: `%LOCALAPPDATA%\xiorbot\config.json`

See [`config.example.json`](config.example.json) and [`.env.example`](.env.example).

| JSON Key | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `telegram_token` | `XIORBOT_TELEGRAM_TOKEN` | `""` | Telegram Bot API token from `@BotFather`. |
| `admin_chat_id` | `XIORBOT_ADMIN_CHAT_ID` | `""` | Primary Telegram chat ID for room alerts, startup summaries, and health alerts. |
| `users` | — | `[]` | Optional list of extra `{ "id": "...", "name": "..." }` recipients for room updates. |
| `email` | `XIORBOT_EMAIL` | `""` | Your Xior RentCafe account email address. |
| `password` | `XIORBOT_PASSWORD` | `""` | Your Xior account password (**use a unique password**). |
| `properties` | — | `[]` | List of `{ "name": "...", "url": "https://*.securerc.co.uk/..." }` residences to watch. |
| `check_interval` | — | `300` | Seconds between cycles (**minimum enforced: `120`**) plus small random jitter. |
| `offscreen` | — | `true` | Position Chrome off-screen (`true`) or show a normal visible browser window (`false`). |
| `debug_snapshots` | — | `false` | Opt-in 7-day debug HTML/metadata snapshots in your user data directory (`0600`, input values stripped). |

Environment variables always override `config.json` at runtime and are **never** written back to disk when saving settings.

---

## How It Works

```mermaid
flowchart LR
    A["Load config &<br/>per-URL state"] --> B["Open portal URL<br/>in Google Chrome"]
    B --> C{"Verify current host<br/>is *.securerc.co.uk"}
    C -- "Untrusted redirect" --> E["Abort & alert admin<br/>(no credentials typed)"]
    C -- "Trusted host" --> D["Step through Start /<br/>Login if needed"]
    D --> F{"Classify page state"}
    F -- "Wrong password" --> G["Stop monitor &<br/>alert admin once"]
    F -- "CAPTCHA / Challenge" --> H["Back off & alert admin<br/>(never solve)"]
    F -- "Unknown page" --> I["Fail-loud error<br/>(never 'no rooms')"]
    F -- "Rooms / No rooms" --> J["Parse by data-label<br/>& compare URL state"]
    J -- "First run" --> K["Save baseline +<br/>send 1 start summary"]
    J -- "Changed" --> L["Send Telegram alerts<br/>(HTML-escaped, <4096 chars)"]
    L -- "≥1 recipient ok" --> M["Atomic 0600 state save<br/>(track delivered IDs)"]
    L -- "All failed" --> N["Keep old state<br/>& retry next cycle"]
```

---

## Running 24/7

Because `xiorbot` drives a real Google Chrome window, run it in a normal user desktop session (Docker is not recommended or needed).

### Windows Task Scheduler

1. Open **Task Scheduler** → **Create Basic Task** → name it `Xior Housing Bot`.
2. Trigger: **When I log on**.
3. Action: **Start a program**:
   - Program/script: path to `xiorbot.exe` (or `.venv\Scripts\xiorbot.exe`).
   - Arguments: `run`
4. Under **Settings**, enable *If the task fails, restart every 5 minutes* and disable *Stop the task if it runs longer than 3 days*.

### Linux (`systemd` user service)

Create `~/.config/systemd/user/xiorbot.service` (requires an active graphical display session such as `DISPLAY=:0`):

```ini
[Unit]
Description=Xior Housing Bot
After=graphical-session.target network-online.target

[Service]
Type=simple
Environment="DISPLAY=:0"
ExecStart=/path/to/xior-housing-bot/.venv/bin/xiorbot run
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

Enable and start it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now xiorbot.service
journalctl --user -u xiorbot.service -f
```

---

## Privacy & Security

- **Use a unique password:** Never reuse a password from email, banking, or university accounts on Xior.
- **Host-verified credential entry:** Portal URLs must use `https://` on `securerc.co.uk` or a subdomain (`.securerc.co.uk`). Before typing your email or password, `xiorbot` verifies that the **current** browser URL (after all redirects) and the address the login form posts to both pass the same host check.
- **Secret redaction:** A logging filter redacts your Telegram bot token (including inside Telegram API URLs) and your Xior password from console logs, exceptions, GUI logs, debug snapshots, and admin alerts.
- **Restricted file permissions:** `config.json`, per-property state files, and opt-in snapshots are written atomically with mode `0600` on POSIX systems.
- **Opt-in debug snapshots:** Disabled by default. When enabled, `<input>` values and `<textarea>` contents as well as scripts and email addresses are removed before saving. A page of a logged-in account can still show other personal details, such as your name, so look through a snapshot before sharing it. Files older than 7 days are deleted automatically.
- **No self-modifying auto-updater:** Checking for updates only queries the public GitHub Releases API (no GitHub token) and opens the official release page in your browser after you confirm.

See [SECURITY.md](SECURITY.md) for vulnerability reporting.

---

## Troubleshooting

| Symptom | Cause & Fix |
| :--- | :--- |
| **Monitor stopped with `Authentication Failed`** | Xior rejected your email or password. `xiorbot` intentionally halts immediately so repeated retries do not lock your account. Verify your credentials in a regular browser, update your config, and restart. |
| **`Challenge Detected` alert & backoff** | A CAPTCHA or Cloudflare verification page appeared. `xiorbot` will not attempt to solve it. Try running with a visible Chrome window (`xiorbot run --visible` or uncheck *Run Chrome off-screen* in the GUI) or increase `check_interval`. |
| **`Check Error` / unrecognized page** | Xior's portal layout or maintenance page changed. Unknown pages are never silently treated as "no rooms". Temporarily enable `debug_snapshots: true` to inspect the scrubbed HTML snapshot in your user data directory. |
| **"Account is tied to an existing or cancelled application"** | Xior shows that application instead of the room list, so there is nothing for the bot to read. Open the portal in a browser, finish or clear the application with Xior, or use another account of yours. |
| **"The portal opened another residence"** | Xior redirected your account to a different residence than the one you configured. `xiorbot` reports an error instead of showing you the wrong rooms. |
| **Chrome fails to start** | Ensure Google Chrome is installed and up to date. On Linux servers without a desktop, an X display (e.g. `xvfb-run`) is required for Chrome. |
| **Telegram `429 Too Many Requests`** | Handled automatically — `xiorbot` honours Telegram's `retry_after` header before retrying. |

---

## Contributing

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup, linting (`ruff check .`), and running the offline test suite (`pytest`).

---

## Disclaimer

This project is an **unofficial**, independent open-source tool and is **not affiliated with, endorsed by, or connected to Xior Student Housing or Yardi RentCafe**.

- Use responsibly and respect Xior's terms of service (the minimum polling interval is enforced at 120 seconds).
- This tool only monitors availability and sends notifications — it **does not** automatically reserve, book, or sign contracts for rooms.

---

## License

Licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)** because it depends on `undetected-chromedriver` (GPL-3.0).

Copyright © 2026 Xior Housing Bot contributors. See [LICENSE](LICENSE) for the full license text.
