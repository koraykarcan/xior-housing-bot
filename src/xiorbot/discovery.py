"""Live discovery of Xior countries, cities, and residences via Chrome.

Reads the public catalog embedded on https://www.xiorstudenthousing.eu/
(``window.countries``) without shipping any invented or hardcoded residence list.
If live discovery is unavailable, callers fall back cleanly to configured
properties and clear instructions for copying a residence portal URL.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from xiorbot.browser import close_driver, create_driver
from xiorbot.config import (
    is_allowed_portal_host,
    is_plain_web_address,
    validate_and_normalize_portal_url,
)

logger = logging.getLogger("xiorbot.discovery")

XIOR_CATALOG_URL = "https://www.xiorstudenthousing.eu/"
ALLOWED_CATALOG_DOMAIN = "xiorstudenthousing.eu"

_SECURERC_URL_RE = re.compile(
    r"https://[A-Za-z0-9._-]*securerc\.co\.uk/onlineleasing/[A-Za-z0-9._-]+/[^\s\"'<>]*",
    re.IGNORECASE,
)

MANUAL_URL_GUIDE = """How to find your Xior residence portal URL (any country):
  1. Visit https://www.xiorstudenthousing.eu/ and open your city and residence.
  2. Click "Book now", "Apply", or "Login" to open the RentCafe leasing portal
     (an https://*.securerc.co.uk/onlineleasing/... address).
  3. Copy the portal URL from your browser address bar and add it with:
       xiorbot add-property --name "My Residence" --url "https://...securerc.co.uk/onlineleasing/.../guestlogin.aspx"
"""


class DiscoveryError(RuntimeError):
    """Raised when live Xior location discovery fails."""


@dataclass(frozen=True)
class DiscoveredResidence:
    """A residence listed on xiorstudenthousing.eu."""

    country: str
    city: str
    name: str
    page_url: str
    portal_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "country": self.country,
            "city": self.city,
            "name": self.name,
            "page_url": self.page_url,
            "portal_url": self.portal_url,
        }


@dataclass(frozen=True)
class DiscoveredCity:
    """A city listed under a country on xiorstudenthousing.eu."""

    name: str
    residences: list[DiscoveredResidence] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "residences": [r.to_dict() for r in self.residences],
        }


@dataclass(frozen=True)
class DiscoveredCountry:
    """A country listed on xiorstudenthousing.eu."""

    name: str
    cities: list[DiscoveredCity] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "cities": [c.to_dict() for c in self.cities],
        }


def is_allowed_catalog_url(url: str) -> bool:
    """Verify *url* is an https:// URL on xiorstudenthousing.eu (or a subdomain)."""
    if not is_plain_web_address(url.strip()):
        return False
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https" or not parts.hostname:
        return False
    host = parts.hostname.lower().rstrip(".")
    return host == ALLOWED_CATALOG_DOMAIN or host.endswith(f".{ALLOWED_CATALOG_DOMAIN}")


def parse_countries_payload(raw_countries: Any) -> list[DiscoveredCountry]:
    """Parse the ``window.countries`` JSON structure from xiorstudenthousing.eu."""
    if not isinstance(raw_countries, list):
        raise DiscoveryError("Xior catalog did not return a country list.")

    countries: list[DiscoveredCountry] = []
    for raw_country in raw_countries:
        if not isinstance(raw_country, dict):
            continue
        country_name = str(raw_country.get("title") or raw_country.get("name") or "").strip()
        if not country_name:
            continue

        cities: list[DiscoveredCity] = []
        for raw_city in raw_country.get("cities") or []:
            if not isinstance(raw_city, dict):
                continue
            city_name = str(raw_city.get("title") or raw_city.get("name") or "").strip()
            if not city_name:
                continue

            residences: list[DiscoveredResidence] = []
            for raw_prop in raw_city.get("properties") or []:
                if not isinstance(raw_prop, dict):
                    continue
                prop_name = str(raw_prop.get("title") or raw_prop.get("name") or "").strip()
                page_url = str(raw_prop.get("url") or "").strip()
                if not prop_name or not page_url or not is_allowed_catalog_url(page_url):
                    continue
                residences.append(
                    DiscoveredResidence(
                        country=country_name,
                        city=city_name,
                        name=prop_name,
                        page_url=page_url,
                    )
                )

            if residences:
                cities.append(DiscoveredCity(name=city_name, residences=residences))

        if cities:
            countries.append(DiscoveredCountry(name=country_name, cities=cities))

    return countries


def extract_portal_url_from_html(html: str) -> str | None:
    """Extract and normalize a ``securerc.co.uk`` guestlogin portal URL from a residence page."""
    if not html:
        return None
    matches = _SECURERC_URL_RE.findall(html)
    for raw_match in matches:
        unescaped = html_lib.unescape(raw_match)
        if not is_allowed_portal_host(unescaped):
            continue
        parts = urlsplit(unescaped)
        # Convert unit-specific oleapplication.aspx links to the residence's guestlogin.aspx
        path_match = re.match(r"^(/onlineleasing/[^/]+/)", parts.path, re.IGNORECASE)
        if not path_match:
            continue
        base_path = path_match.group(1) + "guestlogin.aspx"
        keep_params = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if k.lower().startswith("propleadsource")
        ]
        candidate = urlunsplit(
            ("https", parts.netloc.lower(), base_path, urlencode(keep_params), "")
        )
        try:
            return validate_and_normalize_portal_url(candidate)
        except Exception:
            continue
    return None


def discover_locations(
    *,
    driver: Any | None = None,
    offscreen: bool = True,
) -> list[DiscoveredCountry]:
    """Fetch the live Xior country/city/residence catalog using Chrome."""
    owns_driver = driver is None
    active_driver = driver or create_driver(offscreen=offscreen)
    try:
        active_driver.get(XIOR_CATALOG_URL)
        time.sleep(3)
        raw_countries = active_driver.execute_script("return window.countries;")
        countries = parse_countries_payload(raw_countries)
        if not countries:
            raise DiscoveryError("No countries were found on xiorstudenthousing.eu.")
        return countries
    except DiscoveryError:
        raise
    except Exception as exc:
        raise DiscoveryError(f"Could not fetch live locations from Xior: {exc}") from exc
    finally:
        if owns_driver:
            close_driver(active_driver)


def resolve_residence_portal_url(
    page_url: str,
    *,
    driver: Any | None = None,
    offscreen: bool = True,
) -> str | None:
    """Load a single xiorstudenthousing.eu residence page and extract its securerc portal URL."""
    if not is_allowed_catalog_url(page_url):
        raise DiscoveryError(f"Residence page must be on {ALLOWED_CATALOG_DOMAIN}: {page_url}")

    owns_driver = driver is None
    active_driver = driver or create_driver(offscreen=offscreen)
    try:
        active_driver.get(page_url)
        time.sleep(3)
        return extract_portal_url_from_html(active_driver.page_source)
    except Exception as exc:
        raise DiscoveryError(f"Could not inspect residence page {page_url}: {exc}") from exc
    finally:
        if owns_driver:
            close_driver(active_driver)


def filter_countries(
    countries: list[DiscoveredCountry],
    *,
    country_query: str | None = None,
    city_query: str | None = None,
) -> list[DiscoveredCountry]:
    """Filter discovered countries/cities by case-insensitive substring match."""
    c_q = (country_query or "").strip().lower()
    city_q = (city_query or "").strip().lower()

    filtered: list[DiscoveredCountry] = []
    for country in countries:
        if c_q and c_q not in country.name.lower():
            continue
        cities = [
            city
            for city in country.cities
            if not city_q or city_q in city.name.lower()
        ]
        if cities:
            filtered.append(DiscoveredCountry(name=country.name, cities=cities))
    return filtered
