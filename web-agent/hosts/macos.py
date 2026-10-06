"""MacHost — the macOS-only behaviours, lifted verbatim out of the engine.

Everything macOS shares with Linux lives in ``base.Host``; this file holds only
what is genuinely Apple-specific:

  * ``/usr/bin/memory_pressure`` + ``vm_stat``  — the authoritative kernel
    pressure signal (Activity Monitor's graph).  psutil's swap+free heuristic
    underestimates pressure on aggressive-compression macOS, which is why the
    binary is consulted first and the psutil path in ``base`` is the fallback.
  * ``pbcopy``    — the only dependency-free clipboard on any of the three OSes.
  * ``osascript`` — the Tier-4 OS file-dialog driver.
  * ``~/Library/Application Support`` — the app-data dir.
  * Retina DPR    — a Retina laptop reports LOGICAL pixels (1512x982 on M-series)
    but renders at 2x; DPR=1 under a macOS User-Agent is a fingerprint flag.
  * ``ps -ax -o pid=,command=`` — the no-psutil process-table fallback.  It is
    POSIX-only (there is no ``ps`` on Windows), which is why it lives on a host
    and not in browser_pool: it carried no ``os.name`` literal, so the
    closed-world grep would never have found it.

The bodies below are MOVES, not rewrites: ``_move_check.py`` asserts each one is
token-identical to the original at the recorded git ref.  Do not reformat them.
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

from .base import Host, _PSUTIL_AVAILABLE, psutil

logger = logging.getLogger(__name__)


# ── moved bodies ─────────────────────────────────────────────────────────────

def _run_probe(cmd: list) -> str:
    """Helper: run a shell probe, return stdout (or empty string on failure).

    Used only by macOS fast-paths (memory_pressure, sysctl, vm_stat). Every
    caller has a psutil fallback so Windows / Linux never hit this.
    """
    try:
        import subprocess
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=2,
        ).stdout
    except Exception:
        return ""


def _get_macos_pressure() -> "str | None":
    """Return 'normal' | 'warn' | 'critical' from /usr/bin/memory_pressure.

    macOS-only fast-path. Returns None on any failure (command missing, timeout,
    parse fail, non-Darwin platform) so callers fall back to psutil.
    """
    if sys.platform != "darwin":
        return None
    import subprocess
    import re as _re
    try:
        r = subprocess.run(
            ["/usr/bin/memory_pressure"],
            capture_output=True, text=True, timeout=2,
        )
        if r.returncode != 0:
            return None
        out = r.stdout.lower()
        # Honour explicit level keywords first (future-proof if Apple adds them)
        if "critical" in out:
            return "critical"
        if "warn" in out:
            return "warn"
        # Parse "system-wide memory free percentage: N%"
        m = _re.search(r"memory free percentage:\s*(\d+)%", out)
        if m:
            free_pct = int(m.group(1))
            if free_pct >= 20:
                return "normal"
            if free_pct >= 10:
                return "warn"
            return "critical"
        # If any percentage line exists, treat as normal (tool ran successfully)
        if "%" in out:
            return "normal"
        return None
    except (FileNotFoundError, subprocess.TimeoutExpired, Exception):
        return None


async def _copy_to_clipboard(text: str) -> None:
    """Copy `text` to the macOS clipboard via pbcopy (best-effort, non-blocking).
    Used to drop a completed download's filename on the clipboard for easy pasting."""
    if sys.platform != "darwin" or not text:
        return
    try:
        proc = await asyncio.create_subprocess_exec(
            "pbcopy", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await proc.communicate(text.encode("utf-8"))
    except Exception as e:
        logger.warning("clipboard copy failed: %s", e)


def _ps_ax_processes():
    """The no-psutil process-table fallback: `ps -ax -o pid=,command=`.

    POSIX-only. Pre-filters to Chrome MAIN processes exactly as it always has;
    Host.iter_chrome_processes() re-applies the same filter, which is idempotent.
    """
    import subprocess as _sp
    try:
        out = _sp.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return
    for line in out.splitlines():
        line = line.strip()
        if "--user-data-dir=" not in line or "--type=" in line:
            continue
        pid_s, _, cmd = line.partition(" ")
        try:
            yield int(pid_s), cmd.split(" ")
        except ValueError:
            continue


class MacHost(Host):
    """macOS. Everything not overridden here is base.Host — the shared POSIX code."""

    name = "macos"

    # ── system pressure ──────────────────────────────────────────────────────
    def memory_pressure(self, compressed_mb: int = 0) -> dict:
        """Memory pressure, macOS fast-path first.

        Consults /usr/bin/memory_pressure for the authoritative kernel-level
        reading (matches Activity Monitor's pressure graph) since psutil's
        swap+free heuristic underestimates pressure on aggressive-compression
        macOS, and reads vm_stat for the compressor-page figure that feeds the
        shared psutil thresholds.  Falls back to base.Host.memory_pressure
        (source=psutil) when the binary is missing or unparseable — which is
        also what happens on any non-Darwin box, so this method is safe to
        instantiate anywhere.

        Level vocabulary (UNCHANGED, and deliberately different from
        cpu_pressure's): "none" | "warn" | "critical".
        """
        swap_pct = 0
        free_mb = 0
        compressed_mb = 0  # only available on macOS via vm_stat

        # --- Always gather metrics via psutil first (works on every OS) ---
        if _PSUTIL_AVAILABLE:
            try:
                vm = psutil.virtual_memory()
                sm = psutil.swap_memory()
                free_mb = int(vm.available / (1024 * 1024))
                if sm.total > 0:
                    swap_pct = int((sm.used / sm.total) * 100)
            except Exception:
                pass

        # --- macOS: also probe vm_stat for compressor pages (heuristic input) ---
        if sys.platform == "darwin":
            import re
            try:
                vm_out = _run_probe(["vm_stat"])
                if vm_out:
                    page_size_m = re.search(r"page size of (\d+) bytes", vm_out)
                    page_size = int(page_size_m.group(1)) if page_size_m else 16384
                    comp_m = re.search(r"Pages used by compressor:\s+(\d+)", vm_out)
                    comp_pages = int(comp_m.group(1)) if comp_m else 0
                    compressed_mb = (comp_pages * page_size) // (1024 * 1024)
            except Exception:
                pass

        # --- Primary path: macOS authoritative pressure signal ---
        mac_pressure = _get_macos_pressure()
        if mac_pressure is not None:
            level_map = {"normal": "none", "warn": "warn", "critical": "critical"}
            level = level_map.get(mac_pressure, "none")
            detail = (
                f"source=macos_pressure pressure={mac_pressure} "
                f"swap {swap_pct}% used, {free_mb} MB free"
            )
            return {"level": level, "swap_pct": swap_pct, "free_mb": free_mb, "detail": detail}
        return Host.memory_pressure(self, compressed_mb=compressed_mb)

    # ── process table ────────────────────────────────────────────────────────
    def iter_processes(self):
        """psutil when present, else the POSIX `ps -ax` fallback."""
        if _PSUTIL_AVAILABLE:
            yield from Host.iter_processes(self)
            return
        yield from _ps_ax_processes()

    # ── desktop integration ──────────────────────────────────────────────────
    async def copy_to_clipboard(self, text: str) -> None:
        """pbcopy — the only OS here with a dependency-free clipboard."""
        return await _copy_to_clipboard(text)

    async def drive_file_open_dialog(self, file_path: str, wait_for_dialog_ms: int = 1200) -> dict:
        """Drive the macOS file-open dialog via osascript / System Events.

        Body moved verbatim out of stealth_browser.upload_file_os_dialog; the
        non-Darwin refusal it used to guard is now base.Host's implementation, so
        the tool's returned shape is identical on every OS.
        """
        import platform as _platform
        plat = _platform.system()
        if not os.path.exists(file_path):
            return {"success": False, "platform": plat, "error": f"file not found: {file_path}"}

        import subprocess

        await asyncio.sleep(wait_for_dialog_ms / 1000.0)

        apple_script = f'''
    tell application "System Events"
        keystroke "g" using {{command down, shift down}}
        delay 0.4
        keystroke "{file_path}"
        delay 0.4
        keystroke return
        delay 0.5
        keystroke return
    end tell
    '''
        try:
            result = subprocess.run(
                ["osascript", "-e", apple_script],
                capture_output=True, text=True, timeout=12
            )
            if result.returncode != 0:
                return {"success": False, "platform": plat, "error": f"osascript: {result.stderr[:300]}"}
            return {"success": True, "platform": plat, "error": None}
        except subprocess.TimeoutExpired:
            return {"success": False, "platform": plat, "error": "osascript timed out (12s)"}
        except Exception as e:
            return {"success": False, "platform": plat, "error": str(e)[:500]}

    # ── paths + display ──────────────────────────────────────────────────────
    def platform_data_dir(self, app_name: str) -> Path:
        """~/Library/Application Support/<app> — the macOS app-data convention."""
        return Path.home() / "Library" / "Application Support" / app_name

    def device_scale_factor(self, screen_w: int) -> float:
        """macOS Retina (logical width >=1440): DPR=2.0 — Retina laptops report
        logical pixels (e.g. 1512x982 on M-series) but render at 2x. Setting
        DPR=2 on the context matches what a real Mac user sees and avoids the
        'DPR=1 on macOS UA' fingerprint flag."""
        return 2.0 if screen_w >= 1440 else 1.0

    def bundled_browsers_root(self) -> Path:
        """~/Library/Caches/ms-playwright — Playwright's registry default on
        macOS (PLAYWRIGHT_BROWSERS_PATH still wins; see base.Host)."""
        override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        if override:
            return Path(override)
        return Path.home() / "Library" / "Caches" / "ms-playwright"

    def _browser_candidates(self, channel: str) -> list:
        """macOS app-bundle paths. Chrome is signed and TCC-trusted for
        camera/mic; the bundled Chromium is unsigned and is not."""
        home = str(Path.home())
        table = {
            "chrome": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                       home + "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
            "chrome-beta": ["/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta"],
            "chromium": ["/Applications/Chromium.app/Contents/MacOS/Chromium"],
            "msedge": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
        }
        return table.get((channel or "chrome").strip().lower(), [])
