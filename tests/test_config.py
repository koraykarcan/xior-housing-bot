"""Tests for configuration loading, URL validation/normalization, env overrides, and permissions."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from xiorbot.config import (
    ENV_ADMIN_CHAT_ID,
    ENV_EMAIL,
    ENV_PASSWORD,
    ENV_TELEGRAM_TOKEN,
    MIN_CHECK_INTERVAL,
    AppConfig,
    ConfigError,
    PropertyConfig,
    is_allowed_portal_host,
    load_config,
    property_key,
    save_config,
    validate_and_normalize_portal_url,
    validate_interval,
)


def test_valid_securerc_urls_and_tracking_stripping() -> None:
    raw = (
        "HTTPS://Zernikestraat-XiorStudentHousing.SecureRC.co.uk/onlineleasing/"
        "nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx"
        "?propleadsource_100001=portal&_yTrackUser=abc123&_yTrackVisit=def456"
        "&_yTrackReqDT=999&utm_source=web#section"
    )
    norm = validate_and_normalize_portal_url(raw)
    assert norm == (
        "https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/"
        "nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx?propleadsource_100001=portal"
    )

    apex = validate_and_normalize_portal_url("https://securerc.co.uk/onlineleasing/test/guestlogin.aspx")
    assert apex == "https://securerc.co.uk/onlineleasing/test/guestlogin.aspx"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/x/guestlogin.aspx",
        "https://evilsecurerc.co.uk/onlineleasing/x/guestlogin.aspx",
        "https://securerc.co.uk.attacker.example/onlineleasing/x/guestlogin.aspx",
        "https://user:pass@zernikestraat-xiorstudenthousing.securerc.co.uk/guestlogin.aspx",
        "javascript:alert(1)",
        "https://example.com/login",
    ],
)
def test_rejects_invalid_or_untrusted_urls(bad_url: str) -> None:
    assert not is_allowed_portal_host(bad_url)
    with pytest.raises(ConfigError):
        validate_and_normalize_portal_url(bad_url)


def test_interval_enforces_minimum() -> None:
    assert validate_interval(MIN_CHECK_INTERVAL) == MIN_CHECK_INTERVAL
    assert validate_interval("300") == 300
    with pytest.raises(ConfigError):
        validate_interval(MIN_CHECK_INTERVAL - 1)
    with pytest.raises(ConfigError):
        validate_interval("not-a-number")


def test_env_overrides_are_never_written_to_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "config.json"
    initial = AppConfig(
        telegram_token="111111111:file-placeholder-token-1234567890",
        admin_chat_id="11111",
        email="file@example.com",
        password="file-password",
        properties=[
            PropertyConfig(
                name="Sample",
                url="https://demo-xiorstudenthousing.securerc.co.uk/onlineleasing/demo/guestlogin.aspx",
            )
        ],
        check_interval=300,
    )
    save_config(initial, cfg_path)

    if os.name == "posix":
        mode = stat.S_IMODE(cfg_path.stat().st_mode)
        assert mode == 0o600

    monkeypatch.setenv(ENV_TELEGRAM_TOKEN, "222222222:env-override-token-1234567890")
    monkeypatch.setenv(ENV_ADMIN_CHAT_ID, "99999")
    monkeypatch.setenv(ENV_EMAIL, "env@example.com")
    monkeypatch.setenv(ENV_PASSWORD, "env-secret-password")

    loaded = load_config(cfg_path)
    assert loaded.telegram_token == "222222222:env-override-token-1234567890"
    assert loaded.admin_chat_id == "99999"
    assert loaded.email == "env@example.com"
    assert loaded.password == "env-secret-password"

    # Modify a non-secret field and save back: env values must NOT be persisted
    loaded.check_interval = 420
    save_config(loaded, cfg_path)

    disk_data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert disk_data["check_interval"] == 420
    assert disk_data["telegram_token"] == "111111111:file-placeholder-token-1234567890"
    assert disk_data["admin_chat_id"] == "11111"
    assert disk_data["email"] == "file@example.com"
    assert disk_data["password"] == "file-password"


def test_property_key_is_stable_and_url_specific() -> None:
    u1 = "https://a.securerc.co.uk/onlineleasing/one/guestlogin.aspx"
    u2 = "https://a.securerc.co.uk/onlineleasing/two/guestlogin.aspx"
    assert property_key(u1) == property_key(u1)
    assert property_key(u1) != property_key(u2)
    assert len(property_key(u1)) == 24
