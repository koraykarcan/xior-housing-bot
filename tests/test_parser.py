"""Tests for RentCafe HTML room-table parsing and page-state classification."""

from __future__ import annotations

from pathlib import Path

from xiorbot.parser import (
    PageState,
    classify_page,
    parse_rooms_table,
    strip_input_values,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "xior_rooms_table.html"


def test_parse_real_xior_rooms_table_fixture() -> None:
    html = FIXTURE_PATH.read_text(encoding="utf-8")
    rooms = parse_rooms_table(html)
    assert rooms is not None
    assert len(rooms) == 1
    room = rooms[0]
    assert room.apartment == "#12.A.034"
    assert room.sqm == "22 sqm"
    assert room.rent == "€ 740,00"
    assert room.date_available == "1-10-2026"
    assert room.available_from == "1-10-2026"
    assert room.available_to == "1-2-2027"
    assert room.restrictions == ""

    state, classified_rooms, _ = classify_page(html, "https://x.securerc.co.uk/oleapplication.aspx")
    assert state == PageState.ROOMS
    assert classified_rooms == rooms


def test_parse_table_by_data_label_independent_of_column_order() -> None:
    reordered_html = """
    <html><body>
      <table class="availableUnits">
        <thead>
          <tr>
            <th data-label="Rent">Rent</th>
            <th data-label="Restrictions">Restrictions</th>
            <th data-label="Date Available">Date Available</th>
            <th data-label="Sq. Ft.">Sq.M.</th>
            <th data-label="Apartment">Apartment</th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td data-label="Rent">€ 810,50</td>
            <td data-label="Restrictions">Students only</td>
            <td data-label="Date Available">15-09-2026</td>
            <td data-label="Sq. Ft.">26</td>
            <td data-label="Apartment"><a href="#">#04.A.202</a></td>
          </tr>
        </tbody>
      </table>
    </body></html>
    """
    rooms = parse_rooms_table(reordered_html)
    assert rooms is not None and len(rooms) == 1
    r = rooms[0]
    assert r.apartment == "#04.A.202"
    assert r.rent == "€ 810,50"
    assert r.sqm == "26 sqm"
    assert r.date_available == "15-09-2026"
    assert r.restrictions == "Students only"


def test_classify_real_no_rooms_message() -> None:
    html = """
    <html><head><title>Apartments</title></head><body>
      <div class="alert alert-info">
        Sorry, all the rooms of the type you were looking for are rented out.
      </div>
    </body></html>
    """
    state, rooms, _ = classify_page(html, "https://x.securerc.co.uk/oleapplication.aspx")
    assert state == PageState.NO_ROOMS
    assert rooms == []


def test_classify_unknown_page_is_never_no_rooms() -> None:
    html = """
    <html><head><title>Portal Maintenance</title></head><body>
      <h1>We are upgrading our leasing system.</h1>
      <p>Please check back later.</p>
    </body></html>
    """
    state, rooms, detail = classify_page(html, "https://x.securerc.co.uk/maintenance.aspx")
    assert state == PageState.UNKNOWN
    assert rooms == []
    assert "Portal Maintenance" in detail


def test_classify_wrong_password() -> None:
    html = """
    <html><head><title>Login</title></head><body>
      <div id="NoticePeakErrorDiv" class="alert alert-danger">
        Invalid username or password. Please try again.
      </div>
      <form><input id="Username" type="text" /><input id="Password" type="password" /></form>
    </body></html>
    """
    state, rooms, detail = classify_page(html, "https://x.securerc.co.uk/guestlogin.aspx")
    assert state == PageState.WRONG_PASSWORD
    assert rooms == []
    assert "Invalid username or password" in detail


def test_classify_challenge_page() -> None:
    html = """
    <html><head><title>Just a moment...</title></head><body>
      <div class="cf-turnstile" data-sitekey="abc"></div>
      <p>Verify you are human</p>
    </body></html>
    """
    state, rooms, detail = classify_page(html, "https://x.securerc.co.uk/guestlogin.aspx")
    assert state == PageState.CHALLENGE
    assert rooms == []
    assert detail


def test_passive_cloudflare_jsd_and_recaptcha_badge_on_login_page_is_not_challenge() -> None:
    html = """
    <html><head><title>Login to Residence</title></head><body>
      <noscript><div class="alert alert-danger">Warning! Enable JavaScript in your web browser.</div></noscript>
      <form><input id="Username" type="text" /></form>
      <iframe src="https://www.google.com/recaptcha/api2/anchor?size=invisible"></iframe>
      <script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>
    </body></html>
    """
    state, rooms, _ = classify_page(html, "https://x.securerc.co.uk/guestlogin.aspx")
    assert state == PageState.LOGIN
    assert rooms == []

    # Standalone reCAPTCHA gate without login/rooms content IS detected as CHALLENGE
    gate_html = """
    <html><head><title>Security Check</title></head><body>
      <div class="g-recaptcha" data-sitekey="xyz"></div>
    </body></html>
    """
    gate_state, _, _ = classify_page(gate_html, "https://x.securerc.co.uk/check")
    assert gate_state == PageState.CHALLENGE


def test_classify_start_application_and_login_and_register() -> None:
    start_html = '<html><body><button id="btnStart">Start Application</button></body></html>'
    assert classify_page(start_html)[0] == PageState.START_APPLICATION

    reg_html = '<html><body><a href="/onlineleasing/demo/guestlogin.aspx">Log in</a></body></html>'
    assert classify_page(reg_html)[0] == PageState.REGISTER_OR_LOGIN

    login_html = '<html><body><form><input id="Username" type="text" /></form></body></html>'
    assert classify_page(login_html)[0] == PageState.LOGIN


def test_strip_input_values_removes_personal_data() -> None:
    html = (
        '<form>'
        '<input id="Username" name="Username" value="alice@example.com" />'
        '<input id="Password" type="password" value="super-secret-pw" />'
        '<input type="hidden" name="__VIEWSTATE" value="sensitive-token" />'
        '<textarea name="notes">My IBAN and address</textarea>'
        '</form>'
    )
    cleaned = strip_input_values(html)
    assert "alice@example.com" not in cleaned
    assert "super-secret-pw" not in cleaned
    assert "sensitive-token" not in cleaned
    assert "My IBAN and address" not in cleaned
