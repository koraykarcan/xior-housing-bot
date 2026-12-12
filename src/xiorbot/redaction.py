"""Secret redaction utilities and logging filter.

Ensures Telegram bot tokens and Xior passwords never leak into logs,
exception summaries, GUI log panes, debug snapshots, or admin alerts.
"""

from __future__ import annotations

import html
import json
import logging
import re
import threading
from urllib.parse import quote, quote_plus

REDACTED = "[REDACTED]"

# Matches standard Telegram bot tokens: <bot_id>:<secret>
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{6,15}(?::|%3[Aa])[A-Za-z0-9_-]{20,}")
_TELEGRAM_URL_RE = re.compile(r"(https?://api\.telegram\.org/bot)([^/\s]+)")


class SecretRedactor:
    """Thread-safe registry of secret values to scrub from text and log records."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secrets: set[str] = set()

    def register(self, *secrets: str | None) -> None:
        """Register one or more secret strings for redaction."""
        with self._lock:
            for secret in secrets:
                if secret and len(secret) >= 3:
                    self._secrets.add(secret)
                    # The same secret as it looks in URLs, form bodies, JSON, tracebacks and HTML
                    self._secrets.update(
                        {
                            quote(secret, safe=""),
                            quote(secret, safe="").replace("%3A", "%3a"),
                            quote_plus(secret),
                            json.dumps(secret)[1:-1],
                            repr(secret)[1:-1],
                            html.escape(secret, quote=True),
                            html.escape(secret, quote=False),
                        }
                    )
                    bot_id, _, tail = secret.partition(":")
                    if bot_id.isdigit() and len(tail) >= 20:
                        self._secrets.add(tail)

    def clear(self) -> None:
        """Remove all registered secrets (primarily for test isolation)."""
        with self._lock:
            self._secrets.clear()

    def redact(self, text: str) -> str:
        """Return *text* with all registered secrets and Telegram tokens scrubbed."""
        if not text:
            return text

        result = _TELEGRAM_URL_RE.sub(rf"\1{REDACTED}", text)
        result = _TELEGRAM_TOKEN_RE.sub(REDACTED, result)

        with self._lock:
            ordered = sorted(self._secrets, key=len, reverse=True)

        for secret in ordered:
            if secret in result:
                result = result.replace(secret, REDACTED)

        return result


_GLOBAL_REDACTOR = SecretRedactor()


def register_secrets(*secrets: str | None) -> None:
    """Register secret strings in the process-wide redactor."""
    _GLOBAL_REDACTOR.register(*secrets)


def clear_secrets() -> None:
    """Clear the process-wide redactor (for tests)."""
    _GLOBAL_REDACTOR.clear()


def redact_text(text: str) -> str:
    """Scrub all registered secrets and Telegram token patterns from *text*."""
    return _GLOBAL_REDACTOR.redact(text)


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs secrets from formatted log messages and tracebacks."""

    def __init__(self, redactor: SecretRedactor | None = None) -> None:
        super().__init__()
        self._redactor = redactor or _GLOBAL_REDACTOR

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = self._redactor.redact(rendered)
            record.msg = scrubbed
            record.args = ()
            if record.exc_text:
                record.exc_text = self._redactor.redact(record.exc_text)
            if record.exc_info and record.exc_info[1] is not None:
                # Render and scrub exception text so formatters don't emit raw secrets
                formatter = logging.Formatter()
                record.exc_text = self._redactor.redact(
                    formatter.formatException(record.exc_info)
                )
                record.exc_info = None
        except Exception:
            pass
        return True


def install_redacting_filter(
    logger: logging.Logger | None = None,
    redactor: SecretRedactor | None = None,
) -> RedactingFilter:
    """Attach a RedactingFilter to *logger* (defaults to root logger) and its handlers."""
    target = logger or logging.getLogger()
    filt = RedactingFilter(redactor=redactor)
    if not any(isinstance(f, RedactingFilter) for f in target.filters):
        target.addFilter(filt)
    for handler in target.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(filt)
    return filt
