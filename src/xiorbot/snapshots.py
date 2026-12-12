"""Opt-in 7-day debug snapshots stored with 0600 permissions and scrubbed of personal data."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from xiorbot.config import default_data_dir
from xiorbot.parser import strip_input_values
from xiorbot.redaction import redact_text
from xiorbot.state import Room

logger = logging.getLogger("xiorbot.snapshots")

RETENTION_SECONDS = 7 * 24 * 60 * 60  # 7 days
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}(?:@|&#64;|%40)[A-Za-z0-9.-]{1,253}")


def snapshots_dir(data_dir: Path | None = None) -> Path:
    """Return the snapshots directory inside the per-user data directory."""
    base = data_dir or default_data_dir()
    return base / "snapshots"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path, stat.S_IRWXU)
        except OSError:
            pass


def _write_private_text(path: Path, text: str) -> None:
    _ensure_private_dir(path.parent)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")  # created with mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp_name, path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _scrub(text: str) -> str:
    return _EMAIL_RE.sub("[EMAIL]", redact_text(text))


def cleanup_old_snapshots(
    data_dir: Path | None = None,
    *,
    max_age_seconds: int = RETENTION_SECONDS,
    now: float | None = None,
) -> int:
    """Remove snapshot files older than *max_age_seconds* (default: 7 days)."""
    directory = snapshots_dir(data_dir)
    if not directory.exists():
        return 0

    current_time = time.time() if now is None else now
    cutoff = current_time - max_age_seconds
    removed = 0

    try:
        for entry in directory.iterdir():
            if not entry.is_file():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except OSError as exc:
                logger.debug("Could not remove old snapshot %s: %s", entry.name, exc)
    except OSError as exc:
        logger.warning("Snapshot cleanup error: %s", exc)

    if removed:
        logger.info("Cleaned up %d debug snapshot file(s) older than 7 days.", removed)
    return removed


def _safe_slug(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_")
    return slug[:40] or "property"


def save_snapshot(
    *,
    enabled: bool,
    property_name: str,
    status: str,
    html_content: str = "",
    rooms: list[Room] | None = None,
    url: str = "",
    error: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Path]:
    """Save an opt-in debug snapshot with input values stripped and secrets redacted.

    Does nothing and returns ``{}`` unless ``enabled=True``.
    All created files are written with POSIX mode ``0600`` and snapshots older
    than 7 days are automatically pruned.
    """
    if not enabled:
        return {}

    directory = snapshots_dir(data_dir)
    _ensure_private_dir(directory)

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    prefix = f"{timestamp}_{_safe_slug(property_name)}_{_safe_slug(status)}"
    created: dict[str, Path] = {}

    if html_content:
        cleaned_html = _scrub(strip_input_values(html_content))
        html_path = directory / f"{prefix}.html"
        try:
            _write_private_text(html_path, cleaned_html)
            created["html"] = html_path
        except OSError as exc:
            logger.warning("Failed to write HTML debug snapshot: %s", exc)

    meta = {
        "timestamp": datetime.now().isoformat(),
        "property_name": property_name,
        "status": status,
        "url": _scrub(url.partition("?")[0]),
        "rooms_count": len(rooms) if rooms is not None else 0,
        "rooms": [r.to_dict() for r in (rooms or [])],
        "error": _scrub(error) if error else None,
        "files": {k: v.name for k, v in created.items()},
    }
    meta_path = directory / f"{prefix}_meta.json"
    try:
        _write_private_text(meta_path, json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
        created["meta"] = meta_path
    except OSError as exc:
        logger.warning("Failed to write metadata debug snapshot: %s", exc)

    cleanup_old_snapshots(data_dir)
    return created


def open_snapshot_folder(data_dir: Path | None = None) -> Path:
    """Open the snapshots directory in the OS file manager."""
    directory = snapshots_dir(data_dir)
    _ensure_private_dir(directory)
    try:
        if sys.platform == "win32":
            os.startfile(str(directory))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(directory)])
        else:
            subprocess.Popen(["xdg-open", str(directory)])
    except OSError as exc:
        logger.error("Could not open snapshot folder %s: %s", directory, exc)
    return directory
