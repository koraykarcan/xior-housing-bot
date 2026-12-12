"""Polling monitor loop with clean stop, baseline handling, delivery tracking, and fail-safe alerts."""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from xiorbot.browser import close_driver, create_driver, driver_is_alive
from xiorbot.config import (
    AppConfig,
    ConfigError,
    PropertyConfig,
    validate_interval,
)
from xiorbot.redaction import redact_text, register_secrets
from xiorbot.snapshots import save_snapshot
from xiorbot.source import CheckResult, CheckStatus, XiorPortalClient
from xiorbot.state import StateStore
from xiorbot.telegram import (
    TelegramClient,
    escape_html,
    format_room_update,
    format_start_summary,
    shorten,
)

logger = logging.getLogger("xiorbot.monitor")

BROWSER_RECYCLE_SEC = 12 * 3600
MIN_JITTER_SEC = 5.0
MAX_JITTER_SEC = 20.0
CHALLENGE_BASE_BACKOFF_SEC = 600
CHALLENGE_MAX_BACKOFF_SEC = 1800
INTER_PROPERTY_DELAY_SEC = 3.0
MAX_UNCONFIRMED_LOGINS = 3


class XiorMonitor:
    """Long-running Xior housing monitor controlled via ``stop_event``."""

    def __init__(
        self,
        config: AppConfig,
        *,
        state_store: StateStore | None = None,
        portal_client: XiorPortalClient | None = None,
        telegram_client: TelegramClient | None = None,
        driver_factory: Callable[..., Any] = create_driver,
        driver_closer: Callable[[Any], None] = close_driver,
        data_dir: Path | None = None,
        stop_event: threading.Event | None = None,
        jitter_fn: Callable[[], float] | None = None,
        _allowed_hosts: tuple[str, ...] | None = None,
    ) -> None:
        self.config = config
        self.state_store = state_store or StateStore(
            state_dir=(data_dir / "state") if data_dir else None
        )
        self.portal_client = portal_client or XiorPortalClient(
            _allowed_hosts=_allowed_hosts
        )
        self.telegram = telegram_client or TelegramClient(config.telegram_token)
        self._driver_factory = driver_factory
        self._driver_closer = driver_closer
        self._data_dir = data_dir
        self.stop_event = stop_event or threading.Event()
        self._jitter_fn = jitter_fn or (lambda: random.uniform(MIN_JITTER_SEC, MAX_JITTER_SEC))
        self._allowed_hosts = _allowed_hosts

        self._lock = threading.Lock()
        self._chrome_failing = False
        self._property_health: dict[str, str] = {}  # url -> "ok" | "fail" | "challenge"
        self._challenge_streak = 0
        self._unconfirmed_logins = 0
        self._auth_halted = False
        self._last_status: dict[str, Any] = {}
        self._start_summary_sent = False

        register_secrets(config.telegram_token, config.password)

    @property
    def auth_halted(self) -> bool:
        return self._auth_halted

    def get_last_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_status)

    def stop(self) -> None:
        """Signal the monitor loop to stop cleanly."""
        logger.info("Stopping Xior monitor...")
        self.stop_event.set()

    def validate_for_run(self) -> None:
        """Ensure configuration has all required fields before starting the loop."""
        validate_interval(self.config.check_interval)
        if not self.config.properties:
            raise ConfigError(
                "No Xior properties configured. Add one with `xiorbot add-property` or `xiorbot init`."
            )
        if not self.config.email or not self.config.password:
            raise ConfigError(
                "Xior account email and password are required to run monitoring."
            )
        if not self.config.telegram_token or not self.config.admin_chat_id:
            raise ConfigError(
                "Telegram bot token and admin chat ID are required to run monitoring."
            )

    def _alert_admin(self, html_text: str) -> bool:
        if not self.config.admin_chat_id:
            return False
        return self.telegram.send_message(
            self.config.admin_chat_id,
            html_text,
            stop_event=self.stop_event,
        )

    def _handle_health_transition(self, prop: PropertyConfig, result: CheckResult) -> None:
        prev = self._property_health.get(prop.url)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        safe_name = escape_html(prop.name)

        if result.status in (CheckStatus.ROOMS, CheckStatus.NO_ROOMS):
            if prev in ("fail", "challenge"):
                logger.info("[%s] Recovered from previous %s state.", prop.name, prev)
                self._alert_admin(
                    f"✅ <b>[Xior Recovered — {safe_name}]</b>\n\n"
                    f"Monitoring is working again.\n"
                    f"Available rooms: <b>{len(result.rooms)}</b>\n"
                    f"🕒 {now_str}"
                )
            self._property_health[prop.url] = "ok"
            return

        if result.status == CheckStatus.CHALLENGE:
            if prev != "challenge":
                logger.warning("[%s] Anti-bot challenge detected: %s", prop.name, result.message)
                self._alert_admin(
                    f"⚠️ <b>[Xior Challenge Detected — {safe_name}]</b>\n\n"
                    f"A CAPTCHA or anti-bot verification page appeared:\n"
                    f"<code>{escape_html(shorten(redact_text(result.message)))}</code>\n\n"
                    "The bot will not attempt to solve it. Backing off before retrying. "
                    "If this persists, try running with visible Chrome (<code>offscreen: false</code>).\n"
                    f"🕒 {now_str}"
                )
            self._property_health[prop.url] = "challenge"
            return

        if result.status == CheckStatus.ERROR:
            if prev != "fail":
                logger.error("[%s] Check failed: %s", prop.name, result.message)
                self._alert_admin(
                    f"🔴 <b>[Xior Check Error — {safe_name}]</b>\n\n"
                    f"Details: <code>{escape_html(shorten(redact_text(result.message)))}</code>\n"
                    "This was <b>not</b> treated as zero rooms. "
                    "The bot will keep retrying and alert you once it recovers.\n"
                    f"🕒 {now_str}"
                )
            self._property_health[prop.url] = "fail"

    def _process_property_result(
        self,
        prop: PropertyConfig,
        result: CheckResult,
        *,
        is_startup_pass: bool = False,
    ) -> tuple[str, int] | None:
        """Process one ``CheckResult``, update state, and send notifications as needed.

        Returns ``(prop.name, room_count)`` for startup summary inclusion when healthy.
        """
        save_snapshot(
            enabled=self.config.debug_snapshots,
            property_name=prop.name,
            status=result.status.value,
            html_content=result.page_html,
            rooms=result.rooms if result.status in (CheckStatus.ROOMS, CheckStatus.NO_ROOMS) else [],
            url=result.final_url or prop.url,
            error=result.message if result.status not in (CheckStatus.ROOMS, CheckStatus.NO_ROOMS) else None,
            data_dir=self._data_dir,
        )

        with self._lock:
            self._last_status = {
                "time": datetime.now().strftime("%H:%M:%S"),
                "property": prop.name,
                "status": result.status.value.upper(),
                "rooms": len(result.rooms),
                "message": redact_text(result.message),
            }

        # Wrong password: stop login attempts immediately and alert admin ONCE
        if result.status == CheckStatus.WRONG_PASSWORD:
            if not self._auth_halted:
                self._auth_halted = True
                logger.error(
                    "[%s] Authentication failed (wrong email or password): %s. "
                    "Stopping monitoring to prevent account lockout.",
                    prop.name,
                    redact_text(result.message),
                )
                self._alert_admin(
                    f"🔐 <b>[Xior Authentication Failed — {escape_html(prop.name)}]</b>\n\n"
                    f"The portal rejected your Xior credentials:\n"
                    f"<code>{escape_html(shorten(redact_text(result.message)))}</code>\n\n"
                    "Monitoring has been <b>stopped</b> so repeated retries do not lock your account. "
                    "Update your email/password and restart the bot."
                )
            self.stop_event.set()
            return None

        if result.status == CheckStatus.AUTH_REQUIRED:
            self._handle_health_transition(
                prop,
                CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ERROR,
                    message=result.message or "Credentials required.",
                    page_html=result.page_html,
                    final_url=result.final_url,
                ),
            )
            return None

        self._handle_health_transition(prop, result)

        if result.status not in (CheckStatus.ROOMS, CheckStatus.NO_ROOMS):
            return None

        state = self.state_store.load(prop.name, prop.url)
        rooms = result.rooms

        if not state.initialized:
            self.state_store.record_baseline(state, rooms)
            logger.info(
                "[%s] Baseline recorded: %d available room(s).",
                prop.name,
                len(rooms),
            )
            return (prop.name, len(rooms))

        recipients = self.config.recipient_ids()
        needs_delivery, target_recipients = self.state_store.pending_recipients_for_change(
            state, rooms, recipients
        )
        if needs_delivery and target_recipients:
            prev_count = len(state.seen_rooms)
            msg = format_room_update(
                property_name=prop.name,
                property_url=prop.url,
                rooms=rooms,
                previous_count=prev_count,
                _allowed_hosts=self._allowed_hosts,
            )
            logger.info(
                "[%s] Availability changed (%d -> %d room(s)); notifying %d recipient(s).",
                prop.name,
                prev_count,
                len(rooms),
                len(target_recipients),
            )
            succeeded = self.telegram.broadcast(
                target_recipients,
                msg,
                stop_event=self.stop_event,
            )
            marked = self.state_store.record_delivery_attempt(
                state,
                rooms,
                succeeded,
                recipients,
            )
            if not marked:
                logger.warning(
                    "[%s] Telegram delivery failed for all recipients; "
                    "keeping previous state so alert will retry next cycle.",
                    prop.name,
                )
            elif len(succeeded) < len(target_recipients):
                logger.warning(
                    "[%s] Partial Telegram delivery (%d/%d succeeded); "
                    "remaining recipients will be retried without resending duplicates.",
                    prop.name,
                    len(succeeded),
                    len(target_recipients),
                )
        elif not is_startup_pass:
            logger.info("[%s] No change (%d room(s)).", prop.name, len(rooms))

        return (prop.name, len(rooms))

    def _check(self, driver: Any, prop: PropertyConfig) -> CheckResult:
        """Check one residence, keeping the login session between cycles when that is safe."""

        def attempt(*, isolate_cookies: bool) -> CheckResult:
            return self.portal_client.check_property(
                driver,
                prop,
                email=self.config.email,
                password=self.config.password,
                allow_login=True,
                isolate_cookies=isolate_cookies,
                stop_event=self.stop_event,
            )

        # Residences may need separate sessions, so only a single one can reuse its login.
        # Fewer logins mean less risk of Xior locking the account.
        reuse = len(self.config.properties) == 1 and self._property_health.get(prop.url) == "ok"
        result = attempt(isolate_cookies=not reuse)
        if reuse and result.status == CheckStatus.ERROR and not result.login_unconfirmed:
            logger.info("[%s] Saved session did not work; starting a new one.", prop.name)
            result = attempt(isolate_cookies=True)
        return result

    def _count_unconfirmed_logins(self, result: CheckResult) -> None:
        """Treat repeated logins that lead nowhere as a rejected password, whatever the language."""
        if result.status in (CheckStatus.ROOMS, CheckStatus.NO_ROOMS):
            self._unconfirmed_logins = 0
        elif result.login_unconfirmed:
            self._unconfirmed_logins += 1
            if self._unconfirmed_logins >= MAX_UNCONFIRMED_LOGINS:
                result.status = CheckStatus.WRONG_PASSWORD
                result.message = (
                    f"{self._unconfirmed_logins} logins in a row ended on the login page again."
                )

    def run_cycle(
        self,
        driver: Any,
        *,
        is_startup_pass: bool = False,
    ) -> bool:
        """Check every configured property once. Returns True if a challenge was encountered."""
        any_challenge = False
        baselines: list[tuple[str, int]] = []

        for idx, prop in enumerate(self.config.properties):
            if self.stop_event.is_set():
                break

            logger.info("Checking [%s]...", prop.name)
            try:
                result = self._check(driver, prop)
            except Exception as exc:
                safe_err = redact_text(str(exc))
                logger.error("[%s] Unexpected check error: %s", prop.name, safe_err)
                result = CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ERROR,
                    message=f"Unexpected error: {safe_err}",
                )

            self._count_unconfirmed_logins(result)
            if result.status == CheckStatus.CHALLENGE:
                any_challenge = True

            summary_item = self._process_property_result(
                prop,
                result,
                is_startup_pass=is_startup_pass,
            )
            if summary_item is not None:
                baselines.append(summary_item)

            if self._auth_halted or self.stop_event.is_set():
                break

            if idx + 1 < len(self.config.properties):
                if self.stop_event.wait(timeout=INTER_PROPERTY_DELAY_SEC):
                    break

        if is_startup_pass and not self._start_summary_sent and not self._auth_halted:
            self._start_summary_sent = True
            counts = dict(baselines)
            self._alert_admin(
                format_start_summary(
                    baselines=[(p.name, counts.get(p.name)) for p in self.config.properties],
                    interval_sec=self.config.check_interval,
                    offscreen=self.config.offscreen,
                )
            )

        if not self.stop_event.is_set() and not self._auth_halted:
            known_ids = set(self.config.recipient_ids())
            self.telegram.poll_start_commands(
                self.config.admin_chat_id,
                known_ids,
                stop_event=self.stop_event,
            )

        return any_challenge

    def run(self) -> None:
        """Start Chrome and run the monitoring loop until ``stop_event`` is set or auth halts."""
        self.validate_for_run()
        logger.info(
            "Starting Xior monitor (%d residence(s), interval=%ds, offscreen=%s).",
            len(self.config.properties),
            self.config.check_interval,
            self.config.offscreen,
        )

        driver = self._driver_factory(offscreen=self.config.offscreen)
        browser_started_at = time.monotonic()
        is_first_pass = True

        try:
            while not self.stop_event.is_set():
                cycle_started_at = time.monotonic()

                # Restart Chrome after a crash, and periodically to keep memory usage bounded
                expired = time.monotonic() - browser_started_at >= BROWSER_RECYCLE_SEC
                if driver is None or expired or not driver_is_alive(driver):
                    logger.info("Restarting Chrome (%s)...", "12h uptime" if expired else "not responding")
                    self._driver_closer(driver)
                    driver = None
                    try:
                        driver = self._driver_factory(offscreen=self.config.offscreen)
                    except Exception as exc:
                        logger.error("Could not start Chrome: %s", redact_text(str(exc)))
                        if not self._chrome_failing:
                            self._chrome_failing = True
                            self._alert_admin(
                                "🔴 <b>Chrome could not be restarted.</b>\n"
                                "No residence is being checked. The bot keeps retrying."
                            )
                        self.stop_event.wait(timeout=float(self.config.check_interval))
                        continue
                    if self._chrome_failing:
                        self._chrome_failing = False
                        self._alert_admin("✅ <b>Chrome is running again.</b>")
                    browser_started_at = time.monotonic()

                saw_challenge = self.run_cycle(driver, is_startup_pass=is_first_pass)
                is_first_pass = False

                if self._auth_halted or self.stop_event.is_set():
                    break

                if saw_challenge:
                    self._challenge_streak += 1
                    backoff = min(
                        CHALLENGE_BASE_BACKOFF_SEC * (2 ** (self._challenge_streak - 1)),
                        CHALLENGE_MAX_BACKOFF_SEC,
                    )
                    wait_sec = float(backoff) + max(0.0, float(self._jitter_fn()))
                    logger.warning(
                        "Challenge active (streak=%d); backing off for %.0fs.",
                        self._challenge_streak,
                        wait_sec,
                    )
                else:
                    self._challenge_streak = 0
                    elapsed = time.monotonic() - cycle_started_at
                    jitter = max(0.0, float(self._jitter_fn()))
                    wait_sec = max(0.0, float(self.config.check_interval) - elapsed) + jitter

                if self.stop_event.wait(timeout=wait_sec):
                    break
        finally:
            logger.info("Shutting down Chrome browser...")
            self._driver_closer(driver)
            logger.info("Xior monitor stopped cleanly.")
