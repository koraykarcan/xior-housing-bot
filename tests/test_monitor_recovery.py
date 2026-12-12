"""Chrome crash recovery, honest start summary, and unreadable room tables."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from xiorbot.config import AppConfig, PropertyConfig
from xiorbot.monitor import XiorMonitor
from xiorbot.parser import PageState, classify_page
from xiorbot.source import CheckResult, CheckStatus
from xiorbot.state import StateStore


class _Driver:
    def __init__(self) -> None:
        self.dead = False

    @property
    def current_url(self) -> str:
        if self.dead:
            raise RuntimeError("chrome not reachable")
        return "about:blank"


class _Telegram:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send_message(self, _chat_id: str, text: str, **_kw: Any) -> bool:
        self.messages.append(text)
        return True

    def poll_start_commands(self, *_args: Any, **_kw: Any) -> None:
        return None


class _NoWait:
    """Stop event whose waits return at once."""

    def __init__(self) -> None:
        self.flag = False

    def is_set(self) -> bool:
        return self.flag

    def set(self) -> None:
        self.flag = True

    def wait(self, timeout: float | None = None) -> bool:
        return self.flag


def test_crashed_chrome_is_restarted_and_failed_first_check_is_not_zero_rooms(tmp_path: Path) -> None:
    drivers: list[_Driver] = []
    launches: list[str] = []
    stop = _NoWait()
    telegram = _Telegram()

    def launch(**_kw: Any) -> _Driver:
        launches.append("try")
        if len(launches) == 2:
            raise RuntimeError("cannot start chrome")
        drivers.append(_Driver())
        return drivers[-1]

    class _Portal:
        def check_property(self, driver: _Driver, prop: PropertyConfig, **_kw: Any) -> CheckResult:
            if len(drivers) == 1:
                driver.dead = True
                return CheckResult(prop.name, prop.url, CheckStatus.ERROR, message="crashed")
            stop.set()
            return CheckResult(prop.name, prop.url, CheckStatus.NO_ROOMS)

    XiorMonitor(
        AppConfig(
            telegram_token="123456789:replace-me",
            admin_chat_id="100",
            email="student@example.com",
            password="replace-me",
            properties=[PropertyConfig(name="Demo", url="https://demo.securerc.co.uk/onlineleasing/demo/guestlogin.aspx")],
            check_interval=300,
        ),
        state_store=StateStore(state_dir=tmp_path / "state"),
        portal_client=_Portal(),  # type: ignore[arg-type]
        telegram_client=telegram,  # type: ignore[arg-type]
        driver_factory=launch,
        driver_closer=lambda _d: None,
        data_dir=tmp_path,
        stop_event=stop,  # type: ignore[arg-type]
    ).run()

    assert len(launches) == 3  # start, failed restart, successful restart
    assert len(drivers) == 2
    summary = next(m for m in telegram.messages if "Bot started" in m)
    assert "first check failed" in summary
    assert "available room(s)" not in summary
    assert sum("could not be restarted" in m for m in telegram.messages) == 1


def test_unreadable_room_rows_are_never_no_rooms() -> None:
    html = """<html><body><p>Other types are rented out.</p>
    <table class="availableUnits"><tr><td data-label="Kamer">12</td><td data-label="Prijs">700</td></tr></table>
    </body></html>"""
    state, rooms, detail = classify_page(html)
    assert state == PageState.UNKNOWN
    assert rooms == []
    assert "could not be read" in detail
