"""Locate a real (vendor) Google Chrome binary — the standalone EnterWeb resolver.

The packaged EnterJobs app ships its own ``browser_setup.real_chrome_path``; EnterWeb does not, so
browser_pool falls back to this module. It only LOOKS (known per-OS install paths, then PATH); it
never installs or launches anything.

Order:
  1. ``STEALTH_CHROME_PATH`` env var (explicit override; must exist).
  2. Known install locations for the OS.
  3. PATH lookup (Linux: google-chrome[-stable|-beta], chromium, chromium-browser).

The PATH rung is what makes the Raspberry Pi / arm64-Linux setup work: Google Chrome has no
Linux-arm64 build, so ``platform/pi/bin/google-chrome`` is a shim that execs the distro Chromium,
and putting that shim first on PATH lets the normal "real Chrome" launch path find it.
"""
import os
import platform
import shutil
from pathlib import Path

_CHROME_PATHS = {
    "Darwin": [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
        str(Path.home() / "Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta"),
    ],
    "Windows": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path(os.getenv("LOCALAPPDATA", "")) / r"Google\Chrome\Application\chrome.exe"),
    ],
    "Linux": [
        "/opt/google/chrome/chrome",
    ],
}
_LINUX_CHROME_BINS = ("google-chrome", "google-chrome-stable", "google-chrome-beta",
                      "chromium", "chromium-browser")


def real_chrome_path() -> "str | None":
    """Path to a real Chrome/Chromium executable, or None. Never raises."""
    try:
        override = os.getenv("STEALTH_CHROME_PATH", "").strip()
        if override and Path(override).exists():
            return override
        osname = platform.system()
        if osname == "Linux":
            # PATH first on Linux so a user-provided shim (e.g. the Pi's google-chrome) wins over
            # anything else installed system-wide.
            for b in _LINUX_CHROME_BINS:
                found = shutil.which(b)
                if found:
                    return found
        for p in _CHROME_PATHS.get(osname, []):
            if p and Path(p).exists():
                return p
        if osname == "Darwin":
            return shutil.which("google-chrome")
        if osname == "Windows":
            return shutil.which("chrome") or shutil.which("chrome.exe")
    except Exception:
        return None
    return None
