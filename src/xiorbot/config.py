"""Configuration loading, validation, URL normalization, and atomic persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from platformdirs import user_config_dir, user_data_dir

from xiorbot.redaction import register_secrets

APP_NAME = "xiorbot"
MIN_CHECK_INTERVAL = 120
DEFAULT_CHECK_INTERVAL = 300
ALLOWED_PORTAL_DOMAIN = "securerc.co.uk"

ENV_TELEGRAM_TOKEN = "XIORBOT_TELEGRAM_TOKEN"
ENV_ADMIN_CHAT_ID = "XIORBOT_ADMIN_CHAT_ID"
ENV_EMAIL = "XIORBOT_EMAIL"
ENV_PASSWORD = "XIORBOT_PASSWORD"

_TRACKING_PARAM_PREFIXES = ("_ytrack", "utm_")
_TRACKING_PARAM_EXACT = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid"})


class ConfigError(ValueError):
    """Raised when configuration values or portal URLs are invalid."""


@dataclass(frozen=True)
class PropertyConfig:
    """A single Xior residence portal to monitor."""

    name: str
    url: str


@dataclass(frozen=True)
class UserConfig:
    """An authorized Telegram recipient."""

    id: str
    name: str = ""


@dataclass
class AppConfig:
    """Runtime configuration for xiorbot."""

    telegram_token: str = ""
    admin_chat_id: str = ""
    users: list[UserConfig] = field(default_factory=list)
    email: str = ""
    password: str = ""
    properties: list[PropertyConfig] = field(default_factory=list)
    check_interval: int = DEFAULT_CHECK_INTERVAL
    offscreen: bool = True
    debug_snapshots: bool = False
    # Tracks which secret/env fields came from environment variables (never saved back to disk)
    env_overrides: set[str] = field(default_factory=set, repr=False)

    def recipient_ids(self) -> list[str]:
        """Return deduplicated list of Telegram chat IDs (admin first, then users)."""
        ids: list[str] = []
        if self.admin_chat_id.strip():
            ids.append(self.admin_chat_id.strip())
        for user in self.users:
            uid = user.id.strip()
            if uid and uid not in ids:
                ids.append(uid)
        return ids


def default_config_dir() -> Path:
    """Return the per-user OS config directory for xiorbot."""
    return Path(user_config_dir(APP_NAME))


def default_data_dir() -> Path:
    """Return the per-user OS data directory for xiorbot."""
    return Path(user_data_dir(APP_NAME))


def default_config_path() -> Path:
    """Return the default config.json path."""
    return default_config_dir() / "config.json"


_HOSTNAME_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


def is_plain_web_address(url: str) -> bool:
    r"""Reject addresses that Python and Chrome could read differently.

    ``https://other.example\.securerc.co.uk/`` ends in an allowed domain for Python, while a
    browser turns the backslash into a slash and opens ``other.example``.
    """
    if "\\" in url or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").rstrip(".")
    return "@" not in parts.netloc and _HOSTNAME_RE.fullmatch(host) is not None


def _host_matches_allowed(
    hostname: str,
    scheme: str,
    *,
    _allowed_hosts: tuple[str, ...] | None = None,
) -> bool:
    """Return True if *hostname* and *scheme* are permitted for a Xior portal."""
    host = hostname.lower().rstrip(".")
    if not host:
        return False

    if _allowed_hosts is not None:
        # Test-only injectable allowed hosts (never exposed via config or CLI)
        allowed_lower = tuple(h.lower().rstrip(".") for h in _allowed_hosts)
        if scheme not in ("http", "https"):
            return False
        return host in allowed_lower

    if scheme != "https":
        return False
    return host == ALLOWED_PORTAL_DOMAIN or host.endswith(f".{ALLOWED_PORTAL_DOMAIN}")


def is_allowed_portal_host(
    url: str,
    *,
    _allowed_hosts: tuple[str, ...] | None = None,
) -> bool:
    """Verify that *url* uses an allowed scheme and host (safe for credentials & links)."""
    if not url or not isinstance(url, str) or not is_plain_web_address(url.strip()):
        return False
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.username or parts.password:
        return False
    if not parts.hostname:
        return False
    return _host_matches_allowed(
        parts.hostname,
        parts.scheme.lower(),
        _allowed_hosts=_allowed_hosts,
    )


def validate_and_normalize_portal_url(
    url: str,
    *,
    _allowed_hosts: tuple[str, ...] | None = None,
) -> str:
    """Validate a Xior RentCafe portal URL and strip tracking query parameters.

    Production rules:
      - Scheme must be ``https``.
      - Host must be ``securerc.co.uk`` or a subdomain of ``.securerc.co.uk``.
      - Embedded userinfo (``user:pass@host``) is rejected.
      - Tracking query parameters (e.g. ``_yTrack*``, ``utm_*``) and fragments are stripped.
    """
    if not isinstance(url, str) or not url.strip():
        raise ConfigError("Portal URL cannot be empty.")

    raw = url.strip()
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid URL: {exc}") from exc

    scheme = parts.scheme.lower()
    if parts.username or parts.password:
        raise ConfigError("Portal URL must not contain embedded credentials.")

    if not parts.hostname:
        raise ConfigError("Portal URL must include a valid hostname.")

    if not is_plain_web_address(raw):
        raise ConfigError("Portal URL contains characters that are not allowed.")

    if not _host_matches_allowed(parts.hostname, scheme, _allowed_hosts=_allowed_hosts):
        if _allowed_hosts is None:
            raise ConfigError(
                f"Portal URL must use https:// on {ALLOWED_PORTAL_DOMAIN} or a subdomain of it "
                f"(got {parts.scheme}://{parts.hostname})."
            )
        raise ConfigError(f"Portal host {parts.hostname!r} is not allowed.")

    host_lower = parts.hostname.lower().rstrip(".")
    netloc = host_lower
    if parts.port is not None:
        default_port = 443 if scheme == "https" else 80
        if parts.port != default_port:
            netloc = f"{host_lower}:{parts.port}"

    filtered_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not _is_tracking_param(k)
    ]
    clean_query = urlencode(filtered_params, doseq=True)
    clean_path = parts.path or "/"

    return urlunsplit((scheme, netloc, clean_path, clean_query, ""))


def _is_tracking_param(name: str) -> bool:
    low = name.lower()
    if low in _TRACKING_PARAM_EXACT:
        return True
    return any(low.startswith(prefix) for prefix in _TRACKING_PARAM_PREFIXES)


def property_key(normalized_url: str) -> str:
    """Return a stable, filesystem-safe hash key derived from the normalized property URL."""
    return hashlib.sha256(normalized_url.encode("utf-8")).hexdigest()[:24]


def _set_private_permissions(path: Path, is_dir: bool = False) -> None:
    """Apply restrictive POSIX permissions (0600 files, 0700 dirs)."""
    if os.name != "posix":
        return
    try:
        mode = stat.S_IRWXU if is_dir else (stat.S_IRUSR | stat.S_IWUSR)
        os.chmod(path, mode)
    except OSError:
        pass


def atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write *payload* as UTF-8 JSON with mode 0600 on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _set_private_permissions(path.parent, is_dir=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _set_private_permissions(path, is_dir=False)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_properties(raw_props: Any) -> list[PropertyConfig]:
    if raw_props is None:
        return []
    if not isinstance(raw_props, list):
        raise ConfigError("'properties' must be a list of {name, url} objects.")

    result: list[PropertyConfig] = []
    seen_urls: set[str] = set()
    for idx, entry in enumerate(raw_props):
        if not isinstance(entry, dict):
            raise ConfigError(f"properties[{idx}] must be an object with 'name' and 'url'.")
        name = str(entry.get("name", "")).strip()
        url = str(entry.get("url", "")).strip()
        if not name:
            raise ConfigError(f"properties[{idx}] is missing a non-empty 'name'.")
        normalized = validate_and_normalize_portal_url(url)
        if normalized in seen_urls:
            raise ConfigError(f"Duplicate property URL in config: {normalized}")
        seen_urls.add(normalized)
        result.append(PropertyConfig(name=name, url=normalized))
    return result


def _parse_users(raw_users: Any) -> list[UserConfig]:
    if raw_users is None:
        return []
    if not isinstance(raw_users, list):
        raise ConfigError("'users' must be a list.")

    users: list[UserConfig] = []
    seen: set[str] = set()
    for entry in raw_users:
        if isinstance(entry, dict):
            uid = str(entry.get("id", "")).strip()
            name = str(entry.get("name", "")).strip()
        else:
            uid = str(entry).strip()
            name = ""
        if uid and uid not in seen:
            seen.add(uid)
            users.append(UserConfig(id=uid, name=name))
    return users


def validate_interval(value: Any) -> int:
    """Validate and return the polling interval in seconds (minimum 120s)."""
    try:
        interval = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError("check_interval must be an integer (seconds).") from exc
    if interval < MIN_CHECK_INTERVAL:
        raise ConfigError(
            f"check_interval must be at least {MIN_CHECK_INTERVAL} seconds (got {interval})."
        )
    return interval


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load configuration from disk and apply environment variable overrides.

    Environment variables (``XIORBOT_TELEGRAM_TOKEN``, ``XIORBOT_ADMIN_CHAT_ID``,
    ``XIORBOT_EMAIL``, ``XIORBOT_PASSWORD``) override file values and are tracked
    so ``save_config`` never writes them back to disk.
    """
    path = config_path or default_config_path()
    raw: dict[str, Any] = {}

    if path.exists():
        try:
            text = path.read_text(encoding="utf-8")
            parsed = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON in {path}: {exc.msg} (line {exc.lineno})") from exc
        except OSError as exc:
            raise ConfigError(f"Could not read config file {path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ConfigError(f"Config file {path} must contain a JSON object.")
        raw = parsed

    interval = validate_interval(raw.get("check_interval", DEFAULT_CHECK_INTERVAL))
    properties = _parse_properties(raw.get("properties", []))
    users = _parse_users(raw.get("users", []))

    cfg = AppConfig(
        telegram_token=str(raw.get("telegram_token", "") or "").strip(),
        admin_chat_id=str(raw.get("admin_chat_id", "") or "").strip(),
        users=users,
        email=str(raw.get("email", "") or "").strip(),
        password=str(raw.get("password", "") or ""),
        properties=properties,
        check_interval=interval,
        offscreen=bool(raw.get("offscreen", True)),
        debug_snapshots=bool(raw.get("debug_snapshots", False)),
    )

    # Apply environment overrides (never written back to disk)
    env_map = (
        ("telegram_token", ENV_TELEGRAM_TOKEN),
        ("admin_chat_id", ENV_ADMIN_CHAT_ID),
        ("email", ENV_EMAIL),
        ("password", ENV_PASSWORD),
    )
    for attr, env_key in env_map:
        env_val = os.environ.get(env_key)
        if env_val is not None and env_val != "":
            setattr(cfg, attr, env_val.strip() if attr != "password" else env_val)
            cfg.env_overrides.add(attr)

    register_secrets(cfg.telegram_token, cfg.password)
    return cfg


def save_config(cfg: AppConfig, config_path: Path | None = None) -> Path:
    """Validate and atomically save *cfg* to disk (mode 0600 on POSIX).

    Any field currently overridden by an environment variable is preserved from
    the existing file on disk (or written as empty string) rather than persisting
    the environment variable's value.
    """
    path = config_path or default_config_path()

    validate_interval(cfg.check_interval)
    normalized_props: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for prop in cfg.properties:
        name = prop.name.strip()
        if not name:
            raise ConfigError("Property name cannot be empty.")
        norm_url = validate_and_normalize_portal_url(prop.url)
        if norm_url in seen_urls:
            raise ConfigError(f"Duplicate property URL: {norm_url}")
        seen_urls.add(norm_url)
        normalized_props.append({"name": name, "url": norm_url})

    existing_raw: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_raw = loaded
        except Exception:
            existing_raw = {}

    def _disk_value(attr: str, current_val: str) -> str:
        if attr in cfg.env_overrides:
            return str(existing_raw.get(attr, "") or "")
        return current_val

    payload = {
        "telegram_token": _disk_value("telegram_token", cfg.telegram_token),
        "admin_chat_id": _disk_value("admin_chat_id", cfg.admin_chat_id),
        "users": [{"id": u.id.strip(), "name": u.name.strip()} for u in cfg.users if u.id.strip()],
        "email": _disk_value("email", cfg.email),
        "password": _disk_value("password", cfg.password),
        "properties": normalized_props,
        "check_interval": int(cfg.check_interval),
        "offscreen": bool(cfg.offscreen),
        "debug_snapshots": bool(cfg.debug_snapshots),
    }

    atomic_write_json(path, payload)
    register_secrets(cfg.telegram_token, cfg.password)
    return path
