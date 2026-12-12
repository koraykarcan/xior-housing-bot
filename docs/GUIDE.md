# Xior Housing Bot: guide

Everything the [README](../README.md) leaves out.

- [Choose Your City & Residences](#choose-your-city--residences)
- [Telegram Setup](#telegram-setup)
- [Configuration](#configuration)
- [How It Works](#how-it-works)
- [Running 24/7](#running-247)
- [Privacy & Security](#privacy--security)
- [Troubleshooting](#troubleshooting)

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

## Configuration

Config and state live in your OS per-user directories via [`platformdirs`](https://pypi.org/project/platformdirs/) (or pass `--config PATH` to any command):

- **macOS**: `~/Library/Application Support/xiorbot/config.json`
- **Linux**: `~/.config/xiorbot/config.json`
- **Windows**: `%LOCALAPPDATA%\xiorbot\config.json`

See [`config.example.json`](../config.example.json) and [`.env.example`](../.env.example).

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

## Privacy & Security

- **Use a unique password:** Never reuse a password from email, banking, or university accounts on Xior.
- **Host-verified credential entry:** Portal URLs must use `https://` on `securerc.co.uk` or a subdomain (`.securerc.co.uk`). Before typing your email or password, `xiorbot` verifies that the **current** browser URL (after all redirects) and the address the login form posts to both pass the same host check.
- **Secret redaction:** A logging filter redacts your Telegram bot token (including inside Telegram API URLs) and your Xior password from console logs, exceptions, GUI logs, debug snapshots, and admin alerts.
- **Restricted file permissions:** `config.json`, per-property state files, and opt-in snapshots are written atomically with mode `0600` on POSIX systems.
- **Opt-in debug snapshots:** Disabled by default. When enabled, `<input>` values and `<textarea>` contents as well as scripts and email addresses are removed before saving. A page of a logged-in account can still show other personal details, such as your name, so look through a snapshot before sharing it. Files older than 7 days are deleted automatically.
- **No self-modifying auto-updater:** Checking for updates only queries the public GitHub Releases API (no GitHub token) and opens the official release page in your browser after you confirm.

See [SECURITY.md](../SECURITY.md) for vulnerability reporting.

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

The header photo in the README is AI-generated.
