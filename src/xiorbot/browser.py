"""Chrome browser lifecycle management via undetected-chromedriver.

Handles cross-platform Chrome version detection, Apple Silicon chromedriver
compatibility, visible or off-screen window mode, and orphan-free process
teardown when stopping.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from xiorbot import ensure_distutils_shim

logger = logging.getLogger("xiorbot.browser")

DEFAULT_PAGE_LOAD_TIMEOUT = 25

_UC_PATCHED = False
_LAUNCH_LOCK = threading.Lock()


def detect_chrome_major_version() -> int | None:
    """Best-effort detection of the locally installed Google Chrome major version."""
    candidates: list[list[str]] = []
    if sys.platform == "darwin":
        candidates.append(
            ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "--version"]
        )
        candidates.append(
            [
                os.path.expanduser(
                    "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
                ),
                "--version",
            ]
        )
    elif sys.platform == "win32":
        for root in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if root:
                exe = os.path.join(root, "Google", "Chrome", "Application", "chrome.exe")
                if os.path.exists(exe):
                    # PowerShell FileVersion avoids spawning a Chrome window on Windows
                    candidates.append(
                        [
                            "powershell",
                            "-NoProfile",
                            "-Command",
                            # A quote in the Windows user name must not end the string early
                            "(Get-Item -LiteralPath '{}').VersionInfo.ProductVersion".format(
                                exe.replace("'", "''")
                            ),
                        ]
                    )
    else:
        for binary in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            candidates.append([binary, "--version"])

    for cmd in candidates:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            output = (proc.stdout or "") + " " + (proc.stderr or "")
            match = re.search(r"(\d+)\.\d+\.\d+\.\d+", output)
            if match:
                return int(match.group(1))
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _prepare_uc() -> Any:
    """Import and patch undetected_chromedriver for Python 3.12+ and macOS arm64."""
    global _UC_PATCHED
    ensure_distutils_shim()

    import undetected_chromedriver as uc
    import undetected_chromedriver.patcher as uc_patcher

    if not _UC_PATCHED:
        # Neutralize __del__ so interpreter shutdown never throws handle errors
        try:
            uc.Chrome.__del__ = lambda self: None  # type: ignore[method-assign]
        except Exception:
            pass

        # Fix undetected-chromedriver 3.5.5 selecting mac-x64 on Apple Silicon
        orig_set_platform = uc_patcher.Patcher._set_platform_name

        def _patched_set_platform(self: Any) -> None:
            orig_set_platform(self)
            if (
                self.platform.endswith("darwin")
                and not self.is_old_chromedriver
                and platform.machine() == "arm64"
            ):
                self.platform_name = "mac-arm64"

        uc_patcher.Patcher._set_platform_name = _patched_set_platform  # type: ignore[method-assign]

        # Re-sign patched Mach-O binary on Apple Silicon so macOS doesn't SIGKILL it
        orig_patch_exe = uc_patcher.Patcher.patch_exe

        def _patched_patch_exe(self: Any) -> Any:
            res = orig_patch_exe(self)
            if (
                sys.platform == "darwin"
                and platform.machine() == "arm64"
                and os.path.exists(self.executable_path)
            ):
                subprocess.run(
                    ["codesign", "--force", "--sign", "-", self.executable_path],
                    check=False,
                    capture_output=True,
                    timeout=10,
                )
            return res

        uc_patcher.Patcher.patch_exe = _patched_patch_exe  # type: ignore[method-assign]
        _UC_PATCHED = True

    # On Apple Silicon, clear any stale x86_64 cached chromedriver binary
    if sys.platform == "darwin" and platform.machine() == "arm64":
        cached = os.path.join(uc_patcher.Patcher.data_path, "undetected_chromedriver")
        if os.path.exists(cached):
            try:
                info = subprocess.run(
                    ["file", cached],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                ).stdout
                if "x86_64" in info and "arm64" not in info:
                    os.remove(cached)
                    logger.info("Removed stale x86_64 chromedriver cache for arm64 Mac.")
                else:
                    subprocess.run(
                        ["codesign", "--force", "--sign", "-", cached],
                        check=False,
                        capture_output=True,
                        timeout=10,
                    )
            except OSError:
                pass

    return uc


def create_driver(
    *,
    offscreen: bool = True,
    page_load_timeout: int = DEFAULT_PAGE_LOAD_TIMEOUT,
) -> Any:
    """Launch Google Chrome via undetected-chromedriver.

    When *offscreen* is True, Chrome runs as a full graphical window positioned
    off-screen so RentCafe / Cloudflare pages render normally without popping
    over the desktop. Set *offscreen* to False for a visible browser window.
    """
    uc = _prepare_uc()
    version_main = detect_chrome_major_version()
    logger.info(
        "Launching Chrome (off-screen=%s, chrome_major=%s)...",
        offscreen,
        version_main or "auto",
    )

    # Keep the Chrome sandbox on: the browser loads remote pages. Chrome refuses to start
    # sandboxed only when run as root on Linux.
    no_sandbox = hasattr(os, "geteuid") and os.geteuid() == 0

    class _Options(uc.ChromeOptions):  # type: ignore[misc, name-defined]
        def add_argument(self, argument: str) -> None:
            # undetected-chromedriver adds this one itself, even with no_sandbox=False
            if argument != "--no-sandbox" or no_sandbox:
                super().add_argument(argument)

    def _build_options(*, minimal: bool = False) -> Any:
        opts = _Options()
        if offscreen:
            opts.add_argument("--window-position=-32000,-32000")
        if not minimal:
            opts.add_argument("--window-size=1366,900")
            opts.add_argument("--disable-gpu")
            opts.add_argument("--disable-dev-shm-usage")
        try:
            opts.set_capability("unhandledPromptBehavior", "dismiss")
        except Exception:
            pass
        return opts

    def _launch(options: Any) -> Any:
        kwargs: dict[str, Any] = {"use_subprocess": True, "no_sandbox": no_sandbox}
        if version_main is not None:
            kwargs["version_main"] = version_main
        # Created in two steps so that Chrome can still be closed when the start fails halfway
        driver = uc.Chrome.__new__(uc.Chrome)
        try:
            driver.__init__(options=options, **kwargs)
        except Exception:
            _terminate_pid(vars(driver).get("browser_pid") or 0)
            raise
        return driver

    # All launches share one chromedriver file, so two must not prepare it at the same time
    with _LAUNCH_LOCK:
        try:
            driver = _launch(_build_options())
        except Exception as exc:
            logger.warning("Primary Chrome launch failed (%s); retrying with minimal options.", exc)
            driver = _launch(_build_options(minimal=True))

    driver.set_page_load_timeout(page_load_timeout)
    logger.info("Chrome browser ready.")
    return driver


def driver_is_alive(driver: Any) -> bool:
    """Return False when Chrome crashed or its window was closed."""
    try:
        return bool(driver.current_url is not None)
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout
            return str(pid) in out
        except OSError:
            return False
    try:
        # Collect the process if it is our own child that already exited (a "zombie")
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid(pid: int) -> None:
    if pid <= 0 or not _pid_alive(pid):
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except OSError:
            pass
        return

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return

    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.1)

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def close_driver(driver: Any) -> None:
    """Close Chrome and guarantee no orphan browser or chromedriver processes remain."""
    if driver is None:
        return

    pids: list[int] = []
    browser_pid = getattr(driver, "browser_pid", None)
    if isinstance(browser_pid, int) and browser_pid > 0:
        pids.append(browser_pid)

    service = getattr(driver, "service", None)
    proc = getattr(service, "process", None) if service is not None else None
    service_pid = getattr(proc, "pid", None) if proc is not None else None
    if isinstance(service_pid, int) and service_pid > 0:
        pids.append(service_pid)

    try:
        driver.quit()
    except Exception as exc:
        logger.debug("driver.quit() raised during shutdown: %s", exc)

    # Ensure service subprocess is reaped cleanly
    if proc is not None:
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # Verify both browser and service PIDs exited; terminate any straggler
    for pid in dict.fromkeys(pids):
        if _pid_alive(pid):
            logger.debug("Terminating leftover browser process PID %d.", pid)
            _terminate_pid(pid)
