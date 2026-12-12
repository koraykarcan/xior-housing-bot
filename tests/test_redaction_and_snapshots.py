"""Tests for secret redaction filter and opt-in 7-day debug snapshots."""

from __future__ import annotations

import logging
import os
import stat
import time
from pathlib import Path

from xiorbot.redaction import (
    REDACTED,
    RedactingFilter,
    SecretRedactor,
    clear_secrets,
    redact_text,
    register_secrets,
)
from xiorbot.snapshots import cleanup_old_snapshots, save_snapshot, snapshots_dir
from xiorbot.state import Room


def test_redacting_filter_scrubs_token_and_password_from_logs_and_exceptions() -> None:
    redactor = SecretRedactor()
    token = "987654321:AAFakeSecretTokenValue1234567890"
    password = "My!Unique@Xior#Password"
    redactor.register(token, password)

    records: list[str] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    test_logger = logging.getLogger("xiorbot.test.redaction")
    test_logger.handlers.clear()
    test_logger.filters.clear()
    test_logger.propagate = False
    test_logger.setLevel(logging.DEBUG)

    handler = CaptureHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(RedactingFilter(redactor))
    test_logger.addHandler(handler)

    test_logger.error("Failed calling https://api.telegram.org/bot%s/sendMessage", token)
    test_logger.warning("Login failed with password=%s", password)
    try:
        raise RuntimeError(f"boom url=https://api.telegram.org/bot{token}/getUpdates pw={password}")
    except RuntimeError:
        test_logger.exception("Unhandled exception")

    joined = "\n".join(records)
    assert token not in joined
    assert password not in joined
    assert REDACTED in joined


def test_snapshots_opt_in_0600_stripped_and_7_day_retention(tmp_path: Path) -> None:
    clear_secrets()
    register_secrets("123456789:FakeTelegramToken12345678901234", "SecretXiorPass!")

    # Disabled by default: nothing created
    disabled_out = save_snapshot(
        enabled=False,
        property_name="Demo Residence",
        status="error",
        html_content='<input value="alice@example.com">',
        data_dir=tmp_path,
    )
    assert disabled_out == {}
    assert not snapshots_dir(tmp_path).exists()

    # Create an 8-day-old file to verify pruning
    snap_dir = snapshots_dir(tmp_path)
    snap_dir.mkdir(parents=True, exist_ok=True)
    stale_file = snap_dir / "2020-01-01_old.html"
    stale_file.write_text("old", encoding="utf-8")
    old_mtime = time.time() - (8 * 24 * 3600)
    os.utime(stale_file, (old_mtime, old_mtime))

    created = save_snapshot(
        enabled=True,
        property_name="Demo Residence",
        status="rooms",
        html_content=(
            '<form><input id="Email" value="student@example.com" />'
            '<input id="Password" value="SecretXiorPass!" />'
            '<p>Debug token 123456789:FakeTelegramToken12345678901234</p></form>'
        ),
        rooms=[Room(apartment="#101", sqm="20 sqm", rent="€ 700,00", date_available="1-10-2026")],
        url="https://demo.securerc.co.uk/onlineleasing/demo/guestlogin.aspx",
        error="SecretXiorPass!",
        data_dir=tmp_path,
    )

    assert "html" in created and "meta" in created
    assert not stale_file.exists()

    html_saved = created["html"].read_text(encoding="utf-8")
    meta_saved = created["meta"].read_text(encoding="utf-8")
    assert "student@example.com" not in html_saved
    assert "SecretXiorPass!" not in html_saved
    assert "SecretXiorPass!" not in meta_saved
    assert "123456789:FakeTelegramToken12345678901234" not in html_saved

    if os.name == "posix":
        assert stat.S_IMODE(created["html"].stat().st_mode) == 0o600
        assert stat.S_IMODE(created["meta"].stat().st_mode) == 0o600

    # Explicit cleanup call on fresh files removes 0
    assert cleanup_old_snapshots(tmp_path) == 0
    clear_secrets()
    assert redact_text("clean") == "clean"
