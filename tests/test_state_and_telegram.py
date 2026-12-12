"""Tests for atomic state persistence, delivery guarantees, and Telegram client behavior."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from xiorbot.state import Room, StateStore
from xiorbot.telegram import (
    MAX_MESSAGE_LENGTH,
    TelegramClient,
    format_room_update,
    split_html_message,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.ok = 200 <= status_code < 300

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        assert kwargs.get("verify") is True
        assert kwargs.get("timeout") is not None
        return self.responses.pop(0)


def test_state_delivery_outage_and_no_duplicate_resends(tmp_path: Path) -> None:
    store = StateStore(state_dir=tmp_path / "state")
    url = "https://demo.securerc.co.uk/onlineleasing/demo/guestlogin.aspx"
    recipients = ["100", "200"]

    # Initial baseline (0 rooms)
    st = store.load("Demo", url)
    assert not st.initialized
    store.record_baseline(st, [])

    state_file = store.path_for(url)
    assert state_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # New room appears while bot was restarted
    reloaded = store.load("Demo", url)
    assert reloaded.initialized is True
    new_rooms = [Room(apartment="#12.A.034", sqm="22 sqm", rent="€ 740,00", date_available="1-10-2026")]

    needs, targets = store.pending_recipients_for_change(reloaded, new_rooms, recipients)
    assert needs is True
    assert targets == ["100", "200"]

    # Scenario 1: Total Telegram outage -> 0 succeeded -> NOT marked seen!
    marked = store.record_delivery_attempt(reloaded, new_rooms, [], recipients)
    assert marked is False

    reloaded_after_outage = store.load("Demo", url)
    needs2, targets2 = store.pending_recipients_for_change(
        reloaded_after_outage, new_rooms, recipients
    )
    assert needs2 is True
    assert targets2 == ["100", "200"]

    # Scenario 2: Partial delivery -> admin "100" gets it, user "200" fails
    marked_partial = store.record_delivery_attempt(
        reloaded_after_outage, new_rooms, ["100"], recipients
    )
    assert marked_partial is True

    # Next cycle: "100" MUST NOT be resent; only "200" is targeted
    reloaded_partial = store.load("Demo", url)
    needs3, targets3 = store.pending_recipients_for_change(
        reloaded_partial, new_rooms, recipients
    )
    assert needs3 is True
    assert targets3 == ["200"]

    # Complete delivery to "200"
    store.record_delivery_attempt(reloaded_partial, new_rooms, ["200"], recipients)
    reloaded_done = store.load("Demo", url)
    needs4, targets4 = store.pending_recipients_for_change(reloaded_done, new_rooms, recipients)
    assert needs4 is False
    assert targets4 == []


def test_telegram_html_escaping_link_filtering_and_chunking() -> None:
    room = Room(
        apartment="<script>alert(1)</script>",
        sqm="20 & <b>sqm</b>",
        rent="€ 750 <tag>",
        date_available="1-10-2026",
        restrictions='Students "only"',
    )
    msg_trusted = format_room_update(
        property_name="Test <Residence> & Co",
        property_url="https://demo.securerc.co.uk/onlineleasing/demo/guestlogin.aspx",
        rooms=[room],
        previous_count=0,
    )
    assert "<script>" not in msg_trusted
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in msg_trusted
    assert "Test &lt;Residence&gt; &amp; Co" in msg_trusted
    assert "https://demo.securerc.co.uk/onlineleasing/demo/guestlogin.aspx" in msg_trusted

    # Untrusted link must NOT be embedded in message
    msg_untrusted = format_room_update(
        property_name="Demo",
        property_url="https://phishing.example/login",
        rooms=[room],
        previous_count=0,
    )
    assert "phishing.example" not in msg_untrusted

    # Message chunking stays strictly below 4096 chars
    huge_rooms = [
        Room(apartment=f"#ROOM-{i:04d}", sqm="22 sqm", rent="€ 740,00", date_available="1-10-2026")
        for i in range(120)
    ]
    huge_msg = format_room_update(
        property_name="Big Residence",
        property_url="https://demo.securerc.co.uk/onlineleasing/demo/guestlogin.aspx",
        rooms=huge_rooms,
        previous_count=0,
    )
    chunks = split_html_message(huge_msg)
    assert len(chunks) >= 2
    assert all(len(c) < MAX_MESSAGE_LENGTH for c in chunks)


def test_telegram_honours_429_retry_after(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(TelegramClient, "_sleep", staticmethod(lambda sec, _ev: slept.append(sec)))

    session = _FakeSession(
        [
            _FakeResponse(429, {"ok": False, "parameters": {"retry_after": 7}}),
            _FakeResponse(200, {"ok": True, "result": {"message_id": 1}}),
        ]
    )
    tg = TelegramClient("123456789:FakeTokenValueForUnitTest123456", session=session)
    assert tg.send_message("111", "Hello") is True
    assert slept == [7.0]
    assert len(session.calls) == 2


def test_start_from_unknown_user_only_notifies_admin_and_is_rate_limited() -> None:
    session = _FakeSession(
        [
            # Poll 1: two /start messages from the same unknown user + one known user
            _FakeResponse(
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "message": {
                                "text": "/start",
                                "chat": {"id": 555},
                                "from": {"username": "stranger<1>"},
                            },
                        },
                        {
                            "update_id": 11,
                            "message": {
                                "text": "/start",
                                "chat": {"id": 555},
                                "from": {"username": "stranger<1>"},
                            },
                        },
                        {
                            "update_id": 12,
                            "message": {
                                "text": "/start",
                                "chat": {"id": 200},
                                "from": {"username": "known_user"},
                            },
                        },
                    ],
                },
            ),
            # Only ONE sendMessage to admin should happen (second from 555 rate-limited, 200 known)
            _FakeResponse(200, {"ok": True, "result": {"message_id": 99}}),
        ]
    )
    tg = TelegramClient(
        "123456789:FakeTokenValueForUnitTest123456",
        session=session,
        start_rate_limit_sec=60.0,
    )
    known = {"100", "200"}
    sent = tg.poll_start_commands("100", known, now=1000.0)
    assert sent == 1
    assert "555" not in known  # Never auto-subscribed

    send_call = session.calls[1]
    assert send_call["json"]["chat_id"] == "100"
    assert "stranger&lt;1&gt;" in send_call["json"]["text"]
    assert "555" in send_call["json"]["text"]
