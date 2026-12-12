"""Regression tests for the pre-release security review."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Any
from unittest import mock

import pytest

from xiorbot import _LooseVersion
from xiorbot.cli import configure_logging
from xiorbot.config import (
    AppConfig,
    ConfigError,
    PropertyConfig,
    is_allowed_portal_host,
    validate_and_normalize_portal_url,
)
from xiorbot.discovery import is_allowed_catalog_url
from xiorbot.monitor import XiorMonitor
from xiorbot.redaction import SecretRedactor
from xiorbot.snapshots import save_snapshot
from xiorbot.source import CheckResult, CheckStatus, XiorPortalClient
from xiorbot.telegram import TelegramClient

PORTAL = "https://xior.securerc.co.uk/onlineleasing/city-a/guestlogin.aspx"
PASSWORD = "My!Pass Word\"123\\abc&'x"


@pytest.mark.parametrize(
    "url",
    [
        "https://other.example\\.securerc.co.uk/onlineleasing/x/guestlogin.aspx",
        "https://other.example%5c.securerc.co.uk/login",
        "https://.securerc.co.uk/login",
        "https://@securerc.co.uk/login",
        "https://securerc.co.uk.other.example/login",
        "http://xior.securerc.co.uk/login",
    ],
)
def test_lookalike_portal_addresses_are_rejected(url: str) -> None:
    assert not is_allowed_portal_host(url)
    with pytest.raises(ConfigError):
        validate_and_normalize_portal_url(url)


def test_lookalike_catalog_addresses_are_rejected() -> None:
    assert is_allowed_catalog_url("https://www.xiorstudenthousing.eu/netherlands/")
    assert not is_allowed_catalog_url("https://other.example\\.xiorstudenthousing.eu/")
    assert not is_allowed_catalog_url("https://user:pw@www.xiorstudenthousing.eu/")


def test_every_encoding_of_the_password_is_redacted() -> None:
    from html import escape
    from urllib.parse import quote, quote_plus

    redactor = SecretRedactor()
    redactor.register(PASSWORD)
    for form in (
        PASSWORD,
        quote(PASSWORD, safe=""),
        quote_plus(PASSWORD),
        json.dumps(PASSWORD),
        repr(PASSWORD),
        escape(PASSWORD),
    ):
        assert "Word" not in redactor.redact(f"before {form} after"), form


def test_verbose_logging_never_enables_selenium_debug_output() -> None:
    root = logging.getLogger()
    level = root.level
    try:
        configure_logging(verbose=True)
        name = "selenium.webdriver.remote.remote_connection"
        assert not logging.getLogger(name).isEnabledFor(logging.DEBUG)
    finally:
        root.setLevel(level)


def _login_page_driver(url: str, targets: list[str]) -> mock.Mock:
    driver = mock.Mock(current_url=url, page_source="<form></form>")
    driver.execute_script.return_value = targets
    return driver


@pytest.mark.parametrize(
    ("url", "targets", "allowed"),
    [
        (PORTAL, [PORTAL], True),
        (PORTAL, [], True),
        (PORTAL, ["https://other.example/steal"], False),
        (PORTAL, ["http://xior.securerc.co.uk/login"], False),
        ("https://other.example/login", [PORTAL], False),
    ],
)
def test_login_form_target_is_checked(url: str, targets: list[str], allowed: bool) -> None:
    prop = PropertyConfig("A", PORTAL)
    refused = XiorPortalClient()._refuse_unsafe_form(
        _login_page_driver(url, targets), prop, mock.Mock()
    )
    assert (refused is None) == allowed


class _Client:
    def __init__(self, results: list[CheckResult]) -> None:
        self.results = results
        self.isolated: list[bool] = []

    def check_property(self, driver: Any, prop: Any, **options: Any) -> CheckResult:
        self.isolated.append(options["isolate_cookies"])
        return self.results.pop(0)


def _monitor(tmp_path: Any, results: list[CheckResult]) -> tuple[XiorMonitor, _Client]:
    client = _Client(results)
    config = AppConfig(
        telegram_token="123456789:replace-me",
        admin_chat_id="1",
        email="student@example.com",
        password="unique",
        properties=[PropertyConfig("A", PORTAL)],
    )
    telegram = mock.Mock()
    monitor = XiorMonitor(
        config, portal_client=client, telegram_client=telegram, data_dir=tmp_path  # type: ignore[arg-type]
    )
    return monitor, client


def _result(status: CheckStatus, **extra: Any) -> CheckResult:
    return CheckResult("A", PORTAL, status, **extra)


def test_login_session_is_reused_and_renewed_when_it_stops_working(tmp_path: Any) -> None:
    ok, broken = CheckStatus.NO_ROOMS, CheckStatus.ERROR
    monitor, client = _monitor(tmp_path, [_result(ok), _result(ok), _result(broken), _result(ok)])
    for _ in range(3):
        monitor.run_cycle(None)
    assert client.isolated == [True, False, False, True]
    assert monitor._property_health[PORTAL] == "ok"


def test_repeated_unexplained_login_failures_stop_the_bot(tmp_path: Any) -> None:
    failures = [_result(CheckStatus.CHALLENGE, login_unconfirmed=True) for _ in range(3)]
    monitor, _ = _monitor(tmp_path, failures)
    monitor.run_cycle(None)
    monitor.run_cycle(None)
    assert not monitor.auth_halted
    monitor.run_cycle(None)
    assert monitor.auth_halted


def test_snapshot_drops_personal_data(tmp_path: Any) -> None:
    html = (
        "<body><p>Hello student@example.com</p><script>var phone='0612345678'</script>"
        "<input value='secret'></body>"
    )
    files = save_snapshot(
        enabled=True,
        property_name="A",
        status="error",
        html_content=html,
        url=f"{PORTAL}?applicantId=42",
        data_dir=tmp_path,
    )
    saved = "".join(path.read_text(encoding="utf-8") for path in files.values())
    for private in ("student@example.com", "0612345678", "secret", "applicantId"):
        assert private not in saved
    if os.name == "posix":
        assert all(path.stat().st_mode & 0o077 == 0 for path in files.values())


def test_chat_detection_skips_old_messages_and_groups() -> None:
    def update(uid: int, chat_id: int, kind: str, name: str) -> dict[str, Any]:
        chat = {"id": chat_id, "type": kind, "first_name": name}
        return {"update_id": uid, "message": {"text": "/start", "chat": chat}}

    client = TelegramClient("123456789:replace-me")
    replies = [
        {"result": [update(5, 666, "private", "Stranger")]},
        {"result": [update(6, 777, "group", "Group"), update(7, 42, "private", "Sam")]},
    ]
    with mock.patch.object(client, "_request", side_effect=replies) as request:
        assert client.detect_chat_id(timeout_sec=5, poll_interval=0) == ("42", "Sam")
    assert request.call_args.kwargs["params"]["offset"] == 6


def test_version_shim_matches_what_the_driver_patcher_needs() -> None:
    version = _LooseVersion("143.0.7499.40")
    assert version.version == [143, 0, 7499, 40]
    assert str(version) == version.vstring == "143.0.7499.40"


@pytest.mark.skipif(
    os.environ.get("XIORBOT_RUN_CHROME_E2E") != "1" or os.name != "posix" or os.geteuid() == 0,
    reason="starts a real Chrome; set XIORBOT_RUN_CHROME_E2E=1",
)
def test_real_chrome_keeps_its_sandbox_and_leaves_no_process() -> None:
    from xiorbot.browser import close_driver, create_driver

    driver = create_driver(offscreen=True)
    pid = driver.browser_pid
    try:
        command = ["ps", "-ww", "-o", "args=", "-p", str(pid)]
        arguments = subprocess.run(command, capture_output=True, text=True, check=True).stdout
        assert "--user-data-dir" in arguments
        assert "--no-sandbox" not in arguments
    finally:
        close_driver(driver)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
