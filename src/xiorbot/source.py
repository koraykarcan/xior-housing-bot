"""Xior RentCafe portal client: navigation, host-verified login, and room extraction."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

from selenium.common.exceptions import (
    NoAlertPresentException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    UnexpectedAlertPresentException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from xiorbot.config import PropertyConfig, is_allowed_portal_host
from xiorbot.parser import PageState, classify_page
from xiorbot.redaction import redact_text
from xiorbot.state import Room

logger = logging.getLogger("xiorbot.source")

ELEMENT_WAIT_TIMEOUT = 20  # the live portal can need over 10 s to show the password field
POST_LOGIN_WAIT_TIMEOUT = 15
PAGE_LOAD_TIMEOUT = 25


# Absolute addresses that the element's form or button would submit to
_FORM_TARGETS_JS = """
const el = arguments[0], form = el.form || el.closest('form');
return [form && form.getAttribute('action'), el.getAttribute('formaction')]
  .filter(Boolean).map(target => new URL(target, document.baseURI).href);
"""


class CheckStatus(StrEnum):
    """Outcome of a single property check."""

    ROOMS = "rooms"
    NO_ROOMS = "no_rooms"
    AUTH_REQUIRED = "auth_required"
    WRONG_PASSWORD = "wrong_password"
    CHALLENGE = "challenge"
    ERROR = "error"


@dataclass
class CheckResult:
    """Structured result of checking one Xior property."""

    property_name: str
    url: str
    status: CheckStatus
    rooms: list[Room] = field(default_factory=list)
    message: str = ""
    page_html: str = ""
    final_url: str = ""
    # True when the password was submitted and the login page came back without an explanation
    login_unconfirmed: bool = False


def _sleep(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep up to *seconds*; return True if interrupted by *stop_event*."""
    if stop_event is not None:
        return stop_event.wait(timeout=seconds)
    time.sleep(seconds)
    return False


def _dismiss_alerts(driver: Any) -> None:
    """Answer "Cancel" to every dialog: confirming one could change a real application."""
    for _ in range(3):
        try:
            alert = driver.switch_to.alert
            alert.dismiss()
        except (NoAlertPresentException, WebDriverException):
            return
        except Exception:
            return


def _wait_for_page_load(driver: Any, timeout: float = 10.0) -> None:
    try:
        WebDriverWait(driver, timeout).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
    except Exception:
        pass


def _dismiss_cookie_consent(driver: Any) -> None:
    selectors = (
        (By.ID, "onetrust-accept-btn-handler"),
        (By.XPATH, "//button[contains(., 'Accept All Cookies')]"),
        (By.XPATH, "//button[contains(., 'Accept All')]"),
    )
    for by, sel in selectors:
        try:
            for btn in driver.find_elements(by, sel):
                if btn.is_displayed():
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(0.25)
                    return
        except Exception:
            continue


def _find_visible(
    driver: Any,
    selectors: list[tuple[str, str]],
    *,
    timeout: float = ELEMENT_WAIT_TIMEOUT,
    stop_event: threading.Event | None = None,
) -> Any | None:
    deadline = time.monotonic() + timeout
    while True:
        if stop_event and stop_event.is_set():
            return None
        _dismiss_alerts(driver)
        for by, sel in selectors:
            try:
                for el in driver.find_elements(by, sel):
                    if el.is_displayed() and el.is_enabled():
                        return el
            except (NoSuchElementException, StaleElementReferenceException, WebDriverException):
                continue
        if time.monotonic() >= deadline:
            return None
        if _sleep(0.25, stop_event):
            return None


def _safe_click(driver: Any, element: Any) -> None:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
    except Exception:
        pass
    try:
        element.click()
    except Exception:
        driver.execute_script("arguments[0].click();", element)


def _current_page_snapshot(driver: Any) -> tuple[str, str]:
    try:
        url = str(driver.current_url or "")
    except Exception:
        url = ""
    try:
        html = str(driver.page_source or "")
    except Exception:
        html = ""
    return url, html


def _residence_slug(url: str) -> str:
    """Return the residence part of ``/onlineleasing/<residence>/...``, or an empty string."""
    match = re.search(r"/onlineleasing/([^/]+)/", urlparse(url).path, re.IGNORECASE)
    return match.group(1).lower() if match else ""


class XiorPortalClient:
    """Checks Xior RentCafe portals using a Chrome WebDriver instance.

    ``_allowed_hosts`` is strictly for test injection against a local fake
    portal server; production config and CLI never pass it.
    """

    def __init__(
        self,
        *,
        _allowed_hosts: tuple[str, ...] | None = None,
        post_login_timeout: float = POST_LOGIN_WAIT_TIMEOUT,
        element_timeout: float = ELEMENT_WAIT_TIMEOUT,
    ) -> None:
        self._allowed_hosts = _allowed_hosts
        self._post_login_timeout = post_login_timeout
        self._element_timeout = element_timeout

    def _verify_host(self, url: str) -> bool:
        return is_allowed_portal_host(url, _allowed_hosts=self._allowed_hosts)

    def check_property(self, driver: Any, prop: PropertyConfig, **options: Any) -> CheckResult:
        """Check *prop* and make sure the rooms that were read really belong to it.

        The portal can send an account to another residence, for example the one it already
        applied to. Reporting those rooms under the wrong name would be worse than an error.
        """
        result = self._check_property(driver, prop, **options)
        if result.status not in (CheckStatus.ROOMS, CheckStatus.NO_ROOMS):
            return result

        wanted, shown = _residence_slug(prop.url), _residence_slug(result.final_url)
        problem = ""
        if not self._verify_host(result.final_url):
            problem = "The portal redirected to a host that is not allowed."
        elif wanted and shown and wanted != shown:
            problem = (
                f"The portal opened another residence ({shown}) instead of {wanted}. Your Xior "
                "account may be tied to an application for that residence."
            )
        if problem:
            result.status = CheckStatus.ERROR
            result.rooms = []
            result.message = problem
        return result

    def _check_property(
        self,
        driver: Any,
        prop: PropertyConfig,
        *,
        email: str = "",
        password: str = "",
        allow_login: bool = True,
        isolate_cookies: bool = True,
        stop_event: threading.Event | None = None,
    ) -> CheckResult:
        """Navigate to *prop.url*, authenticate if needed, and parse available rooms.

        Every unknown page state returns ``CheckStatus.ERROR`` (never ``NO_ROOMS``).
        Credentials are typed ONLY when ``driver.current_url`` passes host
        verification AFTER redirects.
        """
        if not self._verify_host(prop.url):
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.ERROR,
                message=f"Target URL host is not allowed: {prop.url}",
            )

        if isolate_cookies:
            try:
                driver.delete_all_cookies()
            except Exception:
                pass

        try:
            driver.get(prop.url)
        except UnexpectedAlertPresentException:
            _dismiss_alerts(driver)
            driver.get(prop.url)
        except (TimeoutException, WebDriverException) as exc:
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.ERROR,
                message=redact_text(f"Browser navigation failed: {exc.__class__.__name__}"),
            )

        _dismiss_alerts(driver)
        _wait_for_page_load(driver, timeout=min(self._element_timeout, 10.0))
        _dismiss_cookie_consent(driver)

        login_attempts = 0
        max_steps = 6

        for _ in range(max_steps):
            if stop_event and stop_event.is_set():
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ERROR,
                    message="Check cancelled.",
                )

            _dismiss_alerts(driver)
            _dismiss_cookie_consent(driver)
            curr_url, html = _current_page_snapshot(driver)
            page_state, rooms, detail = classify_page(html, curr_url)

            # Before the first attempt a banner such as "your session expired" cannot be about
            # our password, so it must not stop the monitor.
            if page_state == PageState.WRONG_PASSWORD and login_attempts == 0:
                page_state = PageState.LOGIN

            if page_state == PageState.CHALLENGE:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.CHALLENGE,
                    message=detail or "CAPTCHA or anti-bot challenge detected.",
                    page_html=html,
                    final_url=curr_url,
                )

            if page_state == PageState.ROOMS:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ROOMS,
                    rooms=rooms,
                    page_html=html,
                    final_url=curr_url,
                )

            if page_state == PageState.NO_ROOMS:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.NO_ROOMS,
                    rooms=[],
                    message=detail,
                    page_html=html,
                    final_url=curr_url,
                )

            if page_state == PageState.WRONG_PASSWORD:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.WRONG_PASSWORD,
                    message=redact_text(detail or "Invalid email or password."),
                    page_html=html,
                    final_url=curr_url,
                )

            if page_state == PageState.START_APPLICATION:
                btn = _find_visible(
                    driver,
                    [
                        (By.ID, "btnStart"),
                        (By.CSS_SELECTOR, "button#btnStart, input#btnStart, a#btnStart"),
                        (By.XPATH, "//button[contains(., 'Start Application')]"),
                        (By.XPATH, "//a[contains(., 'Start Application')]"),
                        (By.XPATH, "//button[contains(., 'Continue Application')]"),
                    ],
                    timeout=min(self._element_timeout, 5.0),
                    stop_event=stop_event,
                )
                if btn is None:
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.ERROR,
                        message="Start Application button disappeared before click.",
                        page_html=html,
                        final_url=curr_url,
                    )
                logger.info("[%s] Clicking Start Application...", prop.name)
                _safe_click(driver, btn)
                _wait_for_page_load(driver, timeout=min(self._element_timeout, 10.0))
                _sleep(0.4, stop_event)
                continue

            if page_state == PageState.REGISTER_OR_LOGIN:
                link = _find_visible(
                    driver,
                    [
                        (By.ID, "lnkLogin"),
                        (By.ID, "btnLogin"),
                        (By.XPATH, "//a[contains(., 'Log in') or contains(., 'Login')]"),
                        (By.XPATH, "//a[contains(@href, 'guestlogin')]"),
                    ],
                    timeout=min(self._element_timeout, 5.0),
                    stop_event=stop_event,
                )
                if link is None:
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.ERROR,
                        message="Login link was not clickable on registration page.",
                        page_html=html,
                        final_url=curr_url,
                    )
                logger.info("[%s] Clicking Login link...", prop.name)
                _safe_click(driver, link)
                _wait_for_page_load(driver, timeout=min(self._element_timeout, 10.0))
                _sleep(0.4, stop_event)
                continue

            if page_state == PageState.LOGIN:
                if not allow_login or not email or not password:
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.AUTH_REQUIRED,
                        message="Stopped at login page (no Xior account credentials provided).",
                        page_html=html,
                        final_url=curr_url,
                    )

                if login_attempts >= 1:
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.ERROR,
                        message="Returned to login page after authentication attempt.",
                        login_unconfirmed=True,
                        page_html=html,
                        final_url=curr_url,
                    )

                login_attempts += 1
                auth_result = self._perform_login(
                    driver,
                    prop=prop,
                    email=email,
                    password=password,
                    stop_event=stop_event,
                )
                if auth_result is not None:
                    return auth_result
                # Wait for post-login results page to settle
                settled = self._wait_for_post_login_state(
                    driver, prop=prop, stop_event=stop_event
                )
                if settled is not None:
                    return settled
                continue

            # Explicit PageState.UNKNOWN — never treat as "no rooms"
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.ERROR,
                message=detail or "Unrecognized page state.",
                page_html=html,
                final_url=curr_url,
            )

        curr_url, html = _current_page_snapshot(driver)
        return CheckResult(
            property_name=prop.name,
            url=prop.url,
            status=CheckStatus.ERROR,
            message="Exceeded navigation step limit without reaching rooms or availability page.",
            page_html=html,
            final_url=curr_url,
        )

    def _refuse_unsafe_form(
        self, driver: Any, prop: PropertyConfig, element: Any
    ) -> CheckResult | None:
        """Return an error unless both the page and the form around *element* are on Xior's portal.

        Called right before every keystroke or submit, because a page can redirect at any time
        and a form on a trusted page can still post to another address.
        """
        curr_url, html = _current_page_snapshot(driver)
        problem = ""
        if not self._verify_host(curr_url):
            problem = f"Refusing to enter credentials: current host is not allowed ({curr_url})."
        else:
            try:
                targets = driver.execute_script(_FORM_TARGETS_JS, element)
            except WebDriverException:
                problem = "Refusing to enter credentials: the login form could not be inspected."
                targets = []
            for target in targets if isinstance(targets, list) else []:
                if target.lower().startswith("javascript:"):
                    continue
                if not self._verify_host(target):
                    problem = "Refusing to enter credentials: the login form posts to another site."
        if not problem:
            return None
        return CheckResult(
            property_name=prop.name,
            url=prop.url,
            status=CheckStatus.ERROR,
            message=problem,
            page_html=html,
            final_url=curr_url,
        )

    def _perform_login(
        self,
        driver: Any,
        *,
        prop: PropertyConfig,
        email: str,
        password: str,
        stop_event: threading.Event | None,
    ) -> CheckResult | None:
        """Execute two-step or single-step RentCafe login with strict host verification.

        Returns a ``CheckResult`` immediately on error/wrong-password/challenge,
        or ``None`` when credentials were submitted and caller should inspect the
        resulting page.
        """
        curr_url, html = _current_page_snapshot(driver)
        if not self._verify_host(curr_url):
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.ERROR,
                message=(
                    f"Refusing to enter credentials: current host is not allowed ({curr_url})."
                ),
                page_html=html,
                final_url=curr_url,
            )

        email_inp = _find_visible(
            driver,
            [
                (By.ID, "Username"),
                (By.NAME, "Username"),
                (By.CSS_SELECTOR, "input[type='email']"),
            ],
            timeout=self._element_timeout,
            stop_event=stop_event,
        )
        if email_inp is None:
            curr_url, html = _current_page_snapshot(driver)
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.ERROR,
                message="Email input field not found on login page.",
                page_html=html,
                final_url=curr_url,
            )

        refused = self._refuse_unsafe_form(driver, prop, email_inp)
        if refused is not None:
            return refused
        logger.info("[%s] Entering Xior account email...", prop.name)
        email_inp.clear()
        email_inp.send_keys(email)

        # Check if password input is already visible on the same screen (single-step form)
        pw_inp = _find_visible(
            driver,
            [
                (By.ID, "Password"),
                (By.NAME, "Password"),
                (By.CSS_SELECTOR, "input[type='password']"),
            ],
            timeout=0.5,
            stop_event=stop_event,
        )

        if pw_inp is None:
            cont_btn = _find_visible(
                driver,
                [
                    (By.ID, "SubmitLogin"),
                    (By.XPATH, "//button[contains(., 'Continue') or contains(., 'Next')]"),
                    (By.CSS_SELECTOR, "button[type='submit'], input[type='submit']"),
                ],
                timeout=min(self._element_timeout, 5.0),
                stop_event=stop_event,
            )
            refused = self._refuse_unsafe_form(driver, prop, cont_btn or email_inp)
            if refused is not None:
                return refused
            if cont_btn is not None:
                _safe_click(driver, cont_btn)
            else:
                email_inp.submit()

            _wait_for_page_load(driver, timeout=min(self._element_timeout, 10.0))

            # Wait for either password field, wrong-email error, or challenge
            deadline = time.monotonic() + self._element_timeout
            while time.monotonic() < deadline:
                if stop_event and stop_event.is_set():
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.ERROR,
                        message="Check cancelled.",
                    )
                curr_url, html = _current_page_snapshot(driver)
                st, _, detail = classify_page(html, curr_url)
                if st == PageState.CHALLENGE:
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.CHALLENGE,
                        message=detail,
                        page_html=html,
                        final_url=curr_url,
                    )
                if st == PageState.WRONG_PASSWORD:
                    return CheckResult(
                        property_name=prop.name,
                        url=prop.url,
                        status=CheckStatus.WRONG_PASSWORD,
                        message=redact_text(detail),
                        page_html=html,
                        final_url=curr_url,
                    )
                pw_inp = _find_visible(
                    driver,
                    [
                        (By.ID, "Password"),
                        (By.NAME, "Password"),
                        (By.CSS_SELECTOR, "input[type='password']"),
                    ],
                    timeout=0.4,
                    stop_event=stop_event,
                )
                if pw_inp is not None:
                    break

        if pw_inp is None:
            curr_url, html = _current_page_snapshot(driver)
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.ERROR,
                message="Password field did not appear after submitting email.",
                page_html=html,
                final_url=curr_url,
            )

        # Re-verify current host AFTER any redirect before typing the password
        refused = self._refuse_unsafe_form(driver, prop, pw_inp)
        if refused is not None:
            return refused

        logger.info("[%s] Submitting Xior credentials...", prop.name)
        pw_inp.clear()
        pw_inp.send_keys(password)

        submit_btn = _find_visible(
            driver,
            [
                (By.ID, "SubmitLogin"),
                (By.ID, "btnSavePassword"),
                (By.XPATH, "//button[contains(., 'Log in') or contains(., 'Login') or contains(., 'Sign in')]"),
                (By.CSS_SELECTOR, "button[type='submit'], input[type='submit']"),
            ],
            timeout=min(self._element_timeout, 5.0),
            stop_event=stop_event,
        )
        refused = self._refuse_unsafe_form(driver, prop, submit_btn or pw_inp)
        if refused is not None:
            return refused
        if submit_btn is not None:
            _safe_click(driver, submit_btn)
        else:
            pw_inp.submit()

        _wait_for_page_load(driver, timeout=min(self._element_timeout, 10.0))
        return None

    def _wait_for_post_login_state(
        self,
        driver: Any,
        *,
        prop: PropertyConfig,
        stop_event: threading.Event | None,
    ) -> CheckResult | None:
        """Poll after login submission until rooms, no-rooms, wrong-password, or challenge appears."""
        deadline = time.monotonic() + self._post_login_timeout
        last_state = PageState.UNKNOWN
        last_detail = ""
        last_url = ""
        last_html = ""

        while True:
            if stop_event and stop_event.is_set():
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ERROR,
                    message="Check cancelled.",
                )

            _dismiss_alerts(driver)
            _dismiss_cookie_consent(driver)
            last_url, last_html = _current_page_snapshot(driver)
            state, rooms, detail = classify_page(last_html, last_url)
            last_state, last_detail = state, detail

            if state == PageState.ROOMS:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ROOMS,
                    rooms=rooms,
                    page_html=last_html,
                    final_url=last_url,
                )
            if state == PageState.NO_ROOMS:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.NO_ROOMS,
                    rooms=[],
                    message=detail,
                    page_html=last_html,
                    final_url=last_url,
                )
            if state == PageState.WRONG_PASSWORD:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.WRONG_PASSWORD,
                    message=redact_text(detail or "Invalid email or password."),
                    page_html=last_html,
                    final_url=last_url,
                )
            if state == PageState.CHALLENGE:
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.CHALLENGE,
                    message=detail,
                    page_html=last_html,
                    final_url=last_url,
                )
            if state in (PageState.START_APPLICATION, PageState.REGISTER_OR_LOGIN):
                # Hand back to outer loop to advance through intermediate step
                return None

            if time.monotonic() >= deadline:
                break
            if _sleep(0.4, stop_event):
                return CheckResult(
                    property_name=prop.name,
                    url=prop.url,
                    status=CheckStatus.ERROR,
                    message="Check cancelled.",
                )

        if last_state == PageState.LOGIN:
            # Reported as a challenge so the monitor backs off instead of submitting the
            # password every few minutes, which could lock the account.
            return CheckResult(
                property_name=prop.name,
                url=prop.url,
                status=CheckStatus.CHALLENGE,
                message="Still on the login page after submitting (hidden CAPTCHA or slow portal).",
                login_unconfirmed=True,
                page_html=last_html,
                final_url=last_url,
            )

        return CheckResult(
            property_name=prop.name,
            url=prop.url,
            status=CheckStatus.ERROR,
            message=last_detail or "Timed out waiting for rooms table after login.",
            page_html=last_html,
            final_url=last_url,
        )
