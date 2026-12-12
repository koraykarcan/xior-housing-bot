# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building standalone xiorbot binaries."""

from __future__ import annotations

import sys

a = Analysis(
    ["src/xiorbot/__main__.py"],
    pathex=["src"],
    binaries=[],
    datas=[],
    hiddenimports=[
        "xiorbot",
        "xiorbot.cli",
        "xiorbot.config",
        "xiorbot.state",
        "xiorbot.parser",
        "xiorbot.snapshots",
        "xiorbot.redaction",
        "xiorbot.telegram",
        "xiorbot.browser",
        "xiorbot.source",
        "xiorbot.discovery",
        "xiorbot.monitor",
        "xiorbot.updater",
        "xiorbot.gui",
        "bs4",
        "requests",
        "platformdirs",
        "selenium",
        "selenium.webdriver",
        "selenium.webdriver.common.by",
        "selenium.webdriver.support.ui",
        "undetected_chromedriver",
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "pystray",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="xiorbot",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
