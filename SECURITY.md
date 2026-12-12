# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in `xior-housing-bot`, please do **not** open a public GitHub issue.

Instead, report it privately via GitHub Security Advisories on [`koraykarcan/xior-housing-bot`](https://github.com/koraykarcan/xior-housing-bot/security/advisories/new) or contact the maintainer directly.

Please include:
- A clear description of the issue and its potential impact.
- Steps to reproduce or a minimal proof of concept.
- The version of `xiorbot`, Python, and operating system affected.

## Security Practices in This Project

- **Credentials**: Xior email/password and Telegram bot tokens can be supplied via environment variables (`XIORBOT_EMAIL`, `XIORBOT_PASSWORD`, `XIORBOT_TELEGRAM_TOKEN`, `XIORBOT_ADMIN_CHAT_ID`). Environment-provided values are never written back to disk. Config and state files are written atomically with mode `0600` on POSIX systems.
- **Use a unique password**: Because Xior requires account login in Chrome to check availability, always use a dedicated password for your Xior account that you do not reuse on any other service.
- **Host validation**: Portal URLs must use `https://` and belong to `securerc.co.uk` (or a subdomain of it). Credentials are only typed into a login form after verifying that the **current** browser host (post-redirect) and the address the form posts to pass the same check.
- **Redaction**: A redacting logging filter prevents Telegram bot tokens and Xior passwords from appearing in logs, exception summaries, GUI logs, or admin alerts.
- **Opt-in debug snapshots**: Debug HTML/metadata snapshots are disabled by default. When enabled, they are stored in the per-user data directory with mode `0600`, automatically pruned after 7 days, and stripped of form values, scripts and email addresses. They can still contain other personal details shown on a logged-in page, so review them before sharing.
- **No self-modifying auto-updater**: The built-in update check only queries the public GitHub Releases API and opens the release page in your browser.
