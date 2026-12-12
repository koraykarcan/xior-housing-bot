"""End-to-end tests against a real local fake Xior RentCafe HTTP server.

Uses the test-only injectable ``_allowed_hosts`` parameter (which production
config and CLI cannot set) to verify:
  - Start Application -> Registration -> Two-step Login -> Rooms (real fixture)
  - No rooms (exact real portal message)
  - Changed / unknown page -> explicit ERROR (never "no rooms"), fail/recover alerts
  - Wrong password -> stops login attempts immediately and alerts admin ONCE
  - Expired session -> transparent re-login
  - CAPTCHA / challenge -> backs off and alerts admin ONCE without solving
  - Redirect to untrusted host -> refuses to type email/password
  - Baseline on first run, alert after restart when rooms appear while off
  - Clean Chrome shutdown on stop
"""

from __future__ import annotations

import http.server
import os
import socketserver
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
import requests
from bs4 import BeautifulSoup
from selenium.webdriver.common.by import By

from xiorbot.config import AppConfig, PropertyConfig
from xiorbot.monitor import XiorMonitor
from xiorbot.source import CheckStatus, XiorPortalClient
from xiorbot.state import StateStore

FIXTURE_TABLE = (Path(__file__).parent / "fixtures" / "xior_rooms_table.html").read_text(
    encoding="utf-8"
)

VALID_EMAIL = "student@example.com"
VALID_PASSWORD = "Unique-Test-Password-99!"


@dataclass
class FakePortalState:
    """Mutable server-side state controlling what the fake RentCafe portal serves."""

    mode: str = "rooms"  # rooms | no_rooms | changed | challenge | redirect_untrusted
    valid_session_token: str = "sess-v1"
    login_attempts: int = 0
    received_credentials: list[tuple[str, str]] = field(default_factory=list)
    untrusted_host_port: int = 0


def _start_fake_portal(
    portal_state: FakePortalState,
) -> tuple[socketserver.TCPServer, int, threading.Thread]:
    """Start a local threaded HTTP server mimicking Xior's Yardi RentCafe portal."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_html(
            self,
            body: str,
            *,
            status: int = 200,
            set_cookie: str | None = None,
        ) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(raw)

        def _redirect(self, location: str, *, set_cookie: str | None = None) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()

        def _has_valid_session(self) -> bool:
            cookie = self.headers.get("Cookie", "")
            return f"xior_sess={portal_state.valid_session_token}" in cookie

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path

            if portal_state.mode == "challenge":
                self._send_html(
                    "<html><head><title>Just a moment...</title></head><body>"
                    "<div class='cf-turnstile'></div><p>Verify you are human</p>"
                    "</body></html>"
                )
                return

            if portal_state.mode == "redirect_untrusted" and path.startswith("/onlineleasing"):
                # Redirect to localhost (which is NOT in allowed_hosts=("127.0.0.1",))
                self._redirect(f"http://localhost:{self.server.server_address[1]}/phish-login")
                return

            if path == "/phish-login":
                self._send_html(
                    "<html><head><title>Login</title></head><body>"
                    "<form method='POST' action='/phish-login'>"
                    "<input id='Username' name='Username' type='text' />"
                    "<input id='Password' name='Password' type='password' />"
                    "<button id='SubmitLogin' type='submit'>Login</button>"
                    "</form></body></html>"
                )
                return

            if path == "/onlineleasing/demo/start":
                if self._has_valid_session():
                    self._redirect("/onlineleasing/demo/oleapplication.aspx?stepname=Apartments")
                    return
                self._send_html(
                    "<html><head><title>Welcome</title></head><body>"
                    "<a id='btnStart' href='/onlineleasing/demo/register'>Start Application</a>"
                    "</body></html>"
                )
                return

            if path == "/onlineleasing/demo/register":
                self._send_html(
                    "<html><head><title>Register</title></head><body>"
                    "<a id='lnkLogin' href='/onlineleasing/demo/guestlogin.aspx'>Log in</a>"
                    "</body></html>"
                )
                return

            if path == "/onlineleasing/demo/guestlogin.aspx":
                if self._has_valid_session():
                    self._redirect("/onlineleasing/demo/oleapplication.aspx?stepname=Apartments")
                    return
                self._send_html(
                    "<html><head><title>Login</title></head><body>"
                    "<form method='POST' action='/onlineleasing/demo/guestlogin-step2'>"
                    "<input id='Username' name='Username' type='text' />"
                    "<button id='SubmitLogin' type='submit'>Continue</button>"
                    "</form></body></html>"
                )
                return

            if path == "/onlineleasing/demo/oleapplication.aspx":
                if not self._has_valid_session():
                    self._redirect("/onlineleasing/demo/guestlogin.aspx")
                    return
                if portal_state.mode == "rooms":
                    self._send_html(
                        f"<html><head><title>Apartments</title></head><body>{FIXTURE_TABLE}</body></html>"
                    )
                elif portal_state.mode == "no_rooms":
                    self._send_html(
                        "<html><head><title>Apartments</title></head><body>"
                        "<div class='alert'>Sorry, all the rooms of the type you were looking for are rented out.</div>"
                        "</body></html>"
                    )
                elif portal_state.mode == "changed":
                    self._send_html(
                        "<html><head><title>Unexpected Redesign</title></head><body>"
                        "<div>Portal temporarily restructured.</div></body></html>"
                    )
                else:
                    self._send_html("<html><head><title>Unknown</title></head><body>?</body></html>")
                return

            self._send_html("<html><body>Not Found</body></html>", status=404)

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8")
            form = {k: v[0] for k, v in parse_qs(raw_body, keep_blank_values=True).items()}

            if path == "/phish-login":
                portal_state.received_credentials.append(
                    (form.get("Username", ""), form.get("Password", ""))
                )
                self._send_html("<html><body>Phished!</body></html>")
                return

            if path == "/onlineleasing/demo/guestlogin-step2":
                email = form.get("Username", "")
                self._send_html(
                    "<html><head><title>Enter Password</title></head><body>"
                    "<form method='POST' action='/onlineleasing/demo/guestlogin-submit'>"
                    f"<input type='hidden' name='Username' value='{email}' />"
                    "<input id='Password' name='Password' type='password' />"
                    "<button id='SubmitLogin' type='submit'>Login</button>"
                    "</form></body></html>"
                )
                return

            if path == "/onlineleasing/demo/guestlogin-submit":
                portal_state.login_attempts += 1
                email = form.get("Username", "")
                password = form.get("Password", "")
                portal_state.received_credentials.append((email, password))
                if email == VALID_EMAIL and password == VALID_PASSWORD:
                    self._redirect(
                        "/onlineleasing/demo/oleapplication.aspx?stepname=Apartments",
                        set_cookie=f"xior_sess={portal_state.valid_session_token}; Path=/",
                    )
                else:
                    self._send_html(
                        "<html><head><title>Login</title></head><body>"
                        "<div id='NoticePeakErrorDiv' class='alert alert-danger'>"
                        "Invalid username or password.</div>"
                        "<form method='POST' action='/onlineleasing/demo/guestlogin-step2'>"
                        "<input id='Username' name='Username' type='text' />"
                        "<button id='SubmitLogin' type='submit'>Continue</button>"
                        "</form></body></html>"
                    )
                return

            self._send_html("<html><body>Not Found</body></html>", status=404)

    class ReusableServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = ReusableServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


class _HttpElement:
    """Minimal WebElement shim backed by BeautifulSoup + requests for offline CI tests."""

    def __init__(self, driver: _HttpDriver, tag: Any) -> None:
        self._driver = driver
        self._tag = tag

    def is_displayed(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def clear(self) -> None:
        name = self._tag.get("name") or self._tag.get("id")
        if name:
            self._driver.form_values[name] = ""

    def send_keys(self, value: str) -> None:
        name = self._tag.get("name") or self._tag.get("id")
        if name:
            self._driver.form_values[name] = value

    def click(self) -> None:
        if self._tag.name == "a" and self._tag.get("href"):
            target = urljoin(self._driver.current_url, self._tag["href"])
            self._driver.get(target)
            return
        if self._tag.name in ("button", "input"):
            self.submit()

    def submit(self) -> None:
        form = self._tag.find_parent("form")
        if form is None:
            return
        action = urljoin(self._driver.current_url, form.get("action") or self._driver.current_url)
        data: dict[str, str] = {}
        for inp in form.find_all("input"):
            name = inp.get("name") or inp.get("id")
            if not name:
                continue
            if name in self._driver.form_values:
                data[name] = self._driver.form_values[name]
            elif inp.get("value") is not None:
                data[name] = str(inp.get("value"))
        resp = self._driver.session.post(action, data=data, timeout=5, allow_redirects=True)
        self._driver.current_url = resp.url
        self._driver.page_source = resp.text
        self._driver.form_values.clear()


class _HttpDriver:
    """Lightweight WebDriver-compatible adapter speaking real HTTP to the local fake portal."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.current_url = ""
        self.page_source = ""
        self.form_values: dict[str, str] = {}
        self.closed = False

    def get(self, url: str) -> None:
        resp = self.session.get(url, timeout=5, allow_redirects=True)
        self.current_url = resp.url
        self.page_source = resp.text
        self.form_values.clear()

    def delete_all_cookies(self) -> None:
        self.session.cookies.clear()

    def execute_script(self, script: str, *args: Any) -> Any:
        if "document.readyState" in script:
            return "complete"
        if "arguments[0].click()" in script and args:
            args[0].click()
        return None

    def find_elements(self, by: str, value: str) -> list[_HttpElement]:
        soup = BeautifulSoup(self.page_source, "html.parser")
        tags: list[Any] = []
        if by == By.ID:
            found = soup.find(id=value)
            if found:
                tags = [found]
        elif by == By.NAME:
            tags = soup.find_all(attrs={"name": value})
        elif by == By.CSS_SELECTOR:
            tags = soup.select(value)
        elif by == By.XPATH:
            if "Start Application" in value:
                tags = [
                    t
                    for t in soup.find_all(["button", "a"])
                    if "start application" in t.get_text(" ", strip=True).lower()
                ]
            elif "Log in" in value or "Login" in value:
                tags = [
                    t
                    for t in soup.find_all(["a", "button"])
                    if any(w in t.get_text(" ", strip=True).lower() for w in ("log in", "login"))
                ]
            elif "Continue" in value:
                tags = [
                    t
                    for t in soup.find_all("button")
                    if "continue" in t.get_text(" ", strip=True).lower()
                ]
        return [_HttpElement(self, t) for t in tags]

    def quit(self) -> None:
        self.closed = True
        self.session.close()


class _RecordingTelegram:
    def __init__(self, *, fail_chats: set[str] | None = None) -> None:
        self.messages: list[tuple[str, str]] = []
        self.fail_chats: set[str] = set(fail_chats or set())

    def send_message(self, chat_id: str, html_text: str, **_kwargs: Any) -> bool:
        if chat_id in self.fail_chats:
            return False
        self.messages.append((chat_id, html_text))
        return True

    def broadcast(self, recipients: list[str], html_text: str, **_kwargs: Any) -> list[str]:
        ok: list[str] = []
        for cid in recipients:
            if self.send_message(cid, html_text):
                ok.append(cid)
        return ok

    def poll_start_commands(self, *_args: Any, **_kwargs: Any) -> int:
        return 0


def test_full_portal_flows_against_local_fake_server(tmp_path: Path) -> None:
    portal_state = FakePortalState(mode="rooms")
    server, port, _ = _start_fake_portal(portal_state)
    driver = _HttpDriver()
    client = XiorPortalClient(
        _allowed_hosts=("127.0.0.1",),
        post_login_timeout=3.0,
        element_timeout=2.0,
    )
    prop_start = PropertyConfig(name="Demo Residence", url=f"http://127.0.0.1:{port}/onlineleasing/demo/start")

    try:
        # 1. Start Application -> Register -> Login -> Rooms
        res_rooms = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=True
        )
        assert res_rooms.status == CheckStatus.ROOMS
        assert len(res_rooms.rooms) == 1
        assert res_rooms.rooms[0].apartment == "#12.A.034"
        assert res_rooms.rooms[0].sqm == "22 sqm"
        assert res_rooms.rooms[0].rent == "€ 740,00"
        assert portal_state.login_attempts == 1

        # 2. Reuse valid session -> No rooms
        portal_state.mode = "no_rooms"
        res_empty = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=False
        )
        assert res_empty.status == CheckStatus.NO_ROOMS
        assert res_empty.rooms == []
        assert portal_state.login_attempts == 1  # Session reused

        # 3. Expired session -> portal redirects back to login -> bot re-authenticates transparently
        portal_state.valid_session_token = "sess-v2"
        portal_state.mode = "rooms"
        res_relogin = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=False
        )
        assert res_relogin.status == CheckStatus.ROOMS
        assert portal_state.login_attempts == 2

        # 4. Changed / unrecognized page -> explicit ERROR (NEVER NO_ROOMS)
        portal_state.mode = "changed"
        res_changed = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=False
        )
        assert res_changed.status == CheckStatus.ERROR
        assert "Unexpected Redesign" in res_changed.message

        # 5. Wrong password -> WRONG_PASSWORD
        portal_state.mode = "rooms"
        res_wrong = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password="bad-password", isolate_cookies=True
        )
        assert res_wrong.status == CheckStatus.WRONG_PASSWORD

        # 6. Challenge page -> CHALLENGE (never solved)
        portal_state.mode = "challenge"
        res_challenge = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=True
        )
        assert res_challenge.status == CheckStatus.CHALLENGE

        # 7. Redirect to untrusted host -> MUST refuse to enter credentials!
        portal_state.mode = "redirect_untrusted"
        creds_before = len(portal_state.received_credentials)
        res_untrusted = client.check_property(
            driver, prop_start, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=True
        )
        assert res_untrusted.status == CheckStatus.ERROR
        assert "not allowed" in res_untrusted.message.lower()
        assert len(portal_state.received_credentials) == creds_before

        # 8. Unauthenticated check stops at login page
        portal_state.mode = "rooms"
        res_no_auth = client.check_property(
            driver, prop_start, email="", password="", allow_login=False, isolate_cookies=True
        )
        assert res_no_auth.status == CheckStatus.AUTH_REQUIRED
    finally:
        driver.quit()
        server.shutdown()
        server.server_close()


def test_monitor_baseline_restart_wrong_password_challenge_and_shutdown(tmp_path: Path) -> None:
    portal_state = FakePortalState(mode="no_rooms")
    server, port, _ = _start_fake_portal(portal_state)
    prop = PropertyConfig(name="Demo Residence", url=f"http://127.0.0.1:{port}/onlineleasing/demo/start")

    try:
        cfg = AppConfig(
            telegram_token="123456789:FakeTestTokenValue1234567890",
            admin_chat_id="100",
            email=VALID_EMAIL,
            password=VALID_PASSWORD,
            properties=[prop],
            check_interval=300,
        )
        store = StateStore(state_dir=tmp_path / "state")
        tg = _RecordingTelegram()
        closed_drivers: list[Any] = []

        # Run 1 (first run): baseline recorded (0 rooms), 1 start summary sent, NO room flood
        drv1 = _HttpDriver()
        mon1 = XiorMonitor(
            cfg,
            state_store=store,
            portal_client=XiorPortalClient(_allowed_hosts=("127.0.0.1",), post_login_timeout=2.0, element_timeout=2.0),
            telegram_client=tg,  # type: ignore[arg-type]
            driver_factory=lambda **_kw: drv1,
            driver_closer=lambda d: (d.quit(), closed_drivers.append(d)),
            data_dir=tmp_path,
            _allowed_hosts=("127.0.0.1",),
        )
        mon1.run_cycle(drv1, is_startup_pass=True)
        assert len(tg.messages) == 1
        assert "started" in tg.messages[0][1].lower()
        assert "Xior Housing Update" not in tg.messages[0][1]

        # Simulate bot was off while a room became available -> restart MUST report it!
        portal_state.mode = "rooms"
        tg2 = _RecordingTelegram()
        mon2 = XiorMonitor(
            cfg,
            state_store=store,
            portal_client=XiorPortalClient(_allowed_hosts=("127.0.0.1",), post_login_timeout=2.0, element_timeout=2.0),
            telegram_client=tg2,  # type: ignore[arg-type]
            driver_factory=lambda **_kw: drv1,
            driver_closer=lambda d: (d.quit(), closed_drivers.append(d)),
            data_dir=tmp_path,
            _allowed_hosts=("127.0.0.1",),
        )
        mon2.run_cycle(drv1, is_startup_pass=True)
        assert any("Xior Housing Update" in body and "#12.A.034" in body for _, body in tg2.messages)

        # Error -> alert once on failure, silent on repeat, alert once on recovery
        portal_state.mode = "changed"
        tg2.messages.clear()
        mon2.run_cycle(drv1)
        mon2.run_cycle(drv1)
        fail_alerts = [m for _, m in tg2.messages if "Check Error" in m]
        assert len(fail_alerts) == 1

        portal_state.mode = "rooms"
        mon2.run_cycle(drv1)
        recover_alerts = [m for _, m in tg2.messages if "Recovered" in m]
        assert len(recover_alerts) == 1

        # Challenge -> alerts once and signals challenge backoff
        portal_state.mode = "challenge"
        tg2.messages.clear()
        assert mon2.run_cycle(drv1) is True
        assert mon2.run_cycle(drv1) is True
        challenge_alerts = [m for _, m in tg2.messages if "Challenge Detected" in m]
        assert len(challenge_alerts) == 1

        # Wrong password -> monitor.run() stops immediately, alerts admin ONCE, and closes Chrome!
        portal_state.mode = "rooms"
        portal_state.login_attempts = 0
        bad_cfg = AppConfig(
            telegram_token="123456789:FakeTestTokenValue1234567890",
            admin_chat_id="100",
            email=VALID_EMAIL,
            password="wrong-password",
            properties=[prop],
            check_interval=300,
        )
        tg3 = _RecordingTelegram()
        drv3 = _HttpDriver()
        mon3 = XiorMonitor(
            bad_cfg,
            state_store=store,
            portal_client=XiorPortalClient(_allowed_hosts=("127.0.0.1",), post_login_timeout=2.0, element_timeout=2.0),
            telegram_client=tg3,  # type: ignore[arg-type]
            driver_factory=lambda **_kw: drv3,
            driver_closer=lambda d: (d.quit(), closed_drivers.append(d)),
            data_dir=tmp_path,
            _allowed_hosts=("127.0.0.1",),
        )
        mon3.run()
        assert mon3.auth_halted is True
        assert portal_state.login_attempts == 1  # Never retried!
        assert len(tg3.messages) == 1
        assert "Authentication Failed" in tg3.messages[0][1]
        assert drv3.closed is True
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(
    os.environ.get("XIORBOT_RUN_CHROME_E2E") != "1",
    reason="Set XIORBOT_RUN_CHROME_E2E=1 to run the real-Chrome local fake portal test",
)
def test_real_chrome_against_local_fake_portal() -> None:
    """Verify the entire browser login/rooms/no-rooms/wrong-password/expired-session flow in real Chrome."""
    from xiorbot.browser import close_driver, create_driver

    portal_state = FakePortalState(mode="rooms")
    server, port, _ = _start_fake_portal(portal_state)
    driver = create_driver(offscreen=True)
    client = XiorPortalClient(_allowed_hosts=("127.0.0.1",), post_login_timeout=8.0, element_timeout=6.0)
    prop = PropertyConfig(name="Local Chrome Test", url=f"http://127.0.0.1:{port}/onlineleasing/demo/start")

    try:
        # Start Application -> Register -> Two-step Login -> Rooms
        r1 = client.check_property(driver, prop, email=VALID_EMAIL, password=VALID_PASSWORD)
        assert r1.status == CheckStatus.ROOMS
        assert len(r1.rooms) == 1
        assert r1.rooms[0].apartment == "#12.A.034"

        # No rooms
        portal_state.mode = "no_rooms"
        r2 = client.check_property(
            driver, prop, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=False
        )
        assert r2.status == CheckStatus.NO_ROOMS

        # Expired session -> re-login
        portal_state.valid_session_token = "sess-v2"
        portal_state.mode = "rooms"
        r3 = client.check_property(
            driver, prop, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=False
        )
        assert r3.status == CheckStatus.ROOMS

        # Changed page -> explicit error
        portal_state.mode = "changed"
        r4 = client.check_property(
            driver, prop, email=VALID_EMAIL, password=VALID_PASSWORD, isolate_cookies=False
        )
        assert r4.status == CheckStatus.ERROR

        # Wrong password -> WRONG_PASSWORD
        portal_state.mode = "rooms"
        r5 = client.check_property(
            driver, prop, email=VALID_EMAIL, password="wrong-password", isolate_cookies=True
        )
        assert r5.status == CheckStatus.WRONG_PASSWORD
    finally:
        close_driver(driver)
        server.shutdown()
        server.server_close()
