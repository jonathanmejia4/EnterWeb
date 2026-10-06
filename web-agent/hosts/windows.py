"""WindowsHost — every ``nt`` branch commit ee5f068 measured, plus the three
Windows behaviours that carried no ``os.name`` literal and were therefore
invisible to the closed-world grep.

MEASURED on Windows 11 / CPython 3.12.10 / Chrome 152, 2026-09-08:

  1. Chrome holds ``<profile>/Default/Network/Cookies`` (+ ``-journal``,
     ``Sessions/*``) open with an EXCLUSIVE share mode. shutil copies raise
     [WinError 32]; even sqlite's ``immutable=1`` open fails.  (Handled
     unconditionally in ``base``: on POSIX neither ever triggers.)
  2. There is no ``SingletonLock`` symlink. The lock is
     ``<user-data-dir>/lockfile`` plus the process table.
  3. ``os.execv`` does not replace the process — it spawns a NEW pid and
     terminates the parent, leaving the MCP server parentless.
  4. NTFS has no POSIX mode bits; ``chmod(0o600)`` is cosmetic.
  5. ``psutil.getloadavg()`` is (0,0,0); CPU pressure needs ``cpu_percent``.
  6. ``os.kill(exited_pid, 0)`` returns WITHOUT raising while a handle to the
     exited process is still open — only a never-existed pid raises WinError 87.
     The POSIX liveness idiom therefore reports DEAD processes as ALIVE.
  7. Windows does not reparent orphans and recycles pids aggressively, so the
     POSIX "ppid<=1 means orphan" test is both wrong and a false-positive risk.
  8. The Chrome process name is ``chrome.exe`` — the case-sensitive
     ``"Chrome" in name`` test matched nothing here.
  9. There is no ``fcntl``; ``msvcrt.locking`` is the exclusive byte-range lock.

Items 6-9 are Windows BEHAVIOUR FIXES, not moves. Ruling 1's pure-move constraint
binds the macOS/Linux paths, which are untouched by all four.
"""

import logging
import os
from contextlib import contextmanager
from pathlib import Path

from .base import Host, _PSUTIL_AVAILABLE, psutil

logger = logging.getLogger(__name__)


class WindowsHost(Host):
    """Windows. Everything not overridden here is base.Host — the shared code."""

    name = "windows"

    # ── profile locks ────────────────────────────────────────────────────────
    def lock_state(self, profile_dir: str) -> str:
        """MEASURED 2026-09-08 (fact 2): Windows Chrome has no SingletonLock
        symlink: it holds <user-data-dir>/lockfile open. The truth is the process
        table — a live Chrome main process on this dir is 'live', a leftover
        lockfile with no such process is 'stale'."""
        if self.chrome_pid_for_profile(profile_dir) is not None:
            return "live"
        return "stale" if os.path.exists(os.path.join(profile_dir, "lockfile")) else "free"

    # ── cross-process file lock ──────────────────────────────────────────────
    @contextmanager
    def flock(self, path):
        """Exclusive cross-process lock via msvcrt.locking (fact 9).

        THIS IS A FIX, NOT A MOVE. The old inline `import fcntl` inside
        stealth_browser._namemap_update sat under a blanket `except Exception:
        pass`, so on Windows the ImportError was swallowed and the ENTIRE
        GUID -> real-name write was skipped: downloads silently lost their real
        filenames. It carried no os.name literal, so a faithful "move the flock
        into hosts/" refactor would have preserved a no-op.

        msvcrt.locking(fd, LK_LOCK, 1) locks one byte from the current file
        position and retries for ~10s before raising. A contended or
        unlockable file must NOT abort the caller's write — losing the lock is
        far cheaper than losing the name map again — so acquisition failure
        degrades to an unlocked write and is logged at debug level.
        """
        import msvcrt
        fh = open(path, "a+b")
        locked = False
        try:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                locked = True
            except OSError as e:
                logger.debug("host.flock: proceeding unlocked on %s (%s)", path, e)
            try:
                yield fh
            finally:
                if locked:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
        finally:
            fh.close()

    # ── the launcher ─────────────────────────────────────────────────────────
    def spawn_server(self, argv: list):
        """MEASURED 2026-09-08 (fact 3): Windows has no real exec. os.execv spawns
        a NEW process (new pid) and terminates this one, so the server ends up
        with a dead parent and a pid the MCP client never launched. The handshake
        still works, but restart_browser's orphan reaper then sees a parent-dead
        server and the client reports "Connection closed". Keep this launcher
        alive as the server's parent instead: inherited stdio handles carry the
        protocol unchanged, and the exit code is forwarded."""
        import subprocess
        try:
            raise SystemExit(subprocess.call(argv))
        except KeyboardInterrupt:
            raise SystemExit(130)

    # ── process table ────────────────────────────────────────────────────────
    def iter_processes(self):
        """psutil only. The POSIX `ps -ax` fallback MacHost/LinuxHost use does not
        exist here, so with no psutil this host honestly reports nothing rather
        than shelling out to a command that is not on the box."""
        if not _PSUTIL_AVAILABLE:
            logger.debug("host.iter_processes: psutil unavailable and there is no ps on Windows")
            return
        yield from Host.iter_processes(self)

    def is_chrome_process(self, name: str) -> bool:
        """MEASURED 2026-09-08 (fact 8): the Windows Chrome process name is
        `chrome.exe` — every process in the tree, main and renderer alike, since
        Windows has no separate 'Google Chrome Helper' binary. The inherited
        case-sensitive `"Chrome" in name and "Helper" not in name` therefore
        returned False for every Chrome on this box, and _server_owns_browser's
        "never yank a browser away from a live server" protection never fired.

        THIS IS A FIX, NOT A MOVE. Matching renderers too is deliberate and safe:
        the only caller treats True as "this server owns a browser, do NOT reap
        it", so a permissive match errs toward never reaping."""
        return "chrome" in (name or "").lower()

    def pid_alive(self, pid: int) -> bool:
        """MEASURED 2026-09-08 (fact 6): os.kill(exited_pid, 0) returns WITHOUT
        raising on Windows while any handle to the exited process is still open
        (only a never-existed pid raises WinError 87, and a protected pid raises
        PermissionError, which the POSIX body reports as alive). The POSIX idiom
        therefore reports a DEAD process as ALIVE here, and the caller that waits
        for an attached Chrome to exit would give up and hard-kill it.

        psutil is the truth: pid_exists() plus a not-a-zombie status check.
        With no psutil this returns True (uncertain -> alive), which is the
        conservative direction for every caller."""
        if not _PSUTIL_AVAILABLE:
            return True
        try:
            if not psutil.pid_exists(int(pid)):
                return False
            p = psutil.Process(int(pid))
            return bool(p.is_running()) and p.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except Exception:
            return True  # cannot inspect -> assume alive

    def parent_alive(self, proc) -> bool:
        """MEASURED (fact 7): Windows does NOT reparent orphans — a child's ppid
        keeps pointing at the dead parent — and it recycles pids aggressively, so
        the POSIX `ppid > 1 and pid_exists(ppid)` test both misses real orphans
        and can match an unrelated process that inherited the pid.

        The reliable discriminator is creation time: a process whose "parent"
        started AFTER it did is a recycled pid, not the parent. 'Cannot inspect'
        is treated as ALIVE, because the only caller reaps on parent-dead and
        must never reap on a guess."""
        if not _PSUTIL_AVAILABLE:
            return True
        try:
            ppid = self._ppid(proc)
            if not ppid:
                return True
            parent = psutil.Process(int(ppid))
            if parent.create_time() > proc.create_time():
                return False  # recycled pid — the real parent is gone
            return bool(parent.is_running()) and parent.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except Exception:
            return True  # uncertain -> keep

    def kill(self, pid: int, hard: bool = False) -> bool:
        """MEASURED: on Windows os.kill with ANY non-CTRL signal is
        TerminateProcess, so SIGTERM is a HARD kill — there is no graceful
        shutdown and no cookie-jar flush. SOFT == HARD on this host; the flag is
        kept only so callers stay portable.

        psutil.Process.terminate() is the same TerminateProcess call with a
        cleaner error surface, so it is preferred when psutil is present."""
        try:
            if _PSUTIL_AVAILABLE:
                psutil.Process(int(pid)).terminate()
                return True
            import signal as _signal
            os.kill(int(pid), _signal.SIGTERM)
            return True
        except Exception as e:
            logger.debug("host.kill(%s, hard=%s) failed: %s", pid, hard, e)
            return False

    # ── system pressure ──────────────────────────────────────────────────────
    def cpu_pressure(self) -> dict:
        """MEASURED 2026-09-08 (fact 5): psutil.getloadavg() returns (0,0,0) on
        Windows, so the shared load-average path reports 'none' on a pinned box.
        Use cpu_percent over a 1s window and treat 90/70/40 as
        critical/high/moderate.

        Level vocabulary (UNCHANGED, and deliberately different from
        memory_pressure's): "none" | "moderate" | "high" | "critical"."""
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

        # getloadavg is unreliable on Windows — use cpu_percent over 1s window.
        try:
            cpu_pct = float(psutil.cpu_percent(interval=1.0))
        except Exception as e:
            return {"level": "none", "load_1m": 0.0, "ncpu": ncpu, "ratio": 0.0,
                    "detail": f"cpu_percent failed: {e}"}
        if cpu_pct >= 90:
            level = "critical"
        elif cpu_pct >= 70:
            level = "high"
        elif cpu_pct >= 40:
            level = "moderate"
        else:
            level = "none"
        # Translate cpu_pct back into a synthetic "load" so the return shape stays stable.
        synth_load = round((cpu_pct / 100.0) * ncpu, 2)
        detail = f"source=cpu_percent cpu_pct={cpu_pct:.0f}% ncpu={ncpu}"
        return {"level": level, "load_1m": synth_load, "ncpu": ncpu,
                "ratio": round(cpu_pct / 100.0, 2), "detail": detail}

    # ── paths + display ──────────────────────────────────────────────────────
    def platform_data_dir(self, app_name: str) -> Path:
        """%APPDATA%/<app> (fallback ~/AppData/Roaming/<app>)."""
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / app_name

    def device_scale_factor(self, screen_w: int) -> float:
        """Read GetDpiForSystem() — 96 = 100%, 120 = 125%, 144 = 150%,
        192 = 200%. ~30% of Windows users run scaled displays; defaulting to
        DPR=1 on a 150% scaled box is a strong bot signal. Falls back to 1.0
        on Windows < 10 1607 (when the API is missing) or any ctypes failure."""
        try:
            import ctypes
            # GetDpiForSystem is Windows 10 1607+. Falls back via except on older boxes.
            dpi = ctypes.windll.user32.GetDpiForSystem()
            return round(float(dpi) / 96.0, 2)
        except Exception as exc:
            logger.debug("BrowserPool: GetDpiForSystem failed (%s) — using DPR=1.0", exc)
            return 1.0

    def bundled_browsers_root(self) -> Path:
        r"""%LOCALAPPDATA%\ms-playwright — Playwright's registry default on
        Windows (PLAYWRIGHT_BROWSERS_PATH still wins; see base.Host)."""
        override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        if override:
            return Path(override)
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "ms-playwright"

    def _browser_candidates(self, channel: str) -> list:
        """The Windows install locations, most-preferred first: per-machine
        64-bit, per-machine 32-bit, then the per-user install under LOCALAPPDATA
        (which is where Chrome lands when it is installed without admin)."""
        roots = [os.environ.get("ProgramFiles") or r"C:\Program Files",
                 os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)",
                 os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")]
        table = {
            "chrome": ("Google", "Chrome", "chrome.exe"),
            "chrome-beta": ("Google", "Chrome Beta", "chrome.exe"),
            "chromium": ("Chromium", "Application", "chrome.exe"),
            "msedge": ("Microsoft", "Edge", "msedge.exe"),
        }
        entry = table.get((channel or "chrome").strip().lower())
        if not entry:
            return []
        vendor, product, exe = entry
        if vendor == "Chromium":
            return [os.path.join(r, vendor, product, exe) for r in roots]
        return [os.path.join(r, vendor, product, "Application", exe) for r in roots]
