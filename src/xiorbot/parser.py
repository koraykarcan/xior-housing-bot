"""HTML parsing and page-state classification for Xior RentCafe portals.

Parses room tables strictly by ``data-label`` / header text (never by cell
position) and classifies every page explicitly so unknown states are never
mistaken for "no rooms".
"""

from __future__ import annotations

import re
from enum import StrEnum

from bs4 import BeautifulSoup, Tag

from xiorbot.state import Room


class PageState(StrEnum):
    """Explicit classification of a RentCafe portal page."""

    ROOMS = "rooms"
    NO_ROOMS = "no_rooms"
    LOGIN = "login"
    START_APPLICATION = "start_application"
    REGISTER_OR_LOGIN = "register_or_login"
    WRONG_PASSWORD = "wrong_password"
    CHALLENGE = "challenge"
    UNKNOWN = "unknown"


# Known explicit "no rooms" phrases seen on Xior / RentCafe portals
_NO_ROOMS_PATTERNS = (
    "sorry, all the rooms of the type you were looking for are rented out",
    "all the rooms of the type you were looking for are rented out",
    "sorry, all the rooms",
    "no availability",
    "no apartments available",
    "no rooms available",
    "currently no rooms",
    "all units are currently rented",
    "rented out",
)

# The portal shows these instead of the rooms when the account already has an application.
_EXISTING_APPLICATION_RE = re.compile(
    r"application has been cancell?ed|already selected an? (?:apartment|unit|room)", re.IGNORECASE
)

# Known explicit authentication-failure indicators
_WRONG_PASSWORD_PATTERNS = (
    "invalid username or password",
    "invalid email or password",
    "incorrect username or password",
    "incorrect password",
    "invalid password",
    "wrong password",
    "login failed",
    "authentication failed",
    "invalid credentials",
    "account is locked",
    "account has been locked",
    "too many failed login attempts",
    "username and password do not match",
    "email and password do not match",
    "password is incorrect",
    "we could not find an account",
)

# Known CAPTCHA / anti-bot challenge indicators
_CHALLENGE_TITLE_PATTERNS = (
    "just a moment",
    "attention required",
    "verify you are human",
    "checking your browser",
    "access denied",
    "bot verification",
    "human verification",
)

_CHALLENGE_TEXT_MARKERS = (
    "verify you are human",
    "checking if the site connection is secure",
    "enable javascript and cookies to continue",
    "please stand by, while we are checking your browser",
)

_BLOCKING_CHALLENGE_SELECTORS = (
    ".cf-turnstile",
    "#cf-challenge-running",
    "#challenge-form",
    "iframe[src*='challenges.cloudflare.com']",
)

_FALLBACK_CAPTCHA_SELECTORS = (
    ".g-recaptcha",
    "iframe[src*='recaptcha']",
    ".h-captcha",
    "iframe[src*='hcaptcha.com']",
)

_ERROR_CONTAINER_SELECTORS = (
    "#NoticePeakErrorDiv",
    ".alert-danger",
    ".alert-error",
    ".validation-summary-errors",
    ".field-validation-error",
    ".error-message",
    "#lblError",
    "#ErrorMessage",
)


def _norm_label(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _map_column_key(raw_label: str) -> str | None:
    """Map a RentCafe ``data-label`` or ``<th>`` header label to a Room field."""
    key = _norm_label(raw_label)
    if not key:
        return None
    if key in ("apartment", "unit", "room", "roomnumber", "apartmentnumber"):
        return "apartment"
    if key in ("sqft", "sqm", "size", "area", "surface", "surfacearea"):
        return "sqm"
    if key in ("rent", "price", "monthlyrent", "rate"):
        return "rent"
    if key in ("dateavailable", "availability", "availabledate", "moveindate"):
        return "date_available"
    if key in ("restrictions", "restriction"):
        return "restrictions"
    if key in ("availablefrom",):
        return "available_from"
    if key in ("availableto",):
        return "available_to"
    return None


def _clean_text(node: Tag) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _format_sqm(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if re.search(r"(sqm|m²|m2|sq\.?\s*ft\.?)", cleaned, re.IGNORECASE):
        return cleaned
    return f"{cleaned} sqm"


def _is_hidden_style(tag: Tag) -> bool:
    if tag.find_parent(["noscript", "template", "script", "style"]) is not None:
        return True
    style = (tag.get("style") or "").replace(" ", "").lower()
    return "display:none" in style or "visibility:hidden" in style


def _find_rooms_table(soup: BeautifulSoup) -> Tag | None:
    """Locate the RentCafe available-rooms table in *soup*, or return None."""
    preferred_selectors = (
        "table.availableUnits",
        "table#tblApartments",
        "table#grdApartments",
        "table.apartment-table",
    )
    for selector in preferred_selectors:
        table = soup.select_one(selector)
        if table is not None:
            return table

    for table in soup.find_all("table"):
        labels = {
            _norm_label(str(el.get("data-label", "")))
            for el in table.find_all(["th", "td"])
            if el.get("data-label")
        }
        if labels & {"apartment", "unit", "room"} and (
            labels & {"rent", "price", "dateavailable", "availability", "sqft", "sqm"}
        ):
            return table

        headers = {_norm_label(_clean_text(th)) for th in table.find_all("th")}
        if headers & {"apartment", "unit", "room"} and (
            headers & {"rent", "price", "dateavailable", "availability", "sqm", "sqft"}
        ):
            return table

    return None


def parse_rooms_table(html: str) -> list[Room] | None:
    """Parse available rooms from portal HTML using ``data-label`` / ``<th>`` mapping.

    Never relies on fixed positional column indices, so hidden columns or
    reordered columns never shift fields.

    Returns:
      - ``list[Room]`` if an available-rooms table is found (may be empty if the
        table header exists with zero data rows).
      - ``None`` if no rooms table exists in *html*.
    """
    if not html:
        return None

    soup = BeautifulSoup(html, "html.parser")
    table = _find_rooms_table(soup)
    if table is None:
        return None

    # Build a fallback header map keyed by header index (using th data-label or text)
    header_fields: list[str | None] = []
    thead = table.find("thead")
    header_row = thead.find("tr") if thead else table.find("tr")
    if header_row is not None:
        ths = header_row.find_all("th")
        for th in ths:
            label = str(th.get("data-label", "") or "") or _clean_text(th)
            header_fields.append(_map_column_key(label))

    tbody = table.find("tbody")
    rows = tbody.find_all("tr") if tbody else table.find_all("tr")

    rooms: list[Room] = []
    for row in rows:
        # Skip header rows
        if row.find_all("th") and not row.find_all("td"):
            continue
        cells = row.find_all("td")
        if not cells:
            continue

        extracted: dict[str, str] = {
            "apartment": "",
            "sqm": "",
            "rent": "",
            "date_available": "",
            "restrictions": "",
            "available_from": "",
            "available_to": "",
        }

        for idx, cell in enumerate(cells):
            raw_label = str(cell.get("data-label", "") or "")
            field_name = _map_column_key(raw_label)
            if field_name is None and idx < len(header_fields):
                field_name = header_fields[idx]
            if field_name is None:
                continue

            value = _clean_text(cell)
            if field_name == "sqm":
                value = _format_sqm(value)
            if value and not extracted[field_name]:
                extracted[field_name] = value

        if extracted["apartment"]:
            rooms.append(
                Room(
                    apartment=extracted["apartment"],
                    sqm=extracted["sqm"],
                    rent=extracted["rent"],
                    date_available=extracted["date_available"],
                    restrictions=extracted["restrictions"],
                    available_from=extracted["available_from"],
                    available_to=extracted["available_to"],
                )
            )

    return rooms


def _has_unparsed_rows(soup: BeautifulSoup) -> bool:
    """True if the rooms table holds data rows although no room could be read from it."""
    table = _find_rooms_table(soup)
    if table is None:
        return False
    return any(
        sum(1 for cell in row.find_all("td") if _clean_text(cell)) >= 2
        for row in table.find_all("tr")
    )


def _detect_blocking_challenge(soup: BeautifulSoup, visible_lower: str) -> str | None:
    title = _clean_text(soup.title).lower() if soup.title else ""
    for pat in _CHALLENGE_TITLE_PATTERNS:
        if pat in title:
            return f"Challenge or anti-bot page detected (title: {title!r})"
    for selector in _BLOCKING_CHALLENGE_SELECTORS:
        el = soup.select_one(selector)
        if el is not None and not _is_hidden_style(el):
            return f"CAPTCHA / anti-bot widget detected ({selector})"
    for marker in _CHALLENGE_TEXT_MARKERS:
        if marker in visible_lower:
            return f"CAPTCHA / anti-bot challenge detected ({marker})"
    return None


def _detect_fallback_captcha(soup: BeautifulSoup) -> str | None:
    for selector in _FALLBACK_CAPTCHA_SELECTORS:
        el = soup.select_one(selector)
        if el is not None and not _is_hidden_style(el):
            return f"CAPTCHA challenge detected ({selector})"
    return None


def _extract_error_messages(soup: BeautifulSoup) -> list[str]:
    messages: list[str] = []
    for selector in _ERROR_CONTAINER_SELECTORS:
        for el in soup.select(selector):
            if _is_hidden_style(el):
                continue
            text = _clean_text(el).replace("×", "").strip()
            if text and text not in messages:
                messages.append(text)
    return messages


def _has_existing_application(soup: BeautifulSoup) -> bool:
    for node in soup.find_all(string=_EXISTING_APPLICATION_RE):
        ancestors = [tag for tag in node.parents if tag.name != "[document]"]
        if any(tag.name in ("script", "style", "noscript") for tag in ancestors):
            continue
        if not any(_is_hidden_style(tag) for tag in ancestors):
            return True
    return False


def _has_no_rooms_text(visible_text_lower: str) -> bool:
    return any(pat in visible_text_lower for pat in _NO_ROOMS_PATTERNS)


def _has_login_form(soup: BeautifulSoup, url_lower: str) -> bool:
    for sel in ("input#Username", "input[name='Username']", "input#Password", "input[type='password']"):
        el = soup.select_one(sel)
        if el is not None and not _is_hidden_style(el):
            return True
    if "guestlogin" in url_lower or "login.aspx" in url_lower:
        if soup.find("form") is not None:
            return True
    return False


def _has_start_application(soup: BeautifulSoup) -> bool:
    if soup.select_one("button#btnStart, input#btnStart, a#btnStart"):
        return True
    for btn in soup.find_all(["button", "a"]):
        text = _clean_text(btn).lower()
        if "start application" in text or "continue application" in text:
            return True
    return False


def _has_register_login_link(soup: BeautifulSoup) -> bool:
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href", "")).lower()
        text = _clean_text(anchor).lower()
        if ("log in" in text or "login" in text) and ("guestlogin" in href or "login" in href):
            return True
    return False


def classify_page(html: str, url: str = "") -> tuple[PageState, list[Room], str]:
    """Classify a portal HTML document into an explicit ``PageState``.

    Returns ``(state, rooms, detail)``. Unknown pages ALWAYS return
    ``PageState.UNKNOWN`` with a diagnostic detail message — never ``NO_ROOMS``.
    """
    if not html or not html.strip():
        return PageState.UNKNOWN, [], "Empty page response"

    url_lower = (url or "").lower()
    soup = BeautifulSoup(html, "html.parser")

    # Visible body text (without script/style)
    body_clone = BeautifulSoup(html, "html.parser")
    for tag in body_clone(["script", "style", "noscript"]):
        tag.decompose()
    visible_text = " ".join(body_clone.get_text(" ", strip=True).split())
    visible_lower = visible_text.lower()

    # 1. Blocking challenge / Cloudflare interstitial check first (must never attempt to solve)
    challenge_detail = _detect_blocking_challenge(soup, visible_lower)
    if challenge_detail:
        return PageState.CHALLENGE, [], challenge_detail

    # 2. Rooms table
    parsed_rooms = parse_rooms_table(html)
    if parsed_rooms:
        return PageState.ROOMS, parsed_rooms, ""

    if _has_unparsed_rows(soup):
        return (
            PageState.UNKNOWN,
            [],
            "Rooms table has rows that could not be read (the portal layout may have changed)",
        )

    if _has_existing_application(soup):
        return (
            PageState.UNKNOWN,
            [],
            "This Xior account is tied to an existing or cancelled application, so the portal "
            "does not show the room list. Finish or clear that application with Xior, or use "
            "another account of yours.",
        )

    # 3. Explicit "no rooms" confirmation
    if _has_no_rooms_text(visible_lower):
        return PageState.NO_ROOMS, [], ""

    # 4. Error banners: distinguish CAPTCHA failures from wrong password
    error_messages = _extract_error_messages(soup)
    combined_errors = " | ".join(error_messages)
    combined_errors_lower = combined_errors.lower()
    if any(w in combined_errors_lower for w in ("captcha", "verify you are human", "robot")):
        return PageState.CHALLENGE, [], combined_errors

    for pat in _WRONG_PASSWORD_PATTERNS:
        if pat in combined_errors_lower or pat in visible_lower:
            detail = combined_errors or f"Authentication error detected ({pat})"
            return PageState.WRONG_PASSWORD, [], detail

    # If we are on a login page and there is a visible non-empty error banner, treat as auth error
    on_login = _has_login_form(soup, url_lower)
    if on_login and combined_errors:
        return PageState.WRONG_PASSWORD, [], combined_errors

    # 5. Login form
    if on_login:
        return PageState.LOGIN, [], ""

    # 6. Start Application landing step
    if _has_start_application(soup):
        return PageState.START_APPLICATION, [], ""

    # 7. Registration page with Log in link
    if _has_register_login_link(soup):
        return PageState.REGISTER_OR_LOGIN, [], ""

    # 8. Standalone CAPTCHA gate (e.g. reCAPTCHA / hCaptcha page without portal content)
    fallback_captcha = _detect_fallback_captcha(soup)
    if fallback_captcha:
        return PageState.CHALLENGE, [], fallback_captcha

    # 8. Empty rooms table ONLY if the page actually had the availableUnits table with 0 rows
    if parsed_rooms is not None and len(parsed_rooms) == 0:
        return PageState.NO_ROOMS, [], "Rooms table present with 0 available rows"

    # 9. Anything else is explicitly UNKNOWN (never "no rooms")
    title = _clean_text(soup.title) if soup.title else "(no title)"
    return (
        PageState.UNKNOWN,
        [],
        f"Unrecognized portal page (title={title!r})",
    )


def strip_input_values(html: str) -> str:
    """Strip form input values and textarea contents from HTML before saving debug snapshots.

    Prevents personal data (emails, passwords, names, hidden tokens/viewstates)
    from being written to disk.
    """
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for inp in soup.find_all("input"):
        if inp.has_attr("value"):
            inp["value"] = ""
    # Inline scripts of logged-in pages can hold the applicant's name, phone number and IDs
    for tag in soup.find_all(["textarea", "script"]):
        tag.clear()
    return str(soup)
