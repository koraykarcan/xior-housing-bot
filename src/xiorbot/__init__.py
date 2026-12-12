"""Xior Housing Bot — monitor Xior Student Housing availability via Chrome and Telegram."""

from __future__ import annotations

import re
import sys
import types

__version__ = "0.9.0b1"


class _LooseVersion:
    """The small part of ``distutils.version.LooseVersion`` that undetected-chromedriver uses."""

    def __init__(self, vstring: str) -> None:
        self.vstring = vstring
        self.version = [
            int(part) if part.isdigit() else part
            for part in re.split(r"(\d+|[a-z]+|\.)", vstring)
            if part and part != "."
        ]

    def __str__(self) -> str:
        return self.vstring


def ensure_distutils_shim() -> None:
    """Provide ``distutils.version`` on Python 3.12+, where the standard library dropped it."""
    try:
        import distutils.version  # noqa: F401
    except ImportError:
        package = types.ModuleType("distutils")
        version = types.ModuleType("distutils.version")
        version.LooseVersion = _LooseVersion  # type: ignore[attr-defined]
        package.version = version  # type: ignore[attr-defined]
        sys.modules["distutils"] = package
        sys.modules["distutils.version"] = version
