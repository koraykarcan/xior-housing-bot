"""Live network tests against Xior websites (skipped by default; run with `pytest -m live`)."""

from __future__ import annotations

import pytest

from xiorbot.browser import close_driver, create_driver
from xiorbot.config import PropertyConfig
from xiorbot.discovery import discover_locations
from xiorbot.source import CheckStatus, XiorPortalClient


@pytest.mark.live
def test_live_location_discovery() -> None:
    countries = discover_locations(offscreen=True)
    assert len(countries) >= 1
    assert any(len(c.cities) >= 1 for c in countries)


@pytest.mark.live
def test_live_portal_reaches_login_without_account() -> None:
    prop = PropertyConfig(
        name="Live Login Smoke",
        url="https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx",
    )
    driver = create_driver(offscreen=True)
    try:
        result = XiorPortalClient().check_property(driver, prop, allow_login=False)
        assert result.status == CheckStatus.AUTH_REQUIRED
    finally:
        close_driver(driver)
