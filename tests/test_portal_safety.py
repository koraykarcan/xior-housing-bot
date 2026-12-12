"""Pages that must never be reported as rooms, or as "no rooms", of the configured residence."""

from __future__ import annotations

from unittest import mock

import pytest

from xiorbot.config import PropertyConfig
from xiorbot.parser import PageState, classify_page
from xiorbot.source import CheckResult, CheckStatus, XiorPortalClient, _dismiss_alerts
from xiorbot.state import Room

BASE = "https://xior.securerc.co.uk/onlineleasing"


@pytest.mark.parametrize(
    "text",
    [
        "Our records indicate that your application has been canceled.",
        "You have already selected an apartment.",
    ],
)
def test_existing_application_is_explained(text: str) -> None:
    state, rooms, detail = classify_page(f"<body><h3>{text}</h3><p>No availability</p></body>")
    assert state == PageState.UNKNOWN
    assert rooms == []
    assert "application" in detail


def test_hidden_application_text_is_ignored() -> None:
    html = (
        "<body><div style='display: none'><p>You have already selected an apartment</p></div>"
        "<p>No apartments available</p></body>"
    )
    assert classify_page(html)[0] == PageState.NO_ROOMS


@pytest.mark.parametrize(
    ("final_url", "expected"),
    [
        (f"{BASE}/city-a/oleapplication.aspx", CheckStatus.ROOMS),
        (f"{BASE}/city-b/oleapplication.aspx", CheckStatus.ERROR),
        ("https://other.example/onlineleasing/city-a/oleapplication.aspx", CheckStatus.ERROR),
    ],
)
def test_rooms_must_come_from_the_configured_residence(
    final_url: str, expected: CheckStatus
) -> None:
    prop = PropertyConfig(name="A", url=f"{BASE}/city-a/guestlogin.aspx")
    client = XiorPortalClient()
    found = CheckResult("A", prop.url, CheckStatus.ROOMS, rooms=[Room("1")], final_url=final_url)
    with mock.patch.object(client, "_check_property", return_value=found):
        result = client.check_property(mock.Mock(), prop)
    assert result.status == expected
    assert bool(result.rooms) == (expected == CheckStatus.ROOMS)


def test_portal_dialogs_are_never_confirmed() -> None:
    driver = mock.Mock()
    _dismiss_alerts(driver)
    assert driver.switch_to.alert.dismiss.called
    assert not driver.switch_to.alert.accept.called
