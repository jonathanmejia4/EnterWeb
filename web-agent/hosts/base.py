"""Host layer — every OS difference this engine has, behind ONE interface.

WHY THIS EXISTS
---------------
Before this package the engine branched on ``os.name`` / ``sys.platform`` in nine
different places across four files, so "does this run on Windows?" could only be
answered by reading all four.  A ``Host`` answers it once: ``hosts.resolve()``
returns the object for this box and every caller talks to that object.  Adding a
third OS is one file (see ``linux.py``), never a new branch in engine code.

WHAT LIVES WHERE
----------------
* ``base.Host``  — the POSIX / default behaviour.  This is the code that ran on
  macOS and Linux *before* commit ee5f068 (the Windows-compatibility patch), plus
  the parts ee5f068 deliberately made unconditional on every OS (the locked-file
  tolerant profile copy, the ``Network/Cookies`` jar candidates, the ``lockfile``
  entry in the lock-name list — all three are no-ops on POSIX, where the file in
  question does not exist, so keeping them unconditional preserves today's macOS
  behaviour exactly).
* ``macos.MacHost`` — the macOS-ONLY extras: ``/usr/bin/memory_pressure`` +
  ``vm_stat``, ``pbcopy``, ``osascript``, ``~/Library/Application Support``, and
  the Retina device-pixel-ratio rule.
* ``windows.WindowsHost`` — every ``nt`` branch commit ee5f068 measured.
* ``linux.LinuxHost`` — ``MacHost`` with the four macOS-only behaviours turned
  back off (it subclasses MacHost so a future POSIX fix lands on both).

MEASURED FACTS drive each branch and are recorded in the docstring of the method
that carries them.  "Measured 2026-09-08" means: observed on this Windows 11 box,
CPython 3.12.10, Chrome 152 — see commit ee5f068 and the notes in
docs/STEALTH_BROWSER_REFERENCE.md.

RULE: no platform-only module (fcntl, msvcrt, ctypes.windll, winreg) may be
imported at module level anywhere in this package — every one of these files must
import cleanly on macOS, Windows and Linux.
"""

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Tuple

logger = logging.getLogger(__name__)

try:
    import psutil  # type: ignore
    _PSUTIL_AVAILABLE = True
except Exception:  # pragma: no cover - psutil is a hard requirement in practice
    psutil = None  # type: ignore
    _PSUTIL_AVAILABLE = False


# ── moved bodies (kept as module functions so the move is byte-checkable) ─────
# _move_check.py asserts these are token-identical to the originals in
# anti_detection/browser_pool.py at the recorded git ref.  Do not reformat them;
# the measured facts live in the Host methods that call them.

def _pid_alive(pid: int) -> bool:
    """True if a process with this pid is currently alive."""
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
    except PermissionError:
        return True  # exists, owned by someone else


def _profile_lock_state(profile_dir: str) -> str:
    """Classify the Chrome SingletonLock for profile_dir.

    Chrome's SingletonLock is a symlink named '<host>-<pid>'. Returns:
      'free'  — no lock (safe to launch)
      'stale' — lock present but owning pid dead (safe after cleanup)
      'live'  — lock present and owning pid alive (another browser holds it)
    """
    lock = os.path.join(profile_dir, "SingletonLock")
    if not os.path.islink(lock) and not os.path.exists(lock):
        return "free"
    try:
        target = os.readlink(lock)  # e.g. 'MacBookAir-12345'
        pid = int(target.rsplit("-", 1)[-1])
    except (OSError, ValueError):
        return "stale"  # unreadable/garbage lock — treat as stale
    return "live" if _pid_alive(pid) else "stale"


# Chrome's runtime lock/handshake files.  Excluded from every profile copy and
# removed by clear_stale_lock().  MEASURED 2026-09-08: on Windows there is no
# SingletonLock symlink at all — Chrome holds <user-data-dir>/lockfile open — so
# ee5f068 added 'lockfile' to both lists on EVERY OS.  It stays unconditional
# here: on macOS/Linux no such file exists, so listing it is a no-op and today's
# POSIX behaviour is preserved bit-for-bit.
_LOCK_NAMES: Tuple[str, ...] = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile")
_COPY_LOCK_NAMES: Tuple[str, ...] = _LOCK_NAMES + ("DevToolsActivePort",)


class Host:
    """The one interface every OS difference in this engine hides behind."""

    name = "posix"

    # ── profile locks ────────────────────────────────────────────────────────
    def lock_state(self, profile_dir: str) -> str:
        """'free' | 'stale' | 'live' for the Chrome lock on this user-data-dir.

        POSIX: the truth is <profile>/SingletonLock, a symlink named
        '<host>-<pid>'.  MEASURED 2026-09-08: Windows Chrome creates no such
        symlink, so WindowsHost overrides this with the process table.
        """
        return _profile_lock_state(profile_dir)

    def lock_names(self) -> Tuple[str, ...]:
        """Chrome's lock/handshake file names — removed by clear_stale_lock().

        MEASURED 2026-09-08: 'lockfile' is the Windows-side lock; it is listed on
        every OS because no such file exists on POSIX, so the effective list is
        identical to the pre-Windows one there.
        """
        return _LOCK_NAMES

    def copy_lock_names(self) -> Tuple[str, ...]:
        """lock_names() plus DevToolsActivePort — the runtime files a profile
        copy must never carry (a stale port file makes the copy unlaunchable)."""
        return _COPY_LOCK_NAMES

    def clear_stale_lock(self, profile_dir: str) -> None:
        """Remove Chrome's Singleton* lock files left by a hard crash so the next
        launch_persistent_context() doesn't fail with 'profile in use'."""
        for name in self.lock_names():
            p = os.path.join(profile_dir, name)
            try:
                if os.path.islink(p) or os.path.exists(p):
                    os.unlink(p)
                    logger.info("BrowserPool: cleared stale %s in %s", name, profile_dir)
            except OSError as e:
                logger.warning("BrowserPool: could not clear %s: %s", name, e)

    # ── profile copies ───────────────────────────────────────────────────────
    def copy_profile_dir(self, src: str, dst: str, excludes) -> None:
        """Copy a Chrome profile dir without locks/caches. dst is replaced if it exists.

        MEASURED 2026-09-08 (Windows): a LIVE Chrome holds Default/Network/Cookies
        (+ -journal, Sessions/*) open with an exclusive share mode, so shutil's
        copy2 raises [WinError 32] and the whole save_profile used to abort.  The
        tolerant copy_function below skips those files and logs them; it is
        unconditional because on POSIX copy2 does not raise for this reason, so
        the macOS path is unchanged.
        """
        import shutil as _shutil
        src, dst = os.path.realpath(src), os.path.abspath(dst)
        if src == dst:
            return
        if os.path.exists(dst):
            _shutil.rmtree(dst, ignore_errors=True)
        skipped = []

        def _copy_tolerant(s, d, *, follow_symlinks=True):
            """copy2 that survives files a LIVE Chrome holds open with an exclusive share mode
            (Windows: Network/Cookies, Cookies-journal, LOCK files -> [WinError 32]). The durable
            <name>.cookies.json written alongside carries the login, so a skipped jar is not a
            lost login; the skips are logged."""
            try:
                return _shutil.copy2(s, d, follow_symlinks=follow_symlinks)
            except (PermissionError, OSError) as e:
                skipped.append((s, str(e)))
                return d

        _shutil.copytree(src, dst, ignore=_shutil.ignore_patterns(*excludes), symlinks=True,
                         copy_function=_copy_tolerant)
        if skipped:
            logger.warning("BrowserPool: copy_profile_dir skipped %d locked file(s) (live Chrome): %s",
                           len(skipped), [os.path.relpath(s, src) for s, _ in skipped][:8])

    # ── cookie jars ──────────────────────────────────────────────────────────
    def cookie_db_candidates(self, profile_dir: str, sub: str) -> list:
        """The cookie jar paths for a sub-profile, in preference order.

        MEASURED 2026-09-08: modern Chrome writes <sub>/Network/Cookies on EVERY
        OS; the legacy <sub>/Cookies may be a stub and on Windows is absent
        entirely.  Network first, legacy second, on all hosts.
        """
        return [os.path.join(profile_dir, sub, "Network", "Cookies"),
                os.path.join(profile_dir, sub, "Cookies")]

    def cookie_count(self, profile_dir: str, sub: str) -> int:
        """Rows in the sub-profile's cookie jar. 0 = none/absent, -1 = unreadable.

        MEASURED 2026-09-08 (Windows): a live Chrome holds the jar with an
        exclusive share mode, so even sqlite's immutable=1 open fails — hence the
        temp-copy fallback.  Unconditional: on POSIX the immutable open succeeds
        and the fallback never runs, so the macOS answer is unchanged.
        """
        dbs = [p for p in self.cookie_db_candidates(profile_dir, sub) if os.path.exists(p)]
        if not dbs:
            return 0

        def _count(path: str) -> int:
            con = sqlite3.connect(f"file:{path}?immutable=1", uri=True)
            try:
                return int(con.execute("select count(*) from cookies").fetchone()[0])
            finally:
                con.close()

        best = -1
        for db in dbs:
            try:
                best = max(best, _count(db))
                continue
            except Exception:
                pass
            # a live Chrome on Windows holds the jar with an exclusive share mode, so even an
            # immutable open fails: read a temp copy instead (the copy may itself be refused —
            # then the answer is honestly -1)
            try:
                import shutil as _shutil, tempfile as _tempfile
                with _tempfile.TemporaryDirectory() as td:
                    tmp = os.path.join(td, "Cookies")
                    _shutil.copy2(db, tmp)
                    best = max(best, _count(tmp))
            except Exception:
                pass
        return best

    # ── secure writes ────────────────────────────────────────────────────────
    def secure_write_json(self, path: str, obj) -> str:
        """Atomically write `obj` as JSON at `path`, owner-only where the OS has
        POSIX mode bits.

        MEASURED 2026-09-08: NTFS has no POSIX mode bits — os.open(..., 0o600) and
        os.chmod(path, 0o600) both SUCCEED on Windows but are cosmetic (0o600 has
        the owner-write bit, so Python does not even set the read-only attribute).
        The calls stay unconditional so the POSIX path is byte-identical; the
        tests skip the mode assertion on nt.  Returns the path written; raises on
        failure (callers decide what a failure means).
        """
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        return path

    # ── cross-process file lock ──────────────────────────────────────────────
    @contextmanager
    def flock(self, path):
        """Exclusive cross-process lock on `path`, held for the with-block.

        POSIX: fcntl.flock.  MEASURED 2026-09-08: WindowsHost must override this
        — fcntl does not exist on Windows, and the previous inline
        `import fcntl` inside stealth_browser._namemap_update sat under a blanket
        `except Exception: pass`, so on Windows the ImportError was swallowed and
        the entire download-name map write was skipped (downloads silently lost
        their real filenames).
        """
        import fcntl
        with open(path, "w") as lockf:
            fcntl.flock(lockf, fcntl.LOCK_EX)
            try:
                yield lockf
            finally:
                fcntl.flock(lockf, fcntl.LOCK_UN)

    # ── the launcher ─────────────────────────────────────────────────────────
    def spawn_server(self, argv: list):
        """Hand this process over to the real MCP server. Never returns.

        POSIX: execv REPLACES this process, so the MCP stdio pipes pass straight
        through to the real server — no wrapper sitting in the middle of the
        protocol.  MEASURED 2026-09-08: Windows has no real exec (see
        WindowsHost.spawn_server).
        """
        os.execv(argv[0], argv)

    # ── process table ────────────────────────────────────────────────────────
    def iter_processes(self) -> Iterator[Tuple[int, list]]:
        """Yield (pid, argv list) for every process psutil can see.

        Subclasses own the no-psutil fallback: MacHost/LinuxHost shell out to
        `ps -ax -o pid=,command=`, WindowsHost yields nothing (no POSIX ps).
        """
        if not _PSUTIL_AVAILABLE:
            return
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                argv = proc.info.get("cmdline") or []
            except Exception:
                continue
            yield proc.info["pid"], argv

    def iter_chrome_processes(self) -> Iterator[Tuple[int, list]]:
        """Yield (pid, argv list) for Chrome/Chromium MAIN processes (no --type= renderer/helper)."""
        for pid, argv in self.iter_processes():
            if argv and "--user-data-dir=" in " ".join(argv) and not any(a.startswith("--type=") for a in argv):
                yield pid, argv

    def chrome_pid_for_profile(self, profile_dir: str) -> Optional[int]:
        """pid of the Chrome main process launched on this user-data-dir, or None."""
        want = os.path.realpath(profile_dir)
        for pid, argv in self.iter_chrome_processes():
            for a in argv:
                if a.startswith("--user-data-dir=") and os.path.realpath(a.split("=", 1)[1]) == want:
                    return pid
        return None

    def is_chrome_process(self, name: str) -> bool:
        """True if this process NAME is a Chrome browser process (not a helper).

        POSIX: macOS names the main process 'Google Chrome' and its children
        'Google Chrome Helper (Renderer)' etc.  MEASURED 2026-09-08: the Windows
        process name is 'chrome.exe', which does not contain 'Chrome', so this
        case-sensitive test returned False for every Windows Chrome and the
        orphan reaper's "never yank a browser away from a live server"
        protection never fired — see WindowsHost.is_chrome_process.
        """
        nm = name or ""
        return "Chrome" in nm and "Helper" not in nm

    def pid_alive(self, pid: int) -> bool:
        """True if a process with this pid is currently alive.

        POSIX: the os.kill(pid, 0) idiom.  MEASURED 2026-09-08 on Windows 11 /
        CPython 3.12.10: os.kill(exited_pid, 0) returns WITHOUT raising while any
        handle to the exited process is still open (only a never-existed pid
        raises WinError 87), so this idiom reports a DEAD process as alive there
        — WindowsHost overrides it with psutil.
        """
        return _pid_alive(pid)

    def parent_alive(self, proc) -> bool:
        """True if `proc`'s parent process is still alive (uncertain -> True).

        POSIX: an orphan is reparented to init, so ppid<=1 means the parent is
        gone.  MEASURED: Windows does NOT reparent orphans and recycles pids, so
        this test is wrong there — see WindowsHost.parent_alive.
        """
        try:
            ppid = self._ppid(proc)
            parent_alive = bool(ppid) and ppid > 1 and psutil.pid_exists(ppid)
        except Exception:
            parent_alive = True  # uncertain → keep
        return parent_alive

    @staticmethod
    def _ppid(proc) -> Optional[int]:
        """Parent pid of a psutil.Process, from its cached info dict when present."""
        info = getattr(proc, "info", None) or {}
        ppid = info.get("ppid")
        if ppid is None:
            ppid = proc.ppid()
        return ppid

    def kill(self, pid: int, hard: bool = False) -> bool:
        """Ask process `pid` to exit (hard=True: kill it outright). True if signalled.

        POSIX: SIGTERM is a graceful request — Chrome flushes its cookie jar and
        session before exiting; SIGKILL is not.  MEASURED: on Windows os.kill
        with ANY non-CTRL signal is TerminateProcess, so there is no graceful
        form at all — see WindowsHost.kill.
        """
        import signal as _signal
        try:
            os.kill(int(pid), _signal.SIGKILL if hard else _signal.SIGTERM)
            return True
        except Exception as e:
            logger.debug("host.kill(%s, hard=%s) failed: %s", pid, hard, e)
            return False

    # ── system pressure ──────────────────────────────────────────────────────
    # NOTE the two vocabularies are DIFFERENT and must stay that way:
    #   memory_pressure().level in {'none','warn','critical'}
    #   cpu_pressure().level    in {'none','moderate','high','critical'}
    # stealth_browser._system_health owns the severity map that bridges them
    # (ee5f068 added the 'warn' row after a KeyError crashed restart_browser on
    # an 80-90% RAM box).  Do NOT normalise them here.
    def memory_pressure(self, compressed_mb: int = 0) -> dict:
        """Memory pressure via psutil — the path every OS shares.

        Return shape (unchanged):
          level      "none" | "warn" | "critical"
          swap_pct   int
          free_mb    int
          detail     str  (source=psutil | source=none)

        MacHost overrides this to consult /usr/bin/memory_pressure + vm_stat
        first (source=macos_pressure) and falls back here.  `compressed_mb` is
        the macOS vm_stat compressor figure; it is 0 on every other host, which
        is exactly what the pre-existing code computed there.
        """
        swap_pct = 0
        free_mb = 0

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

        # --- Fallback path: psutil-driven thresholds (Linux + Windows + macOS w/o memory_pressure) ---
        if not _PSUTIL_AVAILABLE:
            return {"level": "none", "swap_pct": 0, "free_mb": 0,
                    "detail": "source=none psutil unavailable"}

        # Use percent (cross-platform) thresholds calibrated for general workstations.
        try:
            mem_pct = float(psutil.virtual_memory().percent)
        except Exception:
            mem_pct = 0.0

        if mem_pct >= 90:
            level = "critical"
        elif mem_pct >= 80:
            level = "warn"
        elif (swap_pct > 95 and free_mb < 30 and compressed_mb > 4096):
            level = "critical"
        elif (swap_pct > 85 and free_mb < 60) or compressed_mb > 5120:
            level = "warn"
        else:
            level = "none"

        detail = (
            f"source=psutil mem_pct={mem_pct:.0f}% swap {swap_pct}% used, "
            f"{free_mb} MB free"
            + (f", {compressed_mb} MB compressed" if compressed_mb else "")
        )
        return {"level": level, "swap_pct": swap_pct, "free_mb": free_mb, "detail": detail}

    def cpu_pressure(self) -> dict:
        """CPU pressure via psutil.getloadavg() (1-min load / ncpu).

        Thresholds (1-min load / ncpu):
          critical: ratio > 1.2
          high:     ratio > 0.9
          moderate: ratio > 0.6
          none:     otherwise

        MEASURED 2026-09-08: psutil.getloadavg() returns (0,0,0) on Windows — a
        box pinned at 100% CPU reports 'none' — so WindowsHost overrides this
        with cpu_percent(1.0).
        """
        load_1m = 0.0
        ncpu = 1
        detail = "unknown"

        if not _PSUTIL_AVAILABLE:
            return {"level": "none", "load_1m": 0.0, "ncpu": 1, "ratio": 0.0,
                    "detail": "psutil unavailable"}

        try:
            ncpu = max(1, psutil.cpu_count(logical=True) or 1)
        except Exception:
            ncpu = 1

        # Linux + macOS path
        try:
            load_avg = psutil.getloadavg()
            load_1m = float(load_avg[0])
            detail = f"source=getloadavg load_1m={load_1m:.2f} ncpu={ncpu} ratio={load_1m/ncpu:.2f}"
        except Exception as e:
            detail = f"probe failed: {e}"

        ratio = load_1m / ncpu if ncpu > 0 else 0.0
        if ratio > 1.2:
            level = "critical"
        elif ratio > 0.9:
            level = "high"
        elif ratio > 0.6:
            level = "moderate"
        else:
            level = "none"

        return {"level": level, "load_1m": load_1m, "ncpu": ncpu,
                "ratio": round(ratio, 2), "detail": detail}

    # ── desktop integration ──────────────────────────────────────────────────
    async def copy_to_clipboard(self, text: str) -> None:
        """Put `text` on the system clipboard (best-effort, never raises).

        Only macOS has a dependency-free, non-blocking way to do this (pbcopy),
        and this is a convenience for a completed download's filename — so every
        other host is an explicit no-op rather than a new subprocess dependency.
        """
        return None

    async def drive_file_open_dialog(self, file_path: str, wait_for_dialog_ms: int = 1200) -> dict:
        """Drive the OS file-open dialog to `file_path`.

        Implemented on macOS only (osascript / System Events).  Windows would
        need pyautogui or UIAutomation and Linux xdotool; neither is a
        dependency, so both return the exact refusal shape the tool has always
        returned for a non-Darwin box.
        """
        import platform as _platform
        plat = _platform.system()
        return {
            "success": False,
            "platform": plat,
            "error": f"OS dialog automation not yet implemented for {plat} (macOS only initial scope)"
        }

    # ── paths + display ──────────────────────────────────────────────────────
    def platform_data_dir(self, app_name: str) -> Path:
        """Per-OS app-data dir for a packaged install with no repo cache.

        Default (POSIX/Linux): $XDG_CONFIG_HOME/<app> (fallback ~/.config/<app>).
        """
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        return Path(base) / app_name

    def device_scale_factor(self, screen_w: int) -> float:
        """Device pixel ratio to present to the browser context.

        Default 1.0 — let the browser auto-detect.  MacHost (Retina) and
        WindowsHost (per-monitor DPI scaling) override; a DPR that contradicts
        the OS in the User-Agent is a strong bot signal, which is why this is
        per-host rather than a constant.
        """
        return 1.0

    def browser_executable(self, channel: str = "chrome") -> Optional[str]:
        """Absolute path to the installed browser for `channel`, or None.

        This is the ONLY per-OS browser search table in the engine — the engines
        layer's executable_for() and the doctor's browser_executable instrument
        both delegate here, so a new OS never grows a second copy of it.
        """
        import shutil as _shutil
        for cand in self._browser_candidates(channel):
            if os.path.isfile(cand):
                return cand
        return _shutil.which(channel) or None

    def _browser_candidates(self, channel: str) -> list:
        """Absolute paths to try for `channel`, most-preferred first (POSIX default:
        none — browser_executable() falls through to PATH)."""
        return []

    def bundled_browsers_root(self) -> Path:
        """Where Playwright/Patchright unpack the browsers they download.

        The SECOND per-OS browser table, and the last one: `browser_executable`
        finds a browser someone INSTALLED, this finds the one the automation
        package installed for itself (`chromium-<rev>`,
        `chromium_headless_shell-<rev>`).  The doctor's `headless_shell`
        instrument reads it to answer "is there anything to fall back to when the
        real Chrome is missing"; nothing else needs it, and no OS name may leak
        out of this file to ask.

        `PLAYWRIGHT_BROWSERS_PATH` wins when set (both packages honour it).
        Default (POSIX/Linux): $XDG_CACHE_HOME/ms-playwright, else
        ~/.cache/ms-playwright — Playwright's own registry default.
        """
        override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        if override:
            return Path(override)
        base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        return Path(base) / "ms-playwright"

    # ── identity ─────────────────────────────────────────────────────────────
    def describe(self) -> dict:
        """A flat, JSON-safe description of this host — what `doctor` prints."""
        import platform as _platform
        import sys as _sys
        return {
            "host": self.name,
            "platform": _sys.platform,
            "os_name": os.name,
            "system": _platform.system(),
            "release": _platform.release(),
            "python": _platform.python_version(),
            "psutil": _PSUTIL_AVAILABLE,
            "lock_names": list(self.lock_names()),
            "copy_lock_names": list(self.copy_lock_names()),
            "posix_mode_bits": self.name != "windows",
            "exec_replaces_process": self.name != "windows",
            "bundled_browsers_root": str(self.bundled_browsers_root()),
            "clipboard": self.name == "macos",
            "os_file_dialog": self.name == "macos",
        }

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name!r}>"
