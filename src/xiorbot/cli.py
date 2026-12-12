"""Command-line interface for xiorbot."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from xiorbot import __version__
from xiorbot.browser import close_driver, create_driver
from xiorbot.config import (
    DEFAULT_CHECK_INTERVAL,
    MIN_CHECK_INTERVAL,
    AppConfig,
    ConfigError,
    PropertyConfig,
    default_config_path,
    load_config,
    save_config,
    validate_and_normalize_portal_url,
    validate_interval,
)
from xiorbot.discovery import (
    MANUAL_URL_GUIDE,
    DiscoveryError,
    discover_locations,
    filter_countries,
    resolve_residence_portal_url,
)
from xiorbot.monitor import XiorMonitor
from xiorbot.redaction import install_redacting_filter, redact_text
from xiorbot.source import CheckStatus, XiorPortalClient
from xiorbot.telegram import TelegramClient

logger = logging.getLogger("xiorbot.cli")


def configure_logging(*, verbose: bool = False) -> None:
    """Configure console logging with mandatory secret redaction."""
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        )
        root.addHandler(handler)
    else:
        for h in root.handlers:
            h.setLevel(level)
    install_redacting_filter(root)
    # Quiet even with --verbose: Selenium's debug log spells out typed text, including the
    # password, one character at a time, which no redaction filter can catch.
    for name in ("urllib3", "selenium", "undetected_chromedriver", "uc"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{label}{suffix}: ").strip()
    except EOFError:
        return default
    return value if value else default


def _prompt_secret(label: str, *, has_existing: bool = False) -> str:
    hint = " (leave blank to keep existing)" if has_existing else ""
    try:
        return getpass.getpass(f"{label}{hint}: ").strip()
    except EOFError:
        return ""


def _cmd_init(args: argparse.Namespace, config_path: Path) -> int:
    try:
        cfg = load_config(config_path)
    except ConfigError:
        cfg = AppConfig()

    print(f"Xior Housing Bot v{__version__} — Interactive Setup")
    print(f"Config file: {config_path}\n")

    print("Requirements:")
    print("  • Google Chrome must be installed on this computer.")
    print("  • You need your own Xior account (use a unique password dedicated to Xior).\n")

    # 1. Telegram token
    token = _prompt_secret("Telegram bot token", has_existing=bool(cfg.telegram_token))
    if token:
        cfg.telegram_token = token
        cfg.env_overrides.discard("telegram_token")

    # 2. Admin chat ID (optionally auto-detect via /start)
    if cfg.telegram_token:
        detect = _prompt(
            "Auto-detect Admin Chat ID by sending /start to your bot now? (y/N)",
            default="n",
        ).lower()
        if detect in ("y", "yes"):
            print("Send /start to your bot in Telegram within 30 seconds...")
            tg = TelegramClient(cfg.telegram_token)
            detected = tg.detect_chat_id(timeout_sec=30)
            if detected is None:
                print("No /start message detected within 30 seconds.")
            else:
                chat_id, sender = detected
                answer = _prompt(f"Found {sender} (chat ID {chat_id}). Is this you? (y/N)", "n")
                if answer.lower() in ("y", "yes"):
                    cfg.admin_chat_id = chat_id
                    cfg.env_overrides.discard("admin_chat_id")

    # Accepting a default that came from the environment must not write it to disk
    admin_id = _prompt("Admin Telegram Chat ID", default=cfg.admin_chat_id)
    if admin_id != cfg.admin_chat_id:
        cfg.admin_chat_id = admin_id
        cfg.env_overrides.discard("admin_chat_id")

    # 3. Xior credentials
    email = _prompt("Xior account email", default=cfg.email)
    if email != cfg.email:
        cfg.email = email
        cfg.env_overrides.discard("email")

    password = _prompt_secret(
        "Xior account password (use a unique password)",
        has_existing=bool(cfg.password),
    )
    if password:
        cfg.password = password
        cfg.env_overrides.discard("password")

    # 4. Properties (optional live discovery or paste portal URL)
    print("\nResidences to monitor:")
    if cfg.properties:
        for idx, prop in enumerate(cfg.properties, start=1):
            print(f"  {idx}. {prop.name} -> {prop.url}")

    browse = _prompt(
        "Browse live Xior locations in Chrome to find a residence? (y/N)",
        default="n",
    ).lower()
    if browse in ("y", "yes"):
        try:
            print("Opening xiorstudenthousing.eu in Chrome to load locations...")
            countries = discover_locations(offscreen=not args.visible)
            for idx, country in enumerate(countries, start=1):
                print(f"  {idx}. {country.name} ({len(country.cities)} cities)")
            c_pick = _prompt("Select country number (or leave blank to skip)")
            if c_pick.isdigit() and 1 <= int(c_pick) <= len(countries):
                chosen_country = countries[int(c_pick) - 1]
                for idx, city in enumerate(chosen_country.cities, start=1):
                    print(f"  {idx}. {city.name} ({len(city.residences)} residences)")
                city_pick = _prompt("Select city number")
                if city_pick.isdigit() and 1 <= int(city_pick) <= len(chosen_country.cities):
                    chosen_city = chosen_country.cities[int(city_pick) - 1]
                    for idx, res in enumerate(chosen_city.residences, start=1):
                        print(f"  {idx}. {res.name} ({res.page_url})")
                    r_pick = _prompt("Select residence number")
                    if r_pick.isdigit() and 1 <= int(r_pick) <= len(chosen_city.residences):
                        chosen_res = chosen_city.residences[int(r_pick) - 1]
                        print(f"Checking {chosen_res.name} for a RentCafe portal link...")
                        portal_url = resolve_residence_portal_url(
                            chosen_res.page_url,
                            offscreen=not args.visible,
                        )
                        if portal_url:
                            print(f"Found portal URL: {portal_url}")
                            label = _prompt(
                                "Property label",
                                default=f"{chosen_city.name} - {chosen_res.name}",
                            )
                            if not any(p.url == portal_url for p in cfg.properties):
                                cfg.properties.append(PropertyConfig(name=label, url=portal_url))
                        else:
                            print(
                                "This residence page did not expose a direct securerc.co.uk link."
                            )
                            print(MANUAL_URL_GUIDE)
        except DiscoveryError as exc:
            print(f"Live discovery unavailable: {exc}")
            print(MANUAL_URL_GUIDE)

    while True:
        add_more = _prompt(
            "Add a Xior portal URL manually? (y/N)"
            if cfg.properties
            else "Add a Xior portal URL now? (Y/n)",
            default="n" if cfg.properties else "y",
        ).lower()
        if add_more not in ("y", "yes"):
            break
        name = _prompt("Residence label (e.g. Amsterdam - Student)")
        raw_url = _prompt("Portal URL (https://*.securerc.co.uk/onlineleasing/...)")
        try:
            norm_url = validate_and_normalize_portal_url(raw_url)
            if not name:
                print("Error: Residence label cannot be empty.")
                continue
            if any(p.url == norm_url for p in cfg.properties):
                print("That portal URL is already in your config.")
                continue
            cfg.properties.append(PropertyConfig(name=name, url=norm_url))
            print(f"Added: {name} -> {norm_url}")
        except ConfigError as exc:
            print(f"Invalid URL: {exc}")

    # 5. Interval
    while True:
        raw_interval = _prompt(
            f"Check interval in seconds (minimum {MIN_CHECK_INTERVAL})",
            default=str(cfg.check_interval or DEFAULT_CHECK_INTERVAL),
        )
        try:
            cfg.check_interval = validate_interval(raw_interval)
            break
        except ConfigError as exc:
            print(f"Error: {exc}")

    offscreen_ans = _prompt(
        "Run Chrome off-screen (invisible)? (Y/n)",
        default="y" if cfg.offscreen else "n",
    ).lower()
    cfg.offscreen = offscreen_ans not in ("n", "no")

    saved = save_config(cfg, config_path)
    print(f"\nConfiguration saved to {saved} (mode 0600).")
    print("Next steps:")
    print("  • Test Telegram:  xiorbot test-telegram")
    print("  • One-off check:  xiorbot check")
    print("  • Start monitor:  xiorbot run")
    return 0


def _cmd_locations(args: argparse.Namespace, config_path: Path) -> int:
    configured: list[PropertyConfig] = []
    try:
        configured = load_config(config_path).properties
    except ConfigError:
        configured = []

    if args.configured:
        if args.json:
            print(
                json.dumps(
                    {
                        "source": "configured",
                        "properties": [{"name": p.name, "url": p.url} for p in configured],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if configured:
            print("Configured Xior properties:")
            for idx, prop in enumerate(configured, start=1):
                print(f"  {idx}. {prop.name}\n     {prop.url}")
        else:
            print("No Xior properties configured yet.")
        print()
        print(MANUAL_URL_GUIDE)
        return 0

    try:
        countries = discover_locations(offscreen=not args.visible)
    except DiscoveryError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "source": "fallback",
                        "error": str(exc),
                        "configured_properties": [
                            {"name": p.name, "url": p.url} for p in configured
                        ],
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 1
        print(f"Live location discovery unavailable: {exc}\n", file=sys.stderr)
        if configured:
            print("Configured Xior properties:")
            for idx, prop in enumerate(configured, start=1):
                print(f"  {idx}. {prop.name}\n     {prop.url}")
            print()
        print(MANUAL_URL_GUIDE)
        return 1

    filtered = filter_countries(
        countries,
        country_query=args.country,
        city_query=args.city,
    )

    resolved_map: dict[str, str | None] = {}
    if args.resolve:
        all_residences = [
            res
            for country in filtered
            for city in country.cities
            for res in city.residences
        ]
        if len(all_residences) > 10:
            print(
                f"Error: --resolve matched {len(all_residences)} residences. "
                "Narrow the filter with --country and/or --city (max 10 residences at once).",
                file=sys.stderr,
            )
            return 2
        if all_residences:
            driver = create_driver(offscreen=not args.visible)
            try:
                for res in all_residences:
                    try:
                        resolved_map[res.page_url] = resolve_residence_portal_url(
                            res.page_url,
                            driver=driver,
                        )
                    except DiscoveryError:
                        resolved_map[res.page_url] = None
            finally:
                close_driver(driver)

    if args.json:
        payload_countries: list[dict[str, Any]] = []
        for country in filtered:
            c_dict: dict[str, Any] = {"name": country.name, "cities": []}
            for city in country.cities:
                res_list = []
                for res in city.residences:
                    item = res.to_dict()
                    if res.page_url in resolved_map:
                        item["portal_url"] = resolved_map[res.page_url]
                    res_list.append(item)
                c_dict["cities"].append({"name": city.name, "residences": res_list})
            payload_countries.append(c_dict)
        print(
            json.dumps(
                {
                    "source": "live",
                    "catalog_url": "https://www.xiorstudenthousing.eu/",
                    "countries": payload_countries,
                    "configured_properties": [
                        {"name": p.name, "url": p.url} for p in configured
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if not filtered:
        print("No matching Xior countries or cities found.")
        return 0

    total_cities = sum(len(c.cities) for c in filtered)
    total_residences = sum(
        len(city.residences) for c in filtered for city in c.cities
    )
    print(
        f"Live Xior locations ({len(filtered)} country/countries, "
        f"{total_cities} cities, {total_residences} residences):\n"
    )
    for country in filtered:
        print(f"{country.name}:")
        for city in country.cities:
            print(f"  {city.name} ({len(city.residences)}):")
            for res in city.residences:
                line = f"    - {res.name}  [{res.page_url}]"
                if res.page_url in resolved_map:
                    portal = resolved_map[res.page_url]
                    line += f"\n      portal: {portal or '(not linked publicly — copy from Xior login flow)'}"
                print(line)
        print()

    print("Tip: Filter with --country / --city and pass --resolve to look up RentCafe portal links,")
    print("or add any residence portal URL directly with `xiorbot add-property`.")
    return 0


def _cmd_add_property(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    name = (args.name or "").strip() or _prompt("Residence label (e.g. Amsterdam - Student)")
    raw_url = (args.url or "").strip() or _prompt(
        "Portal URL (https://*.securerc.co.uk/onlineleasing/...)"
    )

    if not name:
        print("Error: Property name cannot be empty.", file=sys.stderr)
        return 2

    normalized = validate_and_normalize_portal_url(raw_url)
    if any(p.url == normalized for p in cfg.properties):
        print(f"Error: Property URL is already configured: {normalized}", file=sys.stderr)
        return 2

    cfg.properties.append(PropertyConfig(name=name, url=normalized))
    saved = save_config(cfg, config_path)
    print(f"Added property '{name}' -> {normalized}")
    print(f"Saved config to {saved}")
    return 0


def _cmd_remove_property(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    if not cfg.properties:
        print("No properties are currently configured.", file=sys.stderr)
        return 2

    target_idx: int | None = None
    if args.index is not None:
        if 1 <= args.index <= len(cfg.properties):
            target_idx = args.index - 1
        else:
            print(
                f"Error: --index must be between 1 and {len(cfg.properties)}.",
                file=sys.stderr,
            )
            return 2
    elif args.name:
        needle = args.name.strip().lower()
        for idx, prop in enumerate(cfg.properties):
            if prop.name.lower() == needle:
                target_idx = idx
                break
        if target_idx is None:
            print(f"Error: No configured property named {args.name!r}.", file=sys.stderr)
            return 2
    elif args.url:
        try:
            needle_url = validate_and_normalize_portal_url(args.url)
        except ConfigError:
            needle_url = args.url.strip()
        for idx, prop in enumerate(cfg.properties):
            if prop.url == needle_url:
                target_idx = idx
                break
        if target_idx is None:
            print(f"Error: No configured property with URL {args.url!r}.", file=sys.stderr)
            return 2
    else:
        print("Configured properties:")
        for idx, prop in enumerate(cfg.properties, start=1):
            print(f"  {idx}. {prop.name} ({prop.url})")
        choice = _prompt("Enter number to remove")
        if not choice.isdigit() or not (1 <= int(choice) <= len(cfg.properties)):
            print("Error: Invalid selection.", file=sys.stderr)
            return 2
        target_idx = int(choice) - 1

    removed = cfg.properties.pop(target_idx)
    save_config(cfg, config_path)
    print(f"Removed property '{removed.name}' ({removed.url}).")
    return 0


def _cmd_check(args: argparse.Namespace, config_path: Path) -> int:
    """One-shot read-only check. Sends no Telegram messages and changes no state."""
    cfg = load_config(config_path)

    properties: list[PropertyConfig]
    if args.url:
        normalized = validate_and_normalize_portal_url(args.url)
        properties = [PropertyConfig(name=args.name or "Ad-hoc Property", url=normalized)]
    else:
        properties = list(cfg.properties)

    if not properties:
        print(
            "Error: No properties to check. Configure one with `xiorbot add-property` "
            "or pass `--url https://...securerc.co.uk/onlineleasing/.../guestlogin.aspx`.",
            file=sys.stderr,
        )
        return 2

    offscreen = False if args.visible else cfg.offscreen
    has_creds = bool(cfg.email and cfg.password)
    if not has_creds:
        print(
            "Note: No Xior account credentials configured; check will stop at the login page."
        )

    client = XiorPortalClient()
    driver = create_driver(offscreen=offscreen)
    exit_code = 0
    try:
        for prop in properties:
            print(f"\nChecking: {prop.name}")
            print(f"URL:      {prop.url}")
            result = client.check_property(
                driver,
                prop,
                email=cfg.email,
                password=cfg.password,
                allow_login=has_creds,
            )
            if result.status == CheckStatus.ROOMS:
                print(f"Status:   AVAILABLE ({len(result.rooms)} room(s))")
                for idx, room in enumerate(result.rooms, start=1):
                    parts = [room.apartment]
                    if room.sqm:
                        parts.append(room.sqm)
                    if room.rent:
                        parts.append(room.rent)
                    if room.date_available:
                        parts.append(f"from {room.date_available}")
                    if room.restrictions:
                        parts.append(f"({room.restrictions})")
                    print(f"  {idx}. " + " | ".join(parts))
            elif result.status == CheckStatus.NO_ROOMS:
                print("Status:   NO ROOMS AVAILABLE (confirmed by portal)")
            elif result.status == CheckStatus.AUTH_REQUIRED:
                print(f"Status:   LOGIN REQUIRED ({result.message})")
                print(f"Page URL: {result.final_url}")
            elif result.status == CheckStatus.WRONG_PASSWORD:
                print(f"Status:   AUTHENTICATION FAILED ({redact_text(result.message)})")
                exit_code = 1
            elif result.status == CheckStatus.CHALLENGE:
                print(f"Status:   CHALLENGE / CAPTCHA ({redact_text(result.message)})")
                exit_code = 1
            else:
                print(f"Status:   ERROR ({redact_text(result.message)})")
                exit_code = 1
    finally:
        close_driver(driver)

    return exit_code


def _cmd_test_telegram(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    if not cfg.telegram_token:
        print("Error: Telegram bot token is not configured.", file=sys.stderr)
        return 2
    if not cfg.admin_chat_id:
        print("Error: Admin chat ID is not configured.", file=sys.stderr)
        return 2

    tg = TelegramClient(cfg.telegram_token)
    if tg.send_test_message(cfg.admin_chat_id):
        print(f"Test message sent successfully to chat ID {cfg.admin_chat_id}.")
        return 0
    print("Error: Failed to send Telegram test message. Check your token and chat ID.", file=sys.stderr)
    return 1


def _cmd_run(args: argparse.Namespace, config_path: Path) -> int:
    cfg = load_config(config_path)
    if args.visible:
        cfg.offscreen = False

    stop_event = threading.Event()
    monitor = XiorMonitor(cfg, stop_event=stop_event)
    monitor.validate_for_run()

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d; stopping cleanly...", signum)
        monitor.stop()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    try:
        monitor.run()
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

    if monitor.auth_halted:
        # Exit code 0 on purpose: a service manager would restart a "failed" bot every few
        # seconds, and each restart would send the rejected password to Xior again.
        logger.error("Stopped because Xior rejected the login. Fix the password, then start again.")
    return 0


def _cmd_gui(args: argparse.Namespace, config_path: Path) -> int:
    from xiorbot.gui import run_gui

    return run_gui(config_path=config_path, demo=bool(getattr(args, "demo", False)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xiorbot",
        description="Monitor Xior Student Housing room availability via Chrome and Telegram.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (defaults to OS per-user config directory).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"xiorbot {__version__}",
    )

    sub = parser.add_subparsers(dest="command")

    p_init = sub.add_parser("init", help="Interactive setup wizard.")
    p_init.add_argument("--visible", action="store_true", help="Show Chrome window during discovery.")

    p_loc = sub.add_parser("locations", help="List available Xior countries, cities, and residences.")
    p_loc.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    p_loc.add_argument("--country", default=None, help="Filter by country name.")
    p_loc.add_argument("--city", default=None, help="Filter by city name.")
    p_loc.add_argument(
        "--resolve",
        action="store_true",
        help="Inspect matching residence pages (up to 10) to extract securerc.co.uk portal links.",
    )
    p_loc.add_argument(
        "--configured",
        action="store_true",
        help="Show configured properties and manual URL guide without launching Chrome.",
    )
    p_loc.add_argument("--visible", action="store_true", help="Show Chrome window during discovery.")

    p_add = sub.add_parser("add-property", help="Add a Xior residence portal URL to config.")
    p_add.add_argument("--name", default=None, help="Friendly label for the residence.")
    p_add.add_argument("--url", default=None, help="RentCafe portal URL (https://*.securerc.co.uk/...).")

    p_rem = sub.add_parser("remove-property", help="Remove a configured Xior residence.")
    p_rem.add_argument("--name", default=None, help="Exact property label to remove.")
    p_rem.add_argument("--url", default=None, help="Property portal URL to remove.")
    p_rem.add_argument("--index", type=int, default=None, help="1-based index of property to remove.")

    p_check = sub.add_parser(
        "check",
        help="Run a single read-only check (no Telegram messages, no state changes).",
    )
    p_check.add_argument("--url", default=None, help="Check a single portal URL without saving config.")
    p_check.add_argument("--name", default=None, help="Optional label when using --url.")
    p_check.add_argument("--visible", action="store_true", help="Show Chrome window.")

    sub.add_parser("test-telegram", help="Send one test message to the configured admin chat ID.")

    p_run = sub.add_parser("run", help="Start continuous monitoring until Ctrl+C.")
    p_run.add_argument("--visible", action="store_true", help="Show Chrome window instead of off-screen.")

    p_gui = sub.add_parser("gui", help="Launch the desktop graphical interface.")
    p_gui.add_argument("--demo", action="store_true", help=argparse.SUPPRESS)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Frozen executable launched with no arguments defaults to the GUI
    if getattr(sys, "frozen", False) and not raw_args:
        raw_args = ["gui"]

    parser = build_parser()
    args = parser.parse_args(raw_args)

    if not args.command:
        parser.print_help()
        return 0

    configure_logging(verbose=bool(args.verbose))
    config_path = args.config if args.config is not None else default_config_path()

    handlers = {
        "init": _cmd_init,
        "locations": _cmd_locations,
        "add-property": _cmd_add_property,
        "remove-property": _cmd_remove_property,
        "check": _cmd_check,
        "test-telegram": _cmd_test_telegram,
        "run": _cmd_run,
        "gui": _cmd_gui,
    }

    try:
        return handlers[args.command](args, config_path)
    except ConfigError as exc:
        print(f"Configuration error: {redact_text(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        safe_msg = redact_text(str(exc))
        if args.verbose:
            logger.exception("Unhandled error: %s", safe_msg)
        else:
            print(f"Error: {safe_msg}", file=sys.stderr)
        return 1
