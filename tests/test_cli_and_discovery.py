"""Tests for CLI commands, discovery parsing, and update checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xiorbot import __version__
from xiorbot.cli import main
from xiorbot.discovery import (
    extract_portal_url_from_html,
    filter_countries,
    parse_countries_payload,
)
from xiorbot.updater import check_for_updates, parse_version_tuple


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_cli_add_and_remove_property_and_locations_configured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.json"

    # Reject invalid URL
    rc_bad = main(
        [
            "--config",
            str(cfg),
            "add-property",
            "--name",
            "Bad",
            "--url",
            "https://evilsecurerc.co.uk/onlineleasing/x/guestlogin.aspx",
        ]
    )
    assert rc_bad == 2

    # Add valid URL with tracking params
    rc_add = main(
        [
            "--config",
            str(cfg),
            "add-property",
            "--name",
            "Eindhoven Student",
            "--url",
            "https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/demo/guestlogin.aspx?_yTrackUser=xyz&propleadsource_1=portal",
        ]
    )
    assert rc_add == 0
    capsys.readouterr()

    # locations --configured --json
    rc_loc = main(["--config", str(cfg), "locations", "--configured", "--json"])
    assert rc_loc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["source"] == "configured"
    assert len(out["properties"]) == 1
    assert "_yTrackUser" not in out["properties"][0]["url"]
    assert "propleadsource_1=portal" in out["properties"][0]["url"]

    # Remove property by name
    rc_rem = main(["--config", str(cfg), "remove-property", "--name", "Eindhoven Student"])
    assert rc_rem == 0
    capsys.readouterr()

    rc_loc2 = main(["--config", str(cfg), "locations", "--configured", "--json"])
    assert rc_loc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["properties"] == []


def test_discovery_payload_and_portal_url_extraction() -> None:
    raw = [
        {
            "title": "Netherlands",
            "cities": [
                {
                    "title": "Eindhoven",
                    "properties": [
                        {
                            "title": "Zernikestraat",
                            "url": "https://www.xiorstudenthousing.eu/netherlands/eindhoven/zernikestraat-student-accommodation/",
                        },
                        {
                            "title": "Untrusted",
                            "url": "https://evil.example/residence",
                        },
                    ],
                }
            ],
        },
        {
            "title": "Spain",
            "cities": [
                {
                    "title": "Madrid",
                    "properties": [
                        {
                            "title": "Madrid Residence",
                            "url": "https://www.xiorstudenthousing.eu/spain/madrid/demo/",
                        }
                    ],
                }
            ],
        },
    ]
    countries = parse_countries_payload(raw)
    assert len(countries) == 2
    assert len(countries[0].cities[0].residences) == 1  # untrusted filtered out

    filtered = filter_countries(countries, country_query="spain")
    assert len(filtered) == 1
    assert filtered[0].name == "Spain"

    sample_html = (
        '<a href="https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/'
        'nlezerns-zernikestraat-1-9-eindhoven/oleapplication.aspx?stepname=RentalOptions'
        '&amp;myOlePropertyId=100001&amp;FloorPlanID=1112546&amp;UnitID=432425'
        '&amp;_yTrackUser=abc&amp;propleadsource_100001=portal">Book</a>'
    )
    extracted = extract_portal_url_from_html(sample_html)
    assert extracted == (
        "https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/"
        "nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx?propleadsource_100001=portal"
    )


def test_updater_check_and_url_validation() -> None:
    assert parse_version_tuple("v1.2.0") > parse_version_tuple("1.0.0")

    class _Resp:
        def __init__(self, status: int, data: dict[str, Any]) -> None:
            self.status_code = status
            self._data = data

        def json(self) -> dict[str, Any]:
            return self._data

    class _Session:
        def __init__(self, resp: _Resp) -> None:
            self._resp = resp

        def get(self, _url: str, **_kwargs: Any) -> _Resp:
            return self._resp

    newer = check_for_updates(
        current_version="1.0.0",
        session=_Session(
            _Resp(
                200,
                [{
                    "tag_name": "v1.1.0",
                    "html_url": "https://github.com/koraykarcan/xior-housing-bot/releases/tag/v1.1.0",
                }],
            )
        ),
    )
    assert newer == ("1.1.0", "https://github.com/koraykarcan/xior-housing-bot/releases/tag/v1.1.0")

    # Reject release URL pointing outside the repository
    tampered = check_for_updates(
        current_version="1.0.0",
        session=_Session(
            _Resp(
                200,
                [{
                    "tag_name": "v9.9.9",
                    "html_url": "https://evil.example/malware.exe",
                }],
            )
        ),
    )
    assert tampered is None
