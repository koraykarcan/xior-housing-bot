"""Desktop tkinter GUI for Xior Housing Bot.

Design guarantees:
  - Telegram token and Xior password fields are masked by default.
  - All network / Chrome work runs off the UI thread; widgets are touched
    exclusively from the Tk main thread via ``root.after``.
  - Live log pane uses a redacting logging handler so secrets never appear.
  - Supports adding/removing Xior properties, live location browsing,
    testing Telegram, opt-in 7-day debug snapshots, and update checks
    (opening the GitHub Releases page in the browser).
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk
from typing import Any

from xiorbot import __version__
from xiorbot.browser import close_driver, create_driver
from xiorbot.config import (
    DEFAULT_CHECK_INTERVAL,
    MIN_CHECK_INTERVAL,
    AppConfig,
    ConfigError,
    PropertyConfig,
    UserConfig,
    default_config_path,
    load_config,
    save_config,
    validate_and_normalize_portal_url,
    validate_interval,
)
from xiorbot.discovery import (
    MANUAL_URL_GUIDE,
    DiscoveredCountry,
    DiscoveryError,
    discover_locations,
    resolve_residence_portal_url,
)
from xiorbot.monitor import XiorMonitor
from xiorbot.redaction import RedactingFilter, redact_text, register_secrets
from xiorbot.snapshots import open_snapshot_folder
from xiorbot.source import CheckStatus, XiorPortalClient
from xiorbot.telegram import TelegramClient
from xiorbot.updater import check_for_updates, open_release_page

logger = logging.getLogger("xiorbot.gui")

CLOSE_TIMEOUT_SEC = 30.0


class QueueLogHandler(logging.Handler):
    """Thread-safe logging handler that forwards redacted log lines to Tk."""

    def __init__(self, log_queue: queue.Queue[str]) -> None:
        super().__init__()
        self.log_queue = log_queue
        self.addFilter(RedactingFilter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            formatted = redact_text(self.format(record))
            self.log_queue.put_nowait(formatted)
        except Exception:
            pass


class XiorBotGUI:
    """Main Tkinter application window for xiorbot."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        config_path: Path | None = None,
        demo: bool = False,
    ) -> None:
        self.root = root
        self.config_path = config_path or default_config_path()
        self.demo = demo

        self.root.title(f"Xior Housing Bot v{__version__}")
        self.root.geometry("1160x720")
        self.root.minsize(1020, 640)

        self._log_queue: queue.Queue[str] = queue.Queue()
        self._monitor: XiorMonitor | None = None
        self._monitor_thread: threading.Thread | None = None
        self._properties: list[PropertyConfig] = []
        self._users: list[UserConfig] = []
        self._discovered_countries: list[DiscoveredCountry] = []
        self._tray_icon: Any | None = None
        self._env_overrides: set[str] = set()
        self._env_values: dict[str, str] = {}
        self._chrome_threads: list[threading.Thread] = []

        self._setup_logging()
        self._build_ui()

        if self.demo:
            self._populate_demo_data()
        else:
            self._load_config_into_ui()
            self._setup_optional_tray()
            self.root.after(4000, self._check_updates_silently)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_ui()

    # ── Logging ───────────────────────────────────────────────────────────────

    def _setup_logging(self) -> None:
        self._queue_handler = QueueLogHandler(self._log_queue)
        self._queue_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
        )
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self._queue_handler)

    # ── UI Construction ───────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        try:
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        # Top header bar (violet/blue accent on dark)
        header = tk.Frame(self.root, bg="#11162a", pady=10, padx=16)
        header.pack(side=tk.TOP, fill=tk.X)

        tk.Label(
            header,
            text="XIOR HOUSING BOT",
            bg="#11162a",
            fg="#e2e8f0",
            font=("Helvetica", 15, "bold"),
        ).pack(side=tk.LEFT)

        tk.Label(
            header,
            text=f"  v{__version__}  •  Chrome + Telegram Monitor",
            bg="#11162a",
            fg="#a78bfa",
            font=("Helvetica", 10),
        ).pack(side=tk.LEFT, padx=(6, 0))

        self.status_badge = tk.Label(
            header,
            text="STOPPED",
            bg="#312e81",
            fg="#c4b5fd",
            font=("Helvetica", 10, "bold"),
            padx=10,
            pady=3,
        )
        self.status_badge.pack(side=tk.RIGHT)

        # Main split pane
        main_pane = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        main_pane.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        left_container = ttk.Frame(main_pane)
        right_container = ttk.Frame(main_pane)
        main_pane.add(left_container, weight=3)
        main_pane.add(right_container, weight=4)

        self._build_left_settings(left_container)
        self._build_right_panel(right_container)

    def _build_left_settings(self, parent: ttk.Frame) -> None:
        # ── Credentials & Settings ────────────────────────────────────────────
        cred_frame = ttk.LabelFrame(parent, text="Account & Telegram Settings", padding=8)
        cred_frame.pack(fill=tk.X, pady=(0, 8))

        self.token_var = tk.StringVar()
        self.admin_var = tk.StringVar()
        self.email_var = tk.StringVar()
        self.password_var = tk.StringVar()
        self.interval_var = tk.StringVar(value=str(DEFAULT_CHECK_INTERVAL))
        self.offscreen_var = tk.BooleanVar(value=True)
        self.snapshots_var = tk.BooleanVar(value=False)

        row = 0
        ttk.Label(cred_frame, text="Telegram Token:").grid(row=row, column=0, sticky=tk.W, pady=3)
        self.token_entry = ttk.Entry(cred_frame, textvariable=self.token_var, show="•", width=30)
        self.token_entry.grid(row=row, column=1, sticky="ew", padx=(6, 4), pady=3)
        self._token_shown = False
        self._btn_show_token = ttk.Button(
            cred_frame, text="Show", width=6, command=self._toggle_token_visibility
        )
        self._btn_show_token.grid(row=row, column=2, pady=3)
        row += 1

        ttk.Label(cred_frame, text="Admin Chat ID:").grid(row=row, column=0, sticky=tk.W, pady=3)
        ttk.Entry(cred_frame, textvariable=self.admin_var, width=30).grid(
            row=row, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=3
        )
        row += 1

        ttk.Label(cred_frame, text="Xior Email:").grid(row=row, column=0, sticky=tk.W, pady=3)
        ttk.Entry(cred_frame, textvariable=self.email_var, width=30).grid(
            row=row, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=3
        )
        row += 1

        ttk.Label(cred_frame, text="Xior Password:").grid(row=row, column=0, sticky=tk.W, pady=3)
        self.password_entry = ttk.Entry(
            cred_frame, textvariable=self.password_var, show="•", width=30
        )
        self.password_entry.grid(row=row, column=1, sticky="ew", padx=(6, 4), pady=3)
        self._pw_shown = False
        self._btn_show_pw = ttk.Button(
            cred_frame, text="Show", width=6, command=self._toggle_pw_visibility
        )
        self._btn_show_pw.grid(row=row, column=2, pady=3)
        row += 1

        ttk.Label(cred_frame, text=f"Interval (s, ≥{MIN_CHECK_INTERVAL}):").grid(
            row=row, column=0, sticky=tk.W, pady=3
        )
        ttk.Entry(cred_frame, textvariable=self.interval_var, width=10).grid(
            row=row, column=1, sticky=tk.W, padx=(6, 0), pady=3
        )
        row += 1

        opts_row = ttk.Frame(cred_frame)
        opts_row.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(4, 2))
        ttk.Checkbutton(
            opts_row, text="Run Chrome off-screen", variable=self.offscreen_var
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(
            opts_row, text="Debug snapshots (opt-in, 7d)", variable=self.snapshots_var
        ).pack(side=tk.LEFT)

        cred_frame.columnconfigure(1, weight=1)

        # ── Extra Recipients ──────────────────────────────────────────────────
        users_frame = ttk.LabelFrame(parent, text="Additional Telegram Recipients", padding=8)
        users_frame.pack(fill=tk.X, pady=(0, 8))

        self.users_listbox = tk.Listbox(
            users_frame,
            height=3,
            bg="#141b36",
            fg="#e2e8f0",
            selectbackground="#4f46e5",
            selectforeground="#ffffff",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#334155",
        )
        self.users_listbox.pack(fill=tk.X, pady=(0, 4))

        u_add_row = ttk.Frame(users_frame)
        u_add_row.pack(fill=tk.X)
        self.new_user_id_var = tk.StringVar()
        self.new_user_name_var = tk.StringVar()
        ttk.Label(u_add_row, text="Chat ID:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(u_add_row, textvariable=self.new_user_id_var, width=12).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4)
        )
        ttk.Label(u_add_row, text="Name:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(u_add_row, textvariable=self.new_user_name_var, width=12).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4)
        )
        ttk.Button(u_add_row, text="+ Add", width=7, command=self._add_user).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(u_add_row, text="Remove", width=8, command=self._remove_selected_user).pack(
            side=tk.LEFT
        )

        # ── Monitored Properties ──────────────────────────────────────────────
        props_frame = ttk.LabelFrame(parent, text="Monitored Xior Residences", padding=8)
        props_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        self.props_listbox = tk.Listbox(
            props_frame,
            height=5,
            bg="#141b36",
            fg="#e2e8f0",
            selectbackground="#4f46e5",
            selectforeground="#ffffff",
            relief=tk.FLAT,
            highlightthickness=1,
            highlightbackground="#334155",
        )
        self.props_listbox.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        p_btns = ttk.Frame(props_frame)
        p_btns.pack(fill=tk.X)
        ttk.Button(p_btns, text="+ Add Property", command=self._open_add_property_dialog).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(p_btns, text="Remove", command=self._remove_selected_property).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        self.btn_browse = ttk.Button(
            p_btns, text="Browse Locations", command=self._open_location_browser
        )
        self.btn_browse.pack(side=tk.LEFT)

        # ── Action Bar ────────────────────────────────────────────────────────
        actions = ttk.Frame(parent)
        actions.pack(fill=tk.X)

        self.btn_save = ttk.Button(actions, text="Save", command=self._save_ui_config)
        self.btn_save.pack(side=tk.LEFT, padx=(0, 4))

        self.btn_test_tg = ttk.Button(actions, text="Test Telegram", command=self._test_telegram)
        self.btn_test_tg.pack(side=tk.LEFT, padx=(0, 4))

        self.btn_check = ttk.Button(actions, text="Check Now", command=self._run_one_check)
        self.btn_check.pack(side=tk.LEFT, padx=(0, 4))

        ttk.Button(actions, text="Snapshots", command=open_snapshot_folder).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(actions, text="Updates", command=self._manual_update_check).pack(side=tk.LEFT)

    def _build_right_panel(self, parent: ttk.Frame) -> None:
        # Control bar
        ctrl = ttk.LabelFrame(parent, text="Monitor Control", padding=8)
        ctrl.pack(fill=tk.X, pady=(0, 8))

        btn_row = ttk.Frame(ctrl)
        btn_row.pack(fill=tk.X)
        self.btn_start = ttk.Button(btn_row, text="▶ Start Monitoring", command=self._start_monitor)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_stop = ttk.Button(
            btn_row, text="⏹ Stop", command=self._stop_monitor, state=tk.DISABLED
        )
        self.btn_stop.pack(side=tk.LEFT)

        self.diag_var = tk.StringVar(value="Idle. Ready to monitor.")
        ttk.Label(ctrl, textvariable=self.diag_var, foreground="#4f46e5").pack(
            anchor=tk.W, pady=(6, 0)
        )

        # Live logs
        log_frame = ttk.LabelFrame(parent, text="Live Log (secrets redacted)", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            state="disabled",
            bg="#0b1020",
            fg="#c4b5fd",
            insertbackground="#ffffff",
            font=("Menlo", 10),
            wrap=tk.WORD,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    # ── Masking helpers ───────────────────────────────────────────────────────

    def _toggle_token_visibility(self) -> None:
        self._token_shown = not self._token_shown
        self.token_entry.config(show="" if self._token_shown else "•")
        self._btn_show_token.config(text="Hide" if self._token_shown else "Show")

    def _toggle_pw_visibility(self) -> None:
        self._pw_shown = not self._pw_shown
        self.password_entry.config(show="" if self._pw_shown else "•")
        self._btn_show_pw.config(text="Hide" if self._pw_shown else "Show")

    # ── Config Load / Save ────────────────────────────────────────────────────

    def _load_config_into_ui(self) -> None:
        try:
            cfg = load_config(self.config_path)
        except ConfigError as exc:
            logger.error("Could not load config: %s", exc)
            cfg = AppConfig()

        self._env_overrides = set(cfg.env_overrides)
        self._env_values = {name: getattr(cfg, name) for name in cfg.env_overrides}
        self.token_var.set(cfg.telegram_token)
        self.admin_var.set(cfg.admin_chat_id)
        self.email_var.set(cfg.email)
        self.password_var.set(cfg.password)
        self.interval_var.set(str(cfg.check_interval))
        self.offscreen_var.set(cfg.offscreen)
        self.snapshots_var.set(cfg.debug_snapshots)

        self._properties = list(cfg.properties)
        self._users = list(cfg.users)
        self._refresh_properties_list()
        self._refresh_users_list()

    def _build_config_from_ui(self) -> AppConfig:
        interval = validate_interval(self.interval_var.get().strip())
        cfg = AppConfig(
            telegram_token=self.token_var.get().strip(),
            admin_chat_id=self.admin_var.get().strip(),
            users=list(self._users),
            email=self.email_var.get().strip(),
            password=self.password_var.get(),
            properties=list(self._properties),
            check_interval=interval,
            offscreen=bool(self.offscreen_var.get()),
            debug_snapshots=bool(self.snapshots_var.get()),
            env_overrides=set(self._env_overrides),
        )
        register_secrets(cfg.telegram_token, cfg.password)
        return cfg

    def _save_ui_config(self) -> bool:
        try:
            cfg = self._build_config_from_ui()
            # Values from environment variables stay off the disk unless the user edited them here
            cfg.env_overrides = {
                name for name in self._env_overrides if getattr(cfg, name) == self._env_values[name]
            }
            path = save_config(cfg, self.config_path)
            self._env_overrides = set(cfg.env_overrides)
            logger.info("Configuration saved to %s.", path)
            messagebox.showinfo("Saved", f"Configuration saved to:\n{path}")
            return True
        except ConfigError as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
            return False

    # ── Users & Properties Lists ──────────────────────────────────────────────

    def _refresh_users_list(self) -> None:
        self.users_listbox.delete(0, tk.END)
        for user in self._users:
            label = f"{user.id}  ({user.name})" if user.name else user.id
            self.users_listbox.insert(tk.END, label)

    def _add_user(self) -> None:
        uid = self.new_user_id_var.get().strip()
        name = self.new_user_name_var.get().strip()
        if not uid:
            return
        if any(u.id == uid for u in self._users):
            messagebox.showinfo("Duplicate", f"Chat ID {uid} is already in the list.")
            return
        self._users.append(UserConfig(id=uid, name=name))
        self.new_user_id_var.set("")
        self.new_user_name_var.set("")
        self._refresh_users_list()

    def _remove_selected_user(self) -> None:
        sel = self.users_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(self._users):
            self._users.pop(idx)
            self._refresh_users_list()

    def _refresh_properties_list(self) -> None:
        self.props_listbox.delete(0, tk.END)
        for prop in self._properties:
            self.props_listbox.insert(tk.END, f"{prop.name}  —  {prop.url}")

    def _remove_selected_property(self) -> None:
        sel = self.props_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        if 0 <= idx < len(self._properties):
            removed = self._properties.pop(idx)
            self._refresh_properties_list()
            logger.info("Removed property '%s'.", removed.name)

    def _open_add_property_dialog(self, *, prefill_name: str = "", prefill_url: str = "") -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("Add Xior Residence")
        dlg.geometry("560x220")
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frame, text="Residence Label:").grid(row=0, column=0, sticky=tk.W, pady=4)
        name_var = tk.StringVar(value=prefill_name)
        ttk.Entry(frame, textvariable=name_var, width=50).grid(row=0, column=1, sticky="ew", pady=4)

        ttk.Label(frame, text="Portal URL:").grid(row=1, column=0, sticky=tk.W, pady=4)
        url_var = tk.StringVar(value=prefill_url)
        ttk.Entry(frame, textvariable=url_var, width=50).grid(row=1, column=1, sticky="ew", pady=4)

        ttk.Label(
            frame,
            text="Must be https://*.securerc.co.uk/onlineleasing/... (tracking params stripped automatically).",
            foreground="#64748b",
            wraplength=500,
        ).grid(row=2, column=0, columnspan=2, sticky=tk.W, pady=(4, 10))

        def _confirm() -> None:
            name = name_var.get().strip()
            raw_url = url_var.get().strip()
            if not name:
                messagebox.showwarning("Missing Name", "Please enter a residence label.", parent=dlg)
                return
            try:
                norm_url = validate_and_normalize_portal_url(raw_url)
            except ConfigError as exc:
                messagebox.showerror("Invalid Portal URL", str(exc), parent=dlg)
                return
            if any(p.url == norm_url for p in self._properties):
                messagebox.showinfo("Duplicate", "This residence URL is already added.", parent=dlg)
                return
            self._properties.append(PropertyConfig(name=name, url=norm_url))
            self._refresh_properties_list()
            logger.info("Added property '%s'.", name)
            dlg.destroy()

        btn_bar = ttk.Frame(frame)
        btn_bar.grid(row=3, column=0, columnspan=2, sticky=tk.E)
        ttk.Button(btn_bar, text="Cancel", command=dlg.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btn_bar, text="Add Residence", command=_confirm).pack(side=tk.RIGHT)
        frame.columnconfigure(1, weight=1)

    # ── Live Location Browser (background thread) ─────────────────────────────

    def _open_location_browser(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title("Browse Xior Locations")
        dlg.geometry("640x420")
        dlg.transient(self.root)

        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        status_var = tk.StringVar(value="Loading live locations from xiorstudenthousing.eu...")
        ttk.Label(frame, textvariable=status_var).pack(anchor=tk.W, pady=(0, 8))

        pickers = ttk.Frame(frame)
        pickers.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(pickers, text="Country:").grid(row=0, column=0, sticky=tk.W, padx=(0, 6))
        country_var = tk.StringVar()
        country_cb = ttk.Combobox(pickers, textvariable=country_var, state="readonly", width=22)
        country_cb.grid(row=0, column=1, padx=(0, 12))

        ttk.Label(pickers, text="City:").grid(row=0, column=2, sticky=tk.W, padx=(0, 6))
        city_var = tk.StringVar()
        city_cb = ttk.Combobox(pickers, textvariable=city_var, state="readonly", width=22)
        city_cb.grid(row=0, column=3)

        res_listbox = tk.Listbox(frame, height=11)
        res_listbox.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        current_residences: list[Any] = []

        def _populate_countries(countries: list[DiscoveredCountry]) -> None:
            self._discovered_countries = countries
            country_cb["values"] = [c.name for c in countries]
            if countries:
                country_cb.current(0)
                _on_country_change()
            status_var.set(
                f"Loaded {len(countries)} countries. Select a residence and click 'Resolve Portal URL'."
            )

        def _on_country_change(_event: Any = None) -> None:
            c_name = country_var.get()
            match = next((c for c in self._discovered_countries if c.name == c_name), None)
            if not match:
                return
            city_cb["values"] = [ci.name for ci in match.cities]
            if match.cities:
                city_cb.current(0)
                _on_city_change()

        def _on_city_change(_event: Any = None) -> None:
            c_name = country_var.get()
            ci_name = city_var.get()
            res_listbox.delete(0, tk.END)
            current_residences.clear()
            country = next((c for c in self._discovered_countries if c.name == c_name), None)
            if not country:
                return
            city = next((ci for ci in country.cities if ci.name == ci_name), None)
            if not city:
                return
            for res in city.residences:
                current_residences.append(res)
                res_listbox.insert(tk.END, f"{res.name}  ({res.page_url})")

        country_cb.bind("<<ComboboxSelected>>", _on_country_change)
        city_cb.bind("<<ComboboxSelected>>", _on_city_change)

        def _resolve_selected() -> None:
            sel = res_listbox.curselection()
            if not sel:
                messagebox.showinfo("Select Residence", "Please select a residence first.", parent=dlg)
                return
            res = current_residences[sel[0]]
            status_var.set(f"Resolving portal link for {res.name}...")
            btn_resolve.config(state=tk.DISABLED)
            offscreen = bool(self.offscreen_var.get())  # Tk variables belong to this thread

            def _worker() -> None:
                try:
                    portal_url = resolve_residence_portal_url(res.page_url, offscreen=offscreen)
                except DiscoveryError as exc:
                    self.root.after(0, lambda err=str(exc): _after_resolve(None, err))
                    return
                self.root.after(0, lambda url=portal_url: _after_resolve(url, None))

            def _after_resolve(url: str | None, err: str | None) -> None:
                if not dlg.winfo_exists():
                    return
                btn_resolve.config(state=tk.NORMAL)
                if err:
                    status_var.set(f"Could not resolve portal URL: {err}")
                    return
                if url:
                    status_var.set(f"Found portal URL: {url}")
                    self._open_add_property_dialog(
                        prefill_name=f"{res.city} - {res.name}",
                        prefill_url=url,
                    )
                else:
                    status_var.set("No direct securerc.co.uk link found on that residence page.")
                    messagebox.showinfo(
                        "Manual Portal URL Needed",
                        f"'{res.name}' did not link directly to a RentCafe portal on its public page.\n\n"
                        + MANUAL_URL_GUIDE,
                        parent=dlg,
                    )

            self._start_chrome_thread(_worker)

        btn_bar = ttk.Frame(frame)
        btn_bar.pack(fill=tk.X)
        btn_resolve = ttk.Button(
            btn_bar, text="Resolve Portal URL & Add", command=_resolve_selected
        )
        btn_resolve.pack(side=tk.LEFT)
        ttk.Button(btn_bar, text="Close", command=dlg.destroy).pack(side=tk.RIGHT)

        offscreen = bool(self.offscreen_var.get())

        def _load_worker() -> None:
            try:
                countries = discover_locations(offscreen=offscreen)
                self.root.after(
                    0,
                    lambda c=countries: _populate_countries(c) if dlg.winfo_exists() else None,
                )
            except DiscoveryError as exc:
                self.root.after(
                    0,
                    lambda msg=str(exc): status_var.set(f"Live discovery failed: {msg}")
                    if dlg.winfo_exists()
                    else None,
                )

        if self._discovered_countries:
            _populate_countries(self._discovered_countries)
        else:
            self._start_chrome_thread(_load_worker)

    # ── Background Actions ────────────────────────────────────────────────────

    def _start_chrome_thread(self, target: Callable[[], None]) -> None:
        """Run *target* in the background and remember it, so closing can wait for its Chrome."""
        thread = threading.Thread(target=target, daemon=True)
        self._chrome_threads = [t for t in self._chrome_threads if t.is_alive()] + [thread]
        thread.start()

    def _test_telegram(self) -> None:
        token = self.token_var.get().strip()
        admin_id = self.admin_var.get().strip()
        if not token or not admin_id:
            messagebox.showwarning(
                "Missing Settings",
                "Enter both a Telegram Bot Token and Admin Chat ID first.",
            )
            return
        register_secrets(token)
        self.btn_test_tg.config(state=tk.DISABLED)
        logger.info("Sending Telegram test message...")

        def _worker() -> None:
            ok = TelegramClient(token).send_test_message(admin_id)
            self.root.after(0, lambda success=ok: _done(success))

        def _done(success: bool) -> None:
            self.btn_test_tg.config(state=tk.NORMAL)
            if success:
                logger.info("Telegram test message succeeded.")
                messagebox.showinfo("Telegram OK", "Test message sent successfully.")
            else:
                logger.error("Telegram test message failed.")
                messagebox.showerror(
                    "Telegram Failed",
                    "Could not send test message. Check your token and Admin Chat ID.",
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _run_one_check(self) -> None:
        try:
            cfg = self._build_config_from_ui()
        except ConfigError as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
            return
        if not cfg.properties:
            messagebox.showwarning("No Properties", "Add at least one Xior residence first.")
            return

        self.btn_check.config(state=tk.DISABLED)
        logger.info("Running one-off read-only check (%d residence(s))...", len(cfg.properties))

        def _worker() -> None:
            driver = None
            try:
                client = XiorPortalClient()
                driver = create_driver(offscreen=cfg.offscreen)
                has_creds = bool(cfg.email and cfg.password)
                for prop in cfg.properties:
                    res = client.check_property(
                        driver,
                        prop,
                        email=cfg.email,
                        password=cfg.password,
                        allow_login=has_creds,
                    )
                    if res.status == CheckStatus.ROOMS:
                        logger.info("[%s] Available: %d room(s).", prop.name, len(res.rooms))
                    elif res.status == CheckStatus.NO_ROOMS:
                        logger.info("[%s] Confirmed no rooms available.", prop.name)
                    else:
                        logger.warning(
                            "[%s] %s: %s",
                            prop.name,
                            res.status.value.upper(),
                            redact_text(res.message),
                        )
            except Exception as exc:
                logger.error("One-off check failed: %s", redact_text(str(exc)))
            finally:
                if driver is not None:
                    close_driver(driver)
                self.root.after(0, lambda: self.btn_check.config(state=tk.NORMAL))

        self._start_chrome_thread(_worker)

    def _start_monitor(self) -> None:
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        try:
            cfg = self._build_config_from_ui()
            monitor = XiorMonitor(cfg)
            monitor.validate_for_run()
        except ConfigError as exc:
            messagebox.showerror("Cannot Start Monitor", str(exc))
            return

        self._monitor = monitor
        self.btn_start.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self.status_badge.config(text="RUNNING", bg="#065f46", fg="#a7f3d0")

        def _runner() -> None:
            try:
                monitor.run()
            except Exception as exc:
                logger.error("Monitor exited with error: %s", redact_text(str(exc)))
            finally:
                self.root.after(0, self._on_monitor_stopped)

        self._start_chrome_thread(_runner)
        self._monitor_thread = self._chrome_threads[-1]

    def _stop_monitor(self) -> None:
        if self._monitor is not None:
            self._monitor.stop()
            self.btn_stop.config(state=tk.DISABLED)
            self.diag_var.set("Stopping Chrome cleanly...")

    def _on_monitor_stopped(self) -> None:
        self.btn_start.config(state=tk.NORMAL)
        self.btn_stop.config(state=tk.DISABLED)
        self.status_badge.config(text="STOPPED", bg="#312e81", fg="#c4b5fd")

    # ── Update check (public GitHub API, opens browser) ───────────────────────

    def _check_updates_silently(self) -> None:
        def _worker() -> None:
            result = check_for_updates()
            if result:
                ver, url = result
                self.root.after(0, lambda v=ver, u=url: self._prompt_open_release(v, u))

        threading.Thread(target=_worker, daemon=True).start()

    def _manual_update_check(self) -> None:
        def _worker() -> None:
            result = check_for_updates()
            self.root.after(0, lambda r=result: self._handle_manual_update_result(r))

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_manual_update_result(self, result: tuple[str, str] | None) -> None:
        if result is None:
            messagebox.showinfo(
                "Up to Date",
                f"You are running Xior Housing Bot v{__version__} (latest available).",
            )
            return
        ver, url = result
        self._prompt_open_release(ver, url)

    def _prompt_open_release(self, latest_version: str, release_url: str) -> None:
        if messagebox.askyesno(
            "Update Available",
            f"Xior Housing Bot v{latest_version} is available (you have v{__version__}).\n\n"
            "Open the GitHub Releases page in your browser?",
        ):
            open_release_page(release_url)

    # ── UI Polling & Tray ─────────────────────────────────────────────────────

    def _poll_ui(self) -> None:
        while True:
            try:
                line = self._log_queue.get_nowait()
            except queue.Empty:
                break
            self.log_text.config(state="normal")
            self.log_text.insert(tk.END, line + "\n")
            self.log_text.see(tk.END)
            self.log_text.config(state="disabled")

        if self._monitor is not None:
            info = self._monitor.get_last_status()
            if info:
                self.diag_var.set(
                    f"Last check {info.get('time', '')} [{info.get('property', '')}] "
                    f"→ {info.get('status', '')} ({info.get('rooms', 0)} rooms)"
                )

        self.root.after(300, self._poll_ui)

    def _setup_optional_tray(self) -> None:
        if sys.platform == "darwin":
            return  # macOS kills the process when a tray icon runs outside the main thread
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception:
            return
        try:
            img = Image.new("RGB", (64, 64), color=(17, 22, 42))
            draw = ImageDraw.Draw(img)
            draw.rounded_rectangle((10, 10, 54, 54), radius=10, fill=(124, 58, 237))
            menu = pystray.Menu(
                pystray.MenuItem("Show Xior Housing Bot", lambda: self.root.after(0, self.root.deiconify)),
                pystray.MenuItem("Quit", lambda: self.root.after(0, self._on_close)),
            )
            self._tray_icon = pystray.Icon("xiorbot", img, "Xior Housing Bot", menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception:
            self._tray_icon = None

    def _on_close(self) -> None:
        if self._monitor is not None:
            self._monitor.stop()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        self._tray_icon = None
        # Leaving at once would orphan Chrome and its logged-in profile, so let it close first
        self.root.withdraw()
        self._finish_close(time.monotonic() + CLOSE_TIMEOUT_SEC)

    def _finish_close(self, deadline: float) -> None:
        if any(t.is_alive() for t in self._chrome_threads) and time.monotonic() < deadline:
            self.root.after(200, self._finish_close, deadline)
            return
        logging.getLogger().removeHandler(self._queue_handler)
        self.root.destroy()

    # ── Demo Data (for screenshot capture only) ───────────────────────────────

    def _populate_demo_data(self) -> None:
        self.token_var.set("123456789:demo-token-masked")
        self.admin_var.set("123456789")
        self.email_var.set("student@example.com")
        self.password_var.set("unique-xior-password")
        self.interval_var.set("300")
        self.offscreen_var.set(True)
        self.snapshots_var.set(False)
        self._users = [UserConfig(id="987654321", name="Alex (Roommate)")]
        self._properties = [
            PropertyConfig(
                name="Eindhoven — Zernikestraat",
                url="https://zernikestraat-xiorstudenthousing.securerc.co.uk/onlineleasing/nlezerns-zernikestraat-1-9-eindhoven/guestlogin.aspx",
            ),
            PropertyConfig(
                name="Amsterdam — Example Residence",
                url="https://example-xiorstudenthousing.securerc.co.uk/onlineleasing/example-amsterdam/guestlogin.aspx",
            ),
        ]
        self._refresh_users_list()
        self._refresh_properties_list()
        self.btn_start.config(state=tk.DISABLED)
        self.btn_stop.config(state=tk.NORMAL)
        self.status_badge.config(text="RUNNING", bg="#065f46", fg="#a7f3d0")
        self.diag_var.set(
            "Last check 14:22:08 [Eindhoven — Zernikestraat] → ROOMS (1 rooms)"
        )
        demo_lines = [
            "14:17:02 [INFO] Starting Xior monitor (2 residence(s), interval=300s, offscreen=True).",
            "14:17:04 [INFO] Launching Chrome (off-screen=True, chrome_major=135)...",
            "14:17:06 [INFO] Chrome browser ready.",
            "14:17:06 [INFO] Checking [Eindhoven — Zernikestraat]...",
            "14:17:11 [INFO] [Eindhoven — Zernikestraat] Entering Xior account email...",
            "14:17:13 [INFO] [Eindhoven — Zernikestraat] Submitting Xior credentials...",
            "14:17:16 [INFO] [Eindhoven — Zernikestraat] Baseline recorded: 0 available room(s).",
            "14:17:19 [INFO] Checking [Amsterdam — Example Residence]...",
            "14:17:25 [INFO] [Amsterdam — Example Residence] Baseline recorded: 0 available room(s).",
            "14:22:08 [INFO] [Eindhoven — Zernikestraat] Availability changed (0 -> 1 room(s)); notifying 2 recipient(s).",
            "14:22:09 [INFO] [Eindhoven — Zernikestraat] Room #12.A.034 | 22 sqm | € 740,00 | from 1-10-2026",
        ]
        self.log_text.config(state="normal")
        self.log_text.insert(tk.END, "\n".join(demo_lines) + "\n")
        self.log_text.config(state="disabled")


def run_gui(*, config_path: Path | None = None, demo: bool = False) -> int:
    """Start the Tkinter mainloop."""
    root = tk.Tk()
    XiorBotGUI(root, config_path=config_path, demo=demo)
    root.mainloop()
    return 0
