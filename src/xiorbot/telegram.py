"""Telegram Bot API client with HTML escaping, 429 backoff, message chunking, and /start rate limiting."""

from __future__ import annotations

import html
import logging
import threading
import time
from datetime import datetime
from typing import Any

import requests

from xiorbot.config import is_allowed_portal_host
from xiorbot.redaction import redact_text, register_secrets
from xiorbot.state import Room

logger = logging.getLogger("xiorbot.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LENGTH = 4096
SAFE_CHUNK_LIMIT = 3900
DEFAULT_TIMEOUT = 15
MAX_RETRY_AFTER = 120


class TelegramError(RuntimeError):
    """Raised on explicit Telegram API failures (never contains the bot token)."""


def escape_html(value: Any) -> str:
    """Escape any remote or user-supplied value for Telegram HTML parse_mode."""
    return html.escape(str(value or ""), quote=True)


def shorten(text: str, limit: int = 500) -> str:
    """Put portal text on one line and cap it, so splitting a message never cuts an HTML tag."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def split_html_message(text: str, limit: int = SAFE_CHUNK_LIMIT) -> list[str]:
    """Split a message into chunks strictly under Telegram's 4096-char limit."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current_lines:
                chunks.append("".join(current_lines).rstrip())
                current_lines = []
                current_len = 0
            # Hard-wrap an exceptionally long single line
            for start in range(0, len(line), limit):
                chunks.append(line[start : start + limit].rstrip())
            continue

        if current_len + len(line) > limit and current_lines:
            chunks.append("".join(current_lines).rstrip())
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += len(line)

    if current_lines:
        chunks.append("".join(current_lines).rstrip())

    return [c for c in chunks if c]


def format_room_update(
    *,
    property_name: str,
    property_url: str,
    rooms: list[Room],
    previous_count: int | None = None,
    _allowed_hosts: tuple[str, ...] | None = None,
) -> str:
    """Format a room availability change as a safe Telegram HTML message."""
    safe_name = escape_html(property_name)
    if previous_count is not None and len(rooms) > previous_count:
        headline = "📈 <b>New rooms available</b>"
    elif previous_count is not None and len(rooms) < previous_count:
        headline = "📉 <b>Availability changed</b>"
    else:
        headline = "🔄 <b>Room details updated</b>"

    count_line = f"<b>Available rooms: {len(rooms)}</b>"
    if previous_count is not None:
        count_line += f" (was {previous_count})"

    lines = [
        "🏠 <b>Xior Housing Update</b>",
        f"📍 <b>{safe_name}</b>",
        "",
        headline,
        count_line,
        "",
    ]

    for idx, room in enumerate(rooms, start=1):
        lines.append(f"<b>Room #{idx}</b>")
        if room.apartment:
            lines.append(f"• Apartment: <code>{escape_html(shorten(room.apartment))}</code>")
        if room.sqm:
            lines.append(f"• Size: {escape_html(room.sqm)}")
        if room.rent:
            lines.append(f"• Rent: {escape_html(room.rent)}")
        if room.date_available:
            lines.append(f"• Available: {escape_html(room.date_available)}")
        if room.restrictions:
            lines.append(f"• Restrictions: {escape_html(shorten(room.restrictions))}")
        lines.append("")

    if is_allowed_portal_host(property_url, _allowed_hosts=_allowed_hosts):
        safe_url = escape_html(property_url)
        lines.append(f'🔗 <a href="{safe_url}">Open Xior Portal</a>')
        lines.append("")

    lines.append(f"🕒 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if rooms:
        lines.append("Book directly on the Xior portal before the room is taken.")
    else:
        lines.append("All rooms are currently taken. Monitoring continues.")

    return "\n".join(lines)


def format_start_summary(
    *,
    baselines: list[tuple[str, int | None]],
    interval_sec: int,
    offscreen: bool,
) -> str:
    """Format the single startup summary message sent to the admin."""
    lines = [
        "🟢 <b>Xior Housing Bot started</b>",
        "",
        f"• Check interval: <b>{interval_sec}s</b> (+ jitter)",
        f"• Chrome mode: <b>{'off-screen' if offscreen else 'visible'}</b>",
        "",
        "<b>Monitored residences (baseline):</b>",
    ]
    for name, count in baselines:
        status = "first check failed, will retry" if count is None else f"<b>{count}</b> available room(s)"
        lines.append(f"• {escape_html(name)}: {status}")
    lines.append("")
    lines.append(f"🕒 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return "\n".join(lines)


class TelegramClient:
    """Minimal, safe Telegram Bot API client."""

    def __init__(
        self,
        token: str,
        *,
        session: requests.Session | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        api_base: str = TELEGRAM_API_BASE,
        start_rate_limit_sec: float = 24 * 3600.0,
        global_start_rate_limit_sec: float = 5.0,
    ) -> None:
        self._token = token.strip()
        register_secrets(self._token)
        self._session = session or requests.Session()
        self._timeout = timeout
        self._api_base = api_base.rstrip("/")
        self._last_update_id = 0
        self._start_rate_limit_sec = start_rate_limit_sec
        self._global_start_rate_limit_sec = global_start_rate_limit_sec
        self._last_start_by_chat: dict[str, float] = {}
        self._last_start_global: float = 0.0

    def _endpoint(self, method: str) -> str:
        return f"{self._api_base}/bot{self._token}/{method}"

    def _request(
        self,
        http_method: str,
        api_method: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        stop_event: threading.Event | None = None,
        max_attempts: int = 3,
    ) -> dict[str, Any] | None:
        if not self._token:
            raise TelegramError("Telegram bot token is not configured.")

        url = self._endpoint(api_method)
        for attempt in range(max_attempts):
            if stop_event and stop_event.is_set():
                return None
            try:
                resp = self._session.request(
                    http_method,
                    url,
                    json=json_body,
                    params=params,
                    timeout=self._timeout,
                    verify=True,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                safe_err = redact_text(str(exc))
                logger.warning("Telegram %s request failed (attempt %d): %s", api_method, attempt + 1, safe_err)
                if attempt + 1 < max_attempts:
                    self._sleep(1.5 * (attempt + 1), stop_event)
                    continue
                return None

            if resp.status_code == 429:
                retry_after = 5.0
                try:
                    body = resp.json()
                    retry_after = float(body.get("parameters", {}).get("retry_after", 5.0))
                except Exception:
                    pass
                retry_after = max(1.0, min(retry_after, float(MAX_RETRY_AFTER)))
                logger.warning(
                    "Telegram rate limited (429) on %s; waiting %.1fs before retry.",
                    api_method,
                    retry_after,
                )
                if attempt + 1 < max_attempts:
                    self._sleep(retry_after, stop_event)
                    continue
                return None

            if resp.status_code >= 500 and attempt + 1 < max_attempts:
                logger.warning("Telegram %s server error HTTP %d; retrying.", api_method, resp.status_code)
                self._sleep(2.0 * (attempt + 1), stop_event)
                continue

            try:
                data = resp.json()
            except ValueError:
                logger.warning("Telegram %s returned non-JSON response (HTTP %d).", api_method, resp.status_code)
                return None

            if not resp.ok or not data.get("ok"):
                desc = redact_text(str(data.get("description", f"HTTP {resp.status_code}")))
                logger.warning("Telegram %s rejected: %s", api_method, desc)
                return None

            return data

        return None

    @staticmethod
    def _sleep(seconds: float, stop_event: threading.Event | None) -> None:
        if stop_event is not None:
            stop_event.wait(timeout=seconds)
        else:
            time.sleep(seconds)

    def send_message(
        self,
        chat_id: str,
        html_text: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Send an HTML message to *chat_id*, chunking if needed to stay under 4096 chars."""
        if not chat_id or not self._token:
            return False

        safe_text = redact_text(html_text)
        chunks = split_html_message(safe_text, limit=SAFE_CHUNK_LIMIT)
        all_ok = True
        for chunk in chunks:
            if len(chunk) >= MAX_MESSAGE_LENGTH:
                chunk = chunk[: MAX_MESSAGE_LENGTH - 1]
            data = self._request(
                "POST",
                "sendMessage",
                json_body={
                    "chat_id": str(chat_id),
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                stop_event=stop_event,
            )
            if data is None:
                all_ok = False
                break
        return all_ok

    def broadcast(
        self,
        recipients: list[str],
        html_text: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> list[str]:
        """Send *html_text* to each recipient and return the list of chat IDs that succeeded."""
        succeeded: list[str] = []
        for cid in dict.fromkeys(r.strip() for r in recipients if r and r.strip()):
            if stop_event and stop_event.is_set():
                break
            if self.send_message(cid, html_text, stop_event=stop_event):
                succeeded.append(cid)
        return succeeded

    def send_test_message(self, chat_id: str) -> bool:
        """Send a single verification message to confirm Telegram connectivity."""
        return self.send_message(
            chat_id,
            "✅ <b>Xior Housing Bot test message</b>\n\n"
            "Your Telegram bot token and chat ID are configured correctly.",
        )

    def poll_start_commands(
        self,
        admin_chat_id: str,
        known_chat_ids: set[str],
        *,
        stop_event: threading.Event | None = None,
        now: float | None = None,
    ) -> int:
        """Poll getUpdates for ``/start`` messages from unknown users.

        Unknown users are NEVER auto-subscribed; instead, the admin receives a
        rate-limited notification containing the sender's chat ID so the admin
        can add them manually if desired.

        Returns the number of admin notifications sent.
        """
        if not self._token or not admin_chat_id:
            return 0

        data = self._request(
            "GET",
            "getUpdates",
            params={
                "offset": self._last_update_id + 1,
                "timeout": 0,
                "allowed_updates": '["message"]',
            },
            stop_event=stop_event,
            max_attempts=1,
        )
        if not data:
            return 0

        notified = 0
        current_time = time.monotonic() if now is None else now
        for update in data.get("result", []):
            uid = int(update.get("update_id", 0))
            if uid > self._last_update_id:
                self._last_update_id = uid

            msg = update.get("message") or {}
            text = str(msg.get("text") or "").strip()
            if not text.startswith("/start"):
                continue

            chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
            if not chat_id or chat_id == str(admin_chat_id).strip() or chat_id in known_chat_ids:
                continue

            # Rate limit per sender and globally to prevent admin flood
            last_sender = self._last_start_by_chat.get(chat_id, -1e9)
            if current_time - last_sender < self._start_rate_limit_sec:
                continue
            if current_time - self._last_start_global < self._global_start_rate_limit_sec:
                continue

            from_user = msg.get("from") or {}
            username = from_user.get("username")
            first_name = from_user.get("first_name") or ""
            display = f"@{username}" if username else (first_name or "(no username)")

            alert = (
                "🆕 <b>Telegram /start request</b>\n\n"
                f"• User: {escape_html(display)}\n"
                f"• Chat ID: <code>{escape_html(chat_id)}</code>\n\n"
                "This user was <b>not</b> auto-subscribed. "
                "Add their Chat ID to your config if you want them to receive alerts."
            )
            if self.send_message(admin_chat_id, alert, stop_event=stop_event):
                self._last_start_by_chat[chat_id] = current_time
                self._last_start_global = current_time
                notified += 1

        return notified

    def detect_chat_id(
        self,
        *,
        timeout_sec: int = 30,
        poll_interval: float = 2.0,
    ) -> tuple[str, str] | None:
        """Wait for a new private ``/start`` message and return ``(chat_id, sender_name)``.

        Anyone can message a bot, so the caller must ask the user to confirm the sender.
        """
        deadline = time.monotonic() + timeout_sec
        # Skip messages that were already waiting before the user was asked to send one
        old = self._request("GET", "getUpdates", params={"offset": -1, "timeout": 0}, max_attempts=1)
        offset = max((int(u.get("update_id", 0)) + 1 for u in (old or {}).get("result", [])), default=0)
        while time.monotonic() < deadline:
            data = self._request(
                "GET",
                "getUpdates",
                params={"offset": offset, "timeout": 0, "allowed_updates": '["message"]'},
                max_attempts=1,
            )
            if data:
                for update in data.get("result", []):
                    uid = int(update.get("update_id", 0))
                    offset = max(offset, uid + 1)
                    msg = update.get("message") or {}
                    text = str(msg.get("text") or "").strip()
                    chat = msg.get("chat") or {}
                    chat_id = str(chat.get("id", "")).strip()
                    if chat_id and text.startswith("/start") and chat.get("type", "private") == "private":
                        return chat_id, str(chat.get("username") or chat.get("first_name") or "unknown name")
            time.sleep(poll_interval)
        return None
