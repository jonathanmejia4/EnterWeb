"""
Browser Pool — Playwright Chromium instance pool for containerized deployment.

Manages a single shared browser instance with per-request context pooling to:
  - Reduce startup overhead: browser launched once, not per-request
  - Limit concurrency: asyncio.Semaphore caps parallel sessions at MAX_CONCURRENT
  - Enable auto-recovery: browser is restarted if it disconnects/crashes
  - Enforce Docker-safe flags: --no-sandbox, --disable-dev-shm-usage, --disable-gpu

Usage:
    pool = await BrowserPool.get()
    async with pool.acquire_context() as context:
        page = await context.new_page()
        await page.goto("https://example.com")
        html = await page.content()

Design:
  - Singleton — one pool per process
  - Single Chromium browser instance shared across all scrapers
  - Isolated browser context per request (closed after use)
  - MAX_CONCURRENT env-configurable (default 3)
"""

import asyncio
import json
import logging
import os
import random
import sys
import time
from contextlib import asynccontextmanager
from typing import Optional

logger = logging.getLogger(__name__)

# ── the host layer: every OS difference this module used to branch on ─────────
# `hosts` lives at web-agent/hosts. This file is imported as
# anti_detection.browser_pool with web-agent on sys.path, but also from a temp
# test copy, so put web-agent on the path defensively before importing it.
import sys as _sys
_WEB_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WEB_AGENT_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_AGENT_DIR)
from hosts import resolve as _resolve_host

_host = _resolve_host()   # resolved ONCE per process; see web-agent/hosts/__init__.py

# ── the engine layer: the engine x channel matrix this module used to inline ──
# `engines` lives at web-agent/engines (same defensive sys.path insert as above).
# Every "which package launches which binary, and what do we fall back to"
# question is answered by engines.resolve(need=...) — see web-agent/engines/.
import engines as _engines

# BrowserForge: realistic browser fingerprint generation.
# Graceful fallback — all existing behaviour is preserved if the package is absent.
try:
    from browserforge.headers import HeaderGenerator

    _header_gen = HeaderGenerator(browser="chrome", os="windows", locale="en-US")
    BROWSERFORGE_AVAILABLE = True
    logger.debug("BrowserPool: BrowserForge loaded — fingerprint generation enabled")
except (ImportError, TypeError) as _bf_err:
    BROWSERFORGE_AVAILABLE = False
    logger.debug("BrowserPool: BrowserForge not available (%s) — using static User-Agent fallback", _bf_err)

# app_paths: per-user data-dir resolution for packaged installs. Graceful fallback
# to the old __file__-relative path so dev environments remain undisturbed.
try:
    from mcp_server import app_paths as _app_paths
    _APP_PATHS_AVAILABLE = True
except ImportError:
    _app_paths = None  # type: ignore[assignment]
    _APP_PATHS_AVAILABLE = False

# tkinter: stdlib screen-detection. Graceful fallback if tkinter isn't built
# (some headless/CI Pythons omit Tk) or if no display is attached (SSH).
try:
    import tkinter as _tk

    _TK_AVAILABLE = True
    logger.debug("BrowserPool: tkinter available — screen detection enabled")
except ImportError as _tk_err:
    _TK_AVAILABLE = False
    logger.debug("BrowserPool: tkinter not available (%s) — using static screen-size fallback", _tk_err)


def detect_screen_size() -> tuple:
    """Return (width, height) of the primary display in logical pixels.

    Uses tkinter.Tk().withdraw() — no UI flash, ~50ms, stdlib-only. Falls
    back to a conservative (1280, 800) when tkinter is unavailable or no
    display is attached (CI, headless server, SSH without $DISPLAY).
    """
    if not _TK_AVAILABLE:
        return (1280, 800)
    try:
        root = _tk.Tk()
        root.withdraw()
        w = root.winfo_screenwidth()
        h = root.winfo_screenheight()
        root.destroy()
        return (int(w), int(h))
    except Exception as exc:
        logger.debug("BrowserPool: screen detection failed (%s) — using static fallback", exc)
        return (1280, 800)


# Cached at module load — one detect call per process, not per-context.
_SCREEN_W, _SCREEN_H = detect_screen_size()
logger.debug("BrowserPool: detected screen size = %dx%d", _SCREEN_W, _SCREEN_H)

# Maximum parallel Playwright contexts (browser sessions)
# Higher value = more concurrency but more RAM/CPU per dyno
MAX_CONCURRENT = int(os.getenv("PLAYWRIGHT_MAX_CONCURRENT", "3"))

# Set BROWSER_VISIBLE=1 to watch the browser in action (non-headless mode)
HEADLESS = os.getenv("BROWSER_VISIBLE", "0") != "1"

# Container detection. Railway/Docker need --no-sandbox/--disable-gpu and a
# spoofed (BrowserForge) UA; a local headed Mac does NOT — those flags kill
# WebGL and the foreign UA contradicts the real navigator.platform, both of
# which bot-detectors flag. Gate the container-only behavior on this.
_IS_CONTAINER = (
    os.path.exists("/.dockerenv")
    or bool(os.getenv("RAILWAY_ENVIRONMENT"))
    or os.getenv("IS_DOCKER") == "1"
)
# Local + real Chrome channel => present Chrome's own fully self-consistent
# fingerprint instead of a spoof. Most undetectable state: nothing is faked.
_REAL_CHROME_LOCAL = (not _IS_CONTAINER) and bool(
    os.getenv("BROWSER_CHANNEL", "chrome").strip()
)

# --- Persistent on-disk profile (default-on) ---------------------------------
# When enabled, the interactive / MCP flow (create_persistent_context) launches
# against a STABLE on-disk Chrome profile via launch_persistent_context() so
# cookies + localStorage + IndexedDB + the open-tab session are written
# continuously by Chrome. After any crash/restart, relaunching the same profile
# restores logins + tabs natively (like reopening real Chrome).
#
# Disabled in containers (ephemeral filesystems, no persistence benefit) and
# can be force-disabled with STEALTH_PERSISTENT=0 for rollback.
STEALTH_PERSISTENT = (
    (not _IS_CONTAINER)
    and os.getenv("STEALTH_PERSISTENT", "1").strip() not in ("0", "false", "False", "")
)
# Per-user default Chrome profile dir. On a packaged install app_paths.data_dir()
# resolves to the per-OS writable app-data directory (never a read-only bundle
# path). Falls back to the old __file__-relative path when app_paths is
# unavailable so dev environments remain undisturbed. Each logical instance
# (interactive vs. loop) overrides STEALTH_PROFILE_DIR to its own dir so they
# coexist without colliding on the per-profile Chrome lock.
if _APP_PATHS_AVAILABLE:
    _DEFAULT_PROFILE_DIR = str(_app_paths.data_dir() / "chrome_profile")
else:
    _DEFAULT_PROFILE_DIR = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # job-search/
        ".session_cache", "chrome_profile",
    )


def _resolve_profile_dir() -> str:
    """Absolute path to the Chrome user-data-dir for this instance.

    STEALTH_PROFILE_DIR overrides the default (the autoapply loop sets its own
    so it stays isolated from an interactive browser). Created if missing."""
    p = os.path.abspath(os.path.expanduser(
        os.getenv("STEALTH_PROFILE_DIR", "").strip() or _DEFAULT_PROFILE_DIR
    ))
    os.makedirs(p, exist_ok=True)
    return p


def _pid_alive(pid: int) -> bool:
    """True if a process with this pid is currently alive. (host: Windows needs
    psutil — os.kill(exited_pid, 0) does not raise there.)"""
    return _host.pid_alive(pid)


def _cmdline_holds_profile(cmdline: list, profile_dir: str) -> bool:
    """True if ``--user-data-dir=<profile_dir>`` appears in a Chrome cmdline list.

    Matches the EXACT normalised absolute path so we never confuse another
    tab's profile with this one (plan risk note C1 exact-match requirement).
    Pure function — no I/O, safe to unit-test without a real process.
    """
    needle = f"--user-data-dir={os.path.abspath(profile_dir)}"
    return any(arg == needle for arg in cmdline)


def _live_chrome_holds_profile(profile_dir: str) -> str:
    """Scan running processes for a Chrome instance holding *profile_dir*.

    Called only when ``os.readlink(SingletonLock)`` raises ``OSError`` — the
    normal situation on Windows without Developer Mode, where symlinks cannot
    be read without elevated permissions.

    Returns:
      ``'live'``    — a Chrome/Chromium process with
                      ``--user-data-dir=<profile_dir>`` in its cmdline is
                      currently running.  Do NOT reclaim the lock.
      ``'dead'``    — no such process found.  Safe to clear the lock and reuse
                      the rich persistent profile (logins preserved).
      ``'unknown'`` — psutil itself is absent or the scan raised an unexpected
                      error.  Fail closed — treat as occupied and fall back to
                      the existing temp-profile path.
    """
    try:
        import psutil  # function-local: safe in the frozen runtime (psutil ships in the bundle)
    except ImportError:
        return "unknown"  # psutil absent — fail closed

    abs_profile = os.path.abspath(profile_dir)
    try:
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (proc.info.get("name") or "").lower()
                # Cheap name-filter first (avoids cmdline fetch for most processes).
                if "chrome" not in name and "chromium" not in name:
                    continue
                cmdline = proc.info.get("cmdline") or []
                if _cmdline_holds_profile(cmdline, abs_profile):
                    return "live"
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue  # process died or is owned by another user — skip
    except Exception:  # noqa: BLE001  scan error → fail closed
        return "unknown"
    return "dead"


def _profile_lock_state(profile_dir: str) -> str:
    """Classify the Chrome SingletonLock for profile_dir.

    Chrome's SingletonLock is a symlink named ``'<host>-<pid>'``.  Returns:

      ``'free'``    — no lock (safe to launch)
      ``'dead'``    — lock present, pid PARSED and provably not alive
                      (reclaimable — preserves crash-recovery behaviour)
      ``'live'``    — lock present, pid parsed and alive (another browser holds it)
      ``'unknown'`` — lock present but liveness could NOT be determined.
                      FAIL CLOSED: treat as occupied and NEVER reclaim.

    **Windows note (RC-B1):** ``os.readlink()`` raises ``OSError`` on Windows
    without Developer Mode — symlinks cannot be read without elevated
    permissions.  In that case the function falls back to a psutil process scan
    (``_live_chrome_holds_profile``) to determine whether a live Chrome instance
    actually holds the profile.  If one is found → ``'live'``; if none found →
    ``'dead'`` (so ``_clear_stale_profile_lock`` runs and the rich profile is
    reused, preserving logins); if psutil itself fails → ``'unknown'`` (fail
    closed, existing temp-fallback path unchanged).

    POSIX behaviour is byte-identical to the previous implementation.

    **Host lock (merge 2026-10-06):** when there is NO SingletonLock at all, the
    host layer is asked (``hosts.Host.lock_state``).  On POSIX that is the same
    SingletonLock check, so the answer stays ``'free'``.  On Windows Chrome holds
    ``<profile>/lockfile`` instead of a symlink, and WindowsHost reads the process
    table: a live Chrome on this dir is ``'live'``; a leftover lockfile with no
    such process is the host's ``'stale'``, reported here as ``'dead'``.

    Compat note: the old provably-dead ``'stale'`` return was renamed ``'dead'``.
    The unparseable-symlink-target case still returns ``'unknown'`` (fail closed).
    """
    lock = os.path.join(profile_dir, "SingletonLock")
    if not os.path.islink(lock) and not os.path.exists(lock):
        # No SingletonLock symlink: ask the host (Windows keeps a lockfile instead).
        _st = _host.lock_state(profile_dir)
        return "dead" if _st == "stale" else _st
    try:
        target = os.readlink(lock)  # e.g. 'MacBookAir-12345'
        pid = int(target.rsplit("-", 1)[-1])
    except ValueError:
        # Symlink was readable but the target doesn't end with a parseable pid
        # (garbage content). Fail closed — never reclaim an ambiguous lock.
        return "unknown"
    except OSError:
        # Windows without Developer Mode: readlink raises OSError on any symlink.
        # Delegate to the psutil process scan to determine true liveness.
        return _live_chrome_holds_profile(profile_dir)
    return "live" if _pid_alive(pid) else "dead"


def _clear_stale_profile_lock(profile_dir: str) -> None:
    """Remove Chrome's Singleton* lock files left by a hard crash so the next
    launch_persistent_context() doesn't fail with 'profile in use'. (host: owns
    the name list, which includes Windows' `lockfile`.)"""
    _host.clear_stale_lock(profile_dir)


# ── U1a: Session quality scorer ───────────────────────────────────────────────
# Pure fs-stat inspection: never raises, returns score 0.0 on any error.
# Used by U1b (_rank_profiles_by_warmth) to produce a deterministic total order
# so each apply run gets the BEST AVAILABLE warm profile and concurrent instances
# cascade to distinct slots rather than colliding on one dir.

_COOKIES_DB_FLOOR = 1024  # bytes — an empty SQLite header is ~0 B; a real DB is KB+


def _score_profile_warmth(profile_dir: str) -> dict:
    """Inspect an on-disk Chrome profile dir and return a warmth assessment.

    Scoring signals (all best-effort, never raises → score 0.0 on any error):
      (1) Default/Cookies OR Default/Network/Cookies present + size > floor → +big weight
      (2) Default/Login Data present (device-bound Google login material)    → +weight
      (3) Local State present with an os_crypt key (device binding)          → +weight
      (4) cookies_snapshot.json cookie count (reuses _cookie_count_from_snapshot) → scaled
      (5) recency: max mtime of Cookies / Login Data                         → tie-breaker
      (6) .ej_last_good marker (confirmed-authed teardown, written by U1b)   → decisive bonus
      (7) .ej_cold marker (temp throwaway profile, written by U1c)           → forced-low score

    RANKING CONTRACT (required by _rank_profiles_by_warmth below):
      A fresh/empty profile (no Cookies DB, no Login Data, no Local State) MUST
      score strictly LOWER than any profile with a populated Cookies DB.
      A .ej_cold-marked profile MUST score below any warm profile regardless of
      seeded cookies.

    Returns dict with keys:
      score               float   composite warmth score (higher = warmer)
      has_cookies_db      bool    Cookies file present + non-trivially sized
      has_login_data      bool    Login Data file present
      has_local_state     bool    Local State with os_crypt key
      cookie_snapshot_count int  count from cookies_snapshot.json (or 0)
      recency_mtime       float  max mtime of key files (0.0 if none)
      last_good           bool   .ej_last_good marker present
      reasons             list   human-readable signals found
    """
    try:
        result = _score_profile_warmth_impl(profile_dir)
    except Exception:
        result = {
            "score": 0.0,
            "has_cookies_db": False,
            "has_login_data": False,
            "has_local_state": False,
            "cookie_snapshot_count": 0,
            "recency_mtime": 0.0,
            "last_good": False,
            "reasons": ["error: exception during scoring"],
        }
    return result


def _score_profile_warmth_impl(profile_dir: str) -> dict:
    """Inner implementation — called only by _score_profile_warmth (which wraps in try/except)."""
    import json as _json

    reasons: list = []
    score: float = 0.0

    # (7) .ej_cold marker — temp/throwaway profile; force score below any warm profile.
    cold_marker = os.path.join(profile_dir, ".ej_cold")
    if os.path.exists(cold_marker):
        return {
            "score": 0.0,
            "has_cookies_db": False,
            "has_login_data": False,
            "has_local_state": False,
            "cookie_snapshot_count": 0,
            "recency_mtime": 0.0,
            "last_good": False,
            "reasons": ["cold: .ej_cold marker present — temp/throwaway profile"],
        }

    # (1) Cookies DB
    cookies_paths = [
        os.path.join(profile_dir, "Default", "Cookies"),
        os.path.join(profile_dir, "Default", "Network", "Cookies"),
    ]
    has_cookies_db = False
    recency_mtime = 0.0
    for cp in cookies_paths:
        try:
            st = os.stat(cp)
            if st.st_size > _COOKIES_DB_FLOOR:
                has_cookies_db = True
                score += 50.0  # big weight
                recency_mtime = max(recency_mtime, st.st_mtime)
                reasons.append(f"cookies_db: {cp} ({st.st_size} bytes)")
                break
        except OSError:
            pass

    # (2) Login Data
    login_data = os.path.join(profile_dir, "Default", "Login Data")
    has_login_data = False
    try:
        st = os.stat(login_data)
        if st.st_size > 0:
            has_login_data = True
            score += 20.0
            recency_mtime = max(recency_mtime, st.st_mtime)
            reasons.append(f"login_data: {st.st_size} bytes")
    except OSError:
        pass

    # (3) Local State with os_crypt key
    local_state_path = os.path.join(profile_dir, "Local State")
    has_local_state = False
    try:
        with open(local_state_path, encoding="utf-8", errors="replace") as _f:
            ls_data = _json.loads(_f.read())
        if isinstance(ls_data, dict) and "os_crypt" in ls_data:
            has_local_state = True
            score += 15.0
            reasons.append("local_state: os_crypt key present")
    except Exception:
        pass

    # (4) cookies_snapshot.json count (reuse existing _cookie_count_from_snapshot)
    snap_path = os.path.join(profile_dir, "cookies_snapshot.json")
    cookie_snapshot_count = _cookie_count_from_snapshot(snap_path)
    if cookie_snapshot_count > 0:
        # Scale: 0.1 pts/cookie up to cap of 10.0 so a warm snap helps but never
        # dominates over a real Cookies DB.
        snap_score = min(10.0, cookie_snapshot_count * 0.1)
        score += snap_score
        reasons.append(f"cookie_snapshot: {cookie_snapshot_count} cookies (+{snap_score:.1f})")

    # (5) recency tie-breaker — already tracked above; no extra score contribution
    #     (used as secondary sort key in _rank_profiles_by_warmth)

    # (6) .ej_last_good marker — confirmed authed teardown → decisive bonus
    last_good_marker = os.path.join(profile_dir, ".ej_last_good")
    last_good = os.path.exists(last_good_marker)
    if last_good:
        score += 30.0
        reasons.append("last_good: .ej_last_good marker present (confirmed-authed)")
        try:
            recency_mtime = max(recency_mtime, os.stat(last_good_marker).st_mtime)
        except OSError:
            pass

    return {
        "score": score,
        "has_cookies_db": has_cookies_db,
        "has_login_data": has_login_data,
        "has_local_state": has_local_state,
        "cookie_snapshot_count": cookie_snapshot_count,
        "recency_mtime": recency_mtime,
        "last_good": last_good,
        "reasons": reasons,
    }


def _rank_profiles_by_warmth(profile_dirs: list) -> list:
    """Return profile_dirs paired with their _score_profile_warmth() results,
    sorted DESCENDING by (score, recency_mtime) with a STABLE deterministic
    final tie-break on the dir's index in the INPUT order.

    This is what U1b iterates to cascade instance→instance down the warmth
    ranking; it must be total-order deterministic (equal warmth never returns
    a nondeterministic order).

    Returns: list of (profile_dir: str, warmth: dict) tuples, best first.
    """
    scored = []
    for idx, d in enumerate(profile_dirs):
        warmth = _score_profile_warmth(d)
        # Sort key: (score DESC, recency DESC, input_index ASC) for total order.
        # Negate score + recency_mtime so Python's ascending sort gives DESC.
        sort_key = (-warmth["score"], -warmth["recency_mtime"], idx)
        scored.append((sort_key, d, warmth))
    scored.sort(key=lambda t: t[0])
    return [(d, w) for (_k, d, w) in scored]


# ── Persistent profile pool ───────────────────────────────────────────────────
# Auto-routed pool of persistent (stays-logged-in) Chrome profiles. The launcher
# leases the next FREE slot to whichever instance needs a browser; the Chrome
# SingletonLock acquired at launch IS the lease and releases on context close.
# Reuses _profile_lock_state / _clear_stale_profile_lock (the existing lock helpers).
def _pool_size() -> int:
    """Number of persistent slots in the pool (default 5; min 1)."""
    try:
        return max(1, int(os.getenv("STEALTH_PROFILE_POOL_SIZE", "5")))
    except ValueError:
        return 5


def _workspace_root() -> Optional[str]:
    """Return a per-workspace pool root when STEALTH_POOL_PER_WORKSPACE=1, else None.

    When the flag is on, each distinct working directory (or explicit
    ENTERJOBS_WORKSPACE) gets its own pool tree under
    data_dir()/cookie_pools/<safe_key>/ so parallel auto-apply instances
    running from different directories never share pool slots.

    Returns None when:
      - STEALTH_POOL_PER_WORKSPACE is not set or is "0"/"false" (legacy
        single-tree behaviour — unchanged)
      - app_paths is unavailable (dev fallback path: the caller falls through
        to the legacy _pool_root calculation)

    Does NOT affect explicit STEALTH_PROFILE_DIR overrides or
    STEALTH_PROFILE_POOL_DIR overrides; those are tested first by callers.
    """
    if os.getenv("STEALTH_POOL_PER_WORKSPACE", "0").strip().lower() in (
        "0", "false", "no", "off", ""
    ):
        return None
    if not _APP_PATHS_AVAILABLE:
        return None
    import hashlib as _hashlib
    workspace = (
        os.getenv("ENTERJOBS_WORKSPACE", "").strip()
        or os.getcwd()
    )
    # Produce a short, filesystem-safe key: first 16 hex chars of sha256.
    safe_key = _hashlib.sha256(workspace.encode("utf-8", errors="replace")).hexdigest()[:16]
    root = str(_app_paths.data_dir() / "cookie_pools" / safe_key)
    return root


def _pool_root() -> str:
    """Root dir holding the extra (slot_2..N) persistent pool profiles.

    Resolution order (first match wins):
      1. STEALTH_PROFILE_POOL_DIR env override — explicit caller-set path
      2. STEALTH_POOL_PER_WORKSPACE=1 — per-workspace subtree under data_dir()
      3. Legacy default — sibling of the default chrome_profile dir
    """
    explicit = os.getenv("STEALTH_PROFILE_POOL_DIR", "").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    ws = _workspace_root()
    if ws is not None:
        return ws
    return os.path.abspath(os.path.expanduser(
        os.path.join(os.path.dirname(_DEFAULT_PROFILE_DIR), "chrome_profile_pool")
    ))


def _pool_slots() -> list:
    """Ordered slot dirs. Slot 1 IS the existing default profile (so current logins
    carry over); slots 2..N are fresh persistent dirs under the pool root."""
    slots = [_DEFAULT_PROFILE_DIR]
    root = _pool_root()
    for i in range(2, _pool_size() + 1):
        slots.append(os.path.join(root, f"slot_{i}"))
    return slots


# ── U1b: Cross-process atomic lease helpers ───────────────────────────────────
# The bug: each apply run is a SEPARATE OS process (main.js spawns run_json.py,
# which spawns its own stdio-MCP stealth_browser.py; BrowserPool is a per-process
# singleton).  An in-process set/Lock CANNOT exclude a sibling process — today the
# 2nd process sees the #1 warm slot's OS SingletonLock as 'free' (Chrome only takes
# SingletonLock at LAUNCH, AFTER _lease_pool_slot returns), both processes lease #1,
# then instance-2 collides at launch and drops to a fresh EMPTY temp profile.
#
# FIX: a REAL cross-process lease taken AT LEASE TIME via an atomic on-disk marker.
# The atomic os.open(O_CREAT|O_EXCL) is the cross-process mutex — works on
# Windows + macOS, no fcntl/flock/threading needed.  import os already present.
# NOTE: the old in-process set / Lock design is deliberately absent — that approach
# was per-process-only and could not exclude a sibling process.

def _try_claim_lease(slot: str) -> bool:
    """Atomically claim a cross-process .ej_lease marker in *slot*.

    Uses os.open(O_CREAT|O_EXCL|O_WRONLY) as the mutex — the exclusive create is
    atomic on both macOS and Windows (no fcntl/flock needed; no threading.Lock
    needed — the marker lives on disk and is visible cross-process).

    On SUCCESS: the marker is written with str(os.getpid()); returns True.
    On FileExistsError: reads the existing pid and checks _pid_alive():
      - DEAD pid → unlinks the stale marker and retries the O_EXCL create ONCE
        (reclaim); returns True on success.
      - LIVE pid → the slot is held by a running sibling; returns False.
    Any other error → returns False (fail-closed).
    """
    lease_path = os.path.join(slot, ".ej_lease")
    for _attempt in range(2):  # up to two tries: first try + one stale-reclaim retry
        try:
            fd = os.open(lease_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode())
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            # Marker already exists — check if the holder is still alive.
            try:
                with open(lease_path, "r") as _f:
                    _raw = _f.read().strip()
                _holder_pid = int(_raw)
            except Exception:
                # Cannot read/parse — treat as live (fail-closed).
                return False
            if _holder_pid == os.getpid():
                # Idempotent re-claim: THIS process already holds the marker
                # (switch_session claims first, then the pinned relaunch
                # re-claims the same dir).  Not a sibling — treat as held.
                return True
            if _pid_alive(_holder_pid):
                return False  # live sibling holds this slot
            # Dead PID — stale marker; unlink and retry the O_EXCL create.
            try:
                os.unlink(lease_path)
            except FileNotFoundError:
                pass  # concurrent reclaim race — retry create anyway
            except OSError:
                return False  # cannot unlink → fail-closed
            # Loop back for the retry.
        except OSError:
            return False  # unexpected error — fail-closed
    return False  # both attempts exhausted


def _release_pool_slot(profile_dir: str) -> None:
    """Unlink the cross-process .ej_lease marker for *profile_dir* (best-effort,
    idempotent).  Called from teardown whenever a pool slot's context closes so the
    freed profile returns to the available set for any sibling process to re-rank
    and re-claim.  On CRASH (teardown skipped) the dead-PID reclaim in
    _try_claim_lease handles the stranded marker automatically."""
    if not profile_dir:
        return
    lease_path = os.path.join(profile_dir, ".ej_lease")
    try:
        os.unlink(lease_path)
    except FileNotFoundError:
        pass  # already gone — idempotent
    except OSError as _e:
        logger.debug("BrowserPool: _release_pool_slot: could not unlink %s: %s", lease_path, _e)


def _mark_profile_last_good(profile_dir: str) -> None:
    """Write a .ej_last_good marker in *profile_dir* to signal a confirmed-authed
    teardown.  U1a's _score_profile_warmth() gives this a decisive scoring bonus so
    the profile re-enters the warmth ranking at the top on the next run.
    Best-effort (never raises); called only when the closing context is provably the
    authed warm one (guard: profile_dir == self._persistent_profile_dir and the
    pool slot was leased via the cross-process cascade)."""
    if not profile_dir:
        return
    marker = os.path.join(profile_dir, ".ej_last_good")
    try:
        with open(marker, "w") as _f:
            _f.write(str(os.getpid()))
    except OSError as _e:
        logger.debug("BrowserPool: _mark_profile_last_good: could not write %s: %s", marker, _e)


def _sweep_stale_leases() -> dict:
    """Global stale-lease sweep — the 'all parents dead → reset' guardrail.

    Enumerates every pool slot from _pool_slots() and checks each
    <slot>/.ej_lease marker that exists.  For each marker:
      • PID DEAD  → unlink the marker (profile re-enters the available set).
                    When _profile_lock_state(slot) also returns 'dead', also
                    call _clear_stale_profile_lock(slot) so the stale OS
                    SingletonLock from the same dead instance is cleared too.
      • PID ALIVE → leave the marker untouched (anti-theft rule: a live-PID
                    marker belongs to a running sibling instance's session;
                    unlinking it would let another process steal that session).

    SEMANTICS:
      All dead   → all markers cleared (pool fully reset).
      Some alive → only dead markers cleared; every live holder is preserved.

    Idempotent + best-effort: each marker op is wrapped in try/except;
    FileNotFoundError is silently ignored (marker vanished between listdir
    and unlink — a concurrent sibling freed it first).  Never raises — a
    sweep failure must not crash bootstrap.

    Returns a small summary dict for observability / selftest assertions:
      {'swept': [<slots cleared>], 'preserved_live': [<slots kept>],
       'checked': <N>}

    CALL SITE: invoked at BrowserPool.__init__ bootstrap so a fresh process
    starts from a clean, un-hostage'd pool.  Any markers stranded by a
    previously-crashed run whose PID is now dead are cleared before the new
    run leases.  May also run opportunistically before a warmth-rank lease scan
    in _lease_pool_slot (cheap prune) — but the bootstrap call is REQUIRED.

    Augment-only: pure orchestration over the EXISTING _pool_slots /
    _pid_alive / _profile_lock_state / _clear_stale_profile_lock primitives +
    os.unlink of .ej_lease marker files of ALREADY-dead PIDs only.
    import os is already present.  NO threading / subprocess / process kill.
    """
    swept: list = []
    preserved_live: list = []
    checked: int = 0

    try:
        slots = _pool_slots()
    except Exception:
        return {"swept": swept, "preserved_live": preserved_live, "checked": 0}

    for slot in slots:
        lease_path = os.path.join(slot, ".ej_lease")
        try:
            if not os.path.exists(lease_path):
                continue
            checked += 1
            # Read the PID written by _try_claim_lease.
            try:
                with open(lease_path, "r") as _f:
                    pid_str = _f.read().strip()
                holder_pid = int(pid_str)
            except (OSError, ValueError):
                # Unreadable / malformed marker — treat as stale (dead-PID
                # semantics: can't prove it's alive, so it's safe to reclaim).
                holder_pid = -1  # sentinel: not alive

            if holder_pid > 0 and _pid_alive(holder_pid):
                # Live sibling holds this lease — preserve it untouched.
                preserved_live.append(slot)
                continue

            # Dead PID (or unreadable marker) → reclaim.
            try:
                os.unlink(lease_path)
                swept.append(slot)
                logger.debug(
                    "BrowserPool: _sweep_stale_leases: unlinked stale .ej_lease "
                    "for dead pid=%s at %s",
                    holder_pid,
                    slot,
                )
            except FileNotFoundError:
                # A concurrent sibling already freed it — idempotent.
                swept.append(slot)
            except OSError as _e:
                logger.debug(
                    "BrowserPool: _sweep_stale_leases: could not unlink %s: %s",
                    lease_path,
                    _e,
                )

            # Also clear a stale OS SingletonLock from the same dead instance.
            try:
                lock_state = _profile_lock_state(slot)
                if lock_state == "dead":
                    _clear_stale_profile_lock(slot)
            except Exception as _e2:
                logger.debug(
                    "BrowserPool: _sweep_stale_leases: _clear_stale_profile_lock "
                    "failed for %s: %s",
                    slot,
                    _e2,
                )

        except Exception as _outer:
            logger.debug(
                "BrowserPool: _sweep_stale_leases: unexpected error for slot %s: %s",
                slot,
                _outer,
            )

    logger.debug(
        "BrowserPool: _sweep_stale_leases complete — swept=%d preserved_live=%d checked=%d",
        len(swept),
        len(preserved_live),
        checked,
    )
    return {"swept": swept, "preserved_live": preserved_live, "checked": checked}


def _lease_pool_slot() -> Optional[str]:
    """Return the best CURRENTLY-AVAILABLE warm profile slot, cascading across
    separate OS processes — instance-1 (process A) gets the #1 warm profile, a
    concurrent instance-2 (process B, a DIFFERENT run_json.py→stealth_browser.py
    subprocess) gets #2, instance-3 gets #3, … down the warmth ranking — NEVER
    double-leasing one profile.

    THE BUG KILLED: each apply run is a separate OS process; an in-process set or
    threading.Lock cannot exclude a sibling process.  Chrome only takes its
    SingletonLock at LAUNCH (after this function returns), so the old first-free-
    slot scan let two processes both see slot-1 as 'free' and race to launch on it.
    The 2nd process would collide at launch and fall to a fresh EMPTY temp profile.
    The fix is an atomic cross-process .ej_lease marker taken AT LEASE TIME
    (os.open O_CREAT|O_EXCL — the exclusive create is the cross-process mutex;
    works on macOS + Windows, no fcntl/flock/threading.Lock needed).

    Algorithm:
      (1) Enumerate _pool_slots(); rank via _rank_profiles_by_warmth() — deterministic
          total order (score, recency_mtime, input index).
      (2) Iterate in warmth-rank order.  For each candidate:
          (a) Gate on SingletonLock: 'live'/'unknown' → EXCLUDE (fail-closed, never
              seize a running instance's dir); 'dead' → reclaim via
              _clear_stale_profile_lock(); 'free' → proceed.
          (b) Attempt atomic .ej_lease claim via _try_claim_lease().  If the
              SingletonLock gate passed but .ej_lease claim fails (live sibling
              grabbed the slot concurrently after the lock check), release any
              .ej_lease we may have created and cascade to the next-best.
          If both gates pass → THIS IS THE LEASE.  Record it and return the slot.
      (3) Return None only when every warm slot is concurrently live-locked or
          live-leased.  The caller's temp fallback is the TRUE last resort.

    Augment-only: temp fallback (caller, unchanged) and pool isolation preserved;
    explicit STEALTH_PROFILE_DIR path still bypasses the pool entirely and wins.
    """
    slots = _pool_slots()
    for slot in slots:
        try:
            os.makedirs(slot, exist_ok=True)
        except OSError:
            continue

    ranked = _rank_profiles_by_warmth(slots)

    # Two-pass strategy: warmth-score distinguishes "warm pool slots" from
    # "cold/empty dirs".  The semantics differ:
    #
    #   WARM slots (score > 0): cascade in warmth-rank order via .ej_lease.  Any
    #     warm slot whose .ej_lease is held by a live sibling is skipped; try the
    #     next warm slot.  When ALL warm slots fail the .ej_lease gate (every warm
    #     profile is under sibling contention), return None — don't hand a cold dir
    #     to this run.  A warm slot will free when the sibling finishes.
    #
    #   COLD/zero-warmth slots (score == 0): only try these when NO warm slot
    #     was .ej_lease-blocked by a live sibling (i.e., all exclusions were
    #     OS-lock-based — a real Chrome session holds those warm dirs, not a sibling
    #     stealth process).  In that case, cascading continues to cold dirs so this
    #     run still gets a usable profile rather than failing entirely.
    #
    # This correctly handles:
    #   • instance-2 gets WARM2 when instance-1 holds WARM1 (sibling cascade within
    #     warm slots works — one .ej_lease failure does NOT short-circuit).
    #   • instance-3 gets None when WARM1+WARM2 both .ej_lease'd by live siblings
    #     (cold dir NOT returned — all warm contended by siblings).
    #   • cold-dir IS returned when warm slots are OS-locked by real Chrome sessions
    #     (different exclusion kind: no .ej_lease, just OS lock 'live').

    warm_sibling_blocked = False  # True when ≥1 warm slot failed via live .ej_lease

    # First pass: warm slots only (score > 0), in warmth-rank order.
    for slot, _warmth in ranked:
        if _warmth["score"] <= 0.0:
            continue  # skip cold/zero-warmth slots in the warm pass

        # (2a) SingletonLock gate — fail-closed: never seize a live/ambiguous dir.
        state = _profile_lock_state(slot)
        if state in ("live", "unknown"):
            continue  # occupied or ambiguous — cascade to next (OS-lock exclusion)
        if state == "dead":
            _clear_stale_profile_lock(slot)  # crash-recovery reclaim (existing behaviour)

        # (2b) Atomic cross-process .ej_lease claim.
        if not _try_claim_lease(slot):
            # A live sibling stealth_browser.py process holds the .ej_lease for
            # this warm slot.  Record the contention and cascade to next warm slot.
            # (_try_claim_lease returns False without creating a marker in the
            # live-pid path, and unlinks any stale marker it encountered.)
            warm_sibling_blocked = True
            continue  # cascade to next-best warm slot

        # Both gates passed — this process owns the lease.
        return slot

    if warm_sibling_blocked:
        # At least one warm slot was held by a live sibling stealth process.
        # Return None so the caller creates a fresh isolated temp profile — a warm
        # slot will free when the sibling finishes, so don't burn a cold dir.
        return None

    # Second pass: cold/zero-warmth slots (score == 0).  Only reached when:
    #   • No warm slot succeeded (all OS-locked by real Chrome OR none exist), AND
    #   • No warm slot was sibling-.ej_lease-blocked (if it were, we'd have
    #     returned None above).
    # Try cold dirs in warmth-rank order (stable deterministic — keeps input index
    # tie-break from _rank_profiles_by_warmth).
    for slot, _warmth in ranked:
        if _warmth["score"] > 0.0:
            continue  # already tried in first pass

        state = _profile_lock_state(slot)
        if state in ("live", "unknown"):
            continue
        if state == "dead":
            _clear_stale_profile_lock(slot)

        if _try_claim_lease(slot):
            return slot

    return None  # all slots exhausted → caller uses temp fallback


def _wipe_stale_fallback_profiles() -> None:
    """Remove orphaned throwaway fallback profiles (stealth_profile_fallback_*) from the
    system temp dir whose Chrome lock is provably reclaimable. Best-effort hygiene.

    Fail-closed: delete ONLY dirs whose state is 'free' (no lock) or 'dead' (pid
    parsed + provably not alive). NEVER touch a 'live' dir (in use) OR an
    'unknown' dir (unparseable lock — could belong to a running instance); the
    old '!= "live"' predicate wrongly swept 'unknown'-locked dirs."""
    import tempfile as _tf, glob as _glob, shutil as _shutil
    try:
        for d in _glob.glob(os.path.join(_tf.gettempdir(), "stealth_profile_fallback_*")):
            try:
                if os.path.isdir(d) and _profile_lock_state(d) in ("free", "dead"):
                    # A throwaway profile someone actually LOGGED INTO is data, not trash:
                    # keep it under profiles/rescued_<stamp>/ (attach_profile can adopt it).
                    if profile_cookie_count(d) >= 10:
                        # unique per source dir: two rescues in the same second must never overwrite each other
                        dst = os.path.join(profiles_root(), "rescued_" + time.strftime("%Y%m%d_%H%M%S")
                                           + "_" + os.path.basename(d.rstrip("/")).replace("stealth_profile_fallback_", ""))
                        while os.path.exists(dst):
                            dst += "x"
                        try:
                            copy_profile_dir(d, dst)
                            logger.warning("BrowserPool: rescued logged-in fallback profile %s -> %s", d, dst)
                        except Exception as e:
                            logger.warning("BrowserPool: could not rescue %s (%s); leaving it in place", d, e)
                            continue
                    _shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
    except Exception:
        pass


# ── Named profiles / launch registry / CDP attach (2026-09-03) ────────────────
# Per-directory named profiles live under <data_dir>/profiles/<name>/ so one workspace
# can hold isolated logins ("work", "school") and switch between them. Every launch also
# gets a loopback --remote-debugging-port and is recorded in profiles/registry.json so a
# wedged driver can be recovered by re-attaching over CDP (attach_pid). Everything here is
# additive: STEALTH_DEBUG_PORT=0 and STEALTH_BLOCK_CHROME_SIGNIN=0 restore the old launch
# byte-for-byte, and with no profiles/default.json the old profile resolution runs unchanged.
# lock/handshake names come from the host (they include Windows' `lockfile`);
# the cache dirs are the same on every OS.
_PROFILE_COPY_EXCLUDES = _host.copy_lock_names() + (
                          "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache",
                          "GraphiteDawnCache", "component_crx_cache", "extensions_crx_cache")


def _env_flag(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "no", "off", "")


def _block_chrome_signin() -> bool:
    return _env_flag("STEALTH_BLOCK_CHROME_SIGNIN")


def _debug_port_enabled() -> bool:
    return _env_flag("STEALTH_DEBUG_PORT")


def profiles_root() -> str:
    """<data_dir>/profiles — the per-directory home of named profiles (created if missing)."""
    base = os.getenv("ENTERJOBS_DATA_DIR", "").strip() or os.path.dirname(_DEFAULT_PROFILE_DIR)
    p = os.path.join(os.path.abspath(os.path.expanduser(base)), "profiles")
    os.makedirs(p, exist_ok=True)
    return p


def registry_path() -> str:
    return os.path.join(profiles_root(), "registry.json")


def default_profile_path() -> str:
    return os.path.join(profiles_root(), "default.json")


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def detect_profile_directory(user_data_dir: str) -> Optional[str]:
    """Which Chrome sub-profile inside this user-data-dir holds the account. Chrome's enterprise
    "Set up a work profile" flow moves a managed account out of Default into "Profile 1" and records
    it as last_used; relaunching on Default would come up signed out. Returns None for plain Default."""
    ls = _read_json(os.path.join(user_data_dir, "Local State"), {}) or {}
    pr = ls.get("profile", {}) or {}
    # A sub-profile Chrome retired (managed-account sign-out) is listed here and nuked on its next
    # start — never launch on it (2026-09-03 field result: "Profile 1" after the account was stripped).
    deleted = set((ls.get("profiles") or {}).get("profile_basenames_deleted") or [])
    order = [p for p in (pr.get("profiles_order") or []) if p not in deleted]
    cand = pr.get("last_used")
    if not cand or cand in deleted:
        cand = order[0] if len(order) == 1 else None
    if cand and cand != "Default" and os.path.isdir(os.path.join(user_data_dir, cand)):
        return cand
    return None


def prefs_hold_account(prefs: dict) -> bool:
    """True when a Chrome Preferences dict already carries a Google account: an AccountTrackerService
    entry (account_info), a primary-account id, or a refresh-token receipt. Such a profile is Chrome's
    to manage — the sign-in block must not be written into it (see _mark_profile_clean)."""
    if not isinstance(prefs, dict):
        return False
    if prefs.get("account_info"):
        return True
    gs = (prefs.get("google") or {}).get("services") or {}
    if any(gs.get(k) for k in ("account_id", "last_account_id", "last_gaia_id", "last_signed_in_username")):
        return True
    return bool((gs.get("signin") or {}).get("REFRESH_TOKEN_RECEIVED"))


def named_cookie_json_path(name: str) -> str:
    """profiles/<name>.cookies.json — the decrypted, durable form of a named profile's login."""
    return os.path.join(profiles_root(), f"{name}.cookies.json")


def cookies_missing_from(live: list, saved: list) -> list:
    """The saved cookies whose (domain, path, name) is absent from the live jar — the merge rule for
    re-importing profiles/<name>.cookies.json: a signed-out jar gets the whole login back, a live
    login never has a fresher (rotating) value overwritten by an older export."""
    def key(c):
        return ((c.get("domain") or "").lstrip(".").lower(), c.get("path") or "/", c.get("name"))
    have = {key(c) for c in (live or [])}
    return [c for c in (saved or []) if c.get("name") and key(c) not in have]


def write_named_cookie_json(name: str, cookies: list) -> Optional[str]:
    """Persist a named profile's cookies as profiles/<name>.cookies.json (mode 600, atomic, one .bak
    kept). Refuses to replace a richer file with a much poorer jar (fewer than half its entries): a
    cookie table Chrome razed after a bad relaunch must never clobber the durable login. Returns the
    path written, or None (refused / failed). Never raises."""
    if not name or cookies is None:
        return None
    import shutil
    path = named_cookie_json_path(name)
    try:
        if os.path.exists(path):
            old = _read_json(path, []) or []
            if len(old) >= 10 and len(cookies) < len(old) / 2:
                logger.warning("BrowserPool: keeping %s (%d cookies); live jar has only %d",
                               path, len(old), len(cookies))
                return None
            shutil.copy2(path, path + ".bak")
        # (host: owns the atomic owner-only write — the 0o600 mode bits are real
        # on POSIX and cosmetic on NTFS, which has none.)
        return _host.secure_write_json(path, cookies)
    except Exception as e:
        logger.debug("BrowserPool: write_named_cookie_json skipped (%s)", e)
        return None


# ── Chrome-UI-layer dialogs (2026-09-03 round 3) ──────────────────────────────
# Chrome's own WebUI dialogs — "Sign in to Chrome? Set up a work profile", the managed-account
# "Your organization will manage this profile" notice, sync confirmation, profile customization… —
# are NOT pages of the Playwright context (the driver never sees them, screenshots miss them), but
# they ARE page targets on the loopback DevTools port. list_cdp_targets + classify_chrome_dialogs
# find them with one local HTTP call; read_chrome_dialogs / click_chrome_dialog_button use a
# short-lived second Playwright client over CDP (the technique of profile_upgrade/click_dialog.py).
CHROME_DIALOG_URLS = (
    "chrome://managed-user-profile-notice/",
    "chrome://enterprise-profile-welcome/",
    "chrome://signin-dice-web-intercept.top-chrome/",
    "chrome://sync-confirmation/",
    "chrome://signin-email-confirmation/",
    "chrome://signin-reauth/",
    "chrome://profile-customization/",
    "chrome://intro/",
    "chrome://history-sync-optin/",
    "chrome://search-engine-choice/",
    "chrome://privacy-sandbox-dialog/",
    "chrome://profile-picker/",
)
# chrome:// pages that are ordinary tabs, never dialogs.
CHROME_TAB_WEBUI = frozenset((
    "newtab", "new-tab-page", "new-tab-page-third-party", "settings", "extensions", "history", "downloads",
    "bookmarks", "version", "about", "flags", "chrome-urls", "whats-new", "welcome", "policy", "management",
    "password-manager", "blank", "inspect", "crashes", "gpu", "media-engagement", "site-engagement",
))
# Buttons that end the web session for a managed account (the notice's "Use Chrome Without an Account").
DESTRUCTIVE_DIALOG_BUTTONS = ("cancel-button",)
DESTRUCTIVE_DIALOG_TEXT = ("without an account", "sign out", "remove", "delete", "don't sign in", "no thanks")


def list_cdp_targets(port: int, timeout: float = 3.0) -> list:
    """GET /json/list on the loopback DevTools port: plain HTTP, no Playwright, no effect on the driver."""
    import urllib.request
    with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/json/list", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def classify_chrome_dialogs(targets: list, open_tab_urls=()) -> list:
    """The page targets that are Chrome-UI dialogs: a known dialog WebUI (always), or any other chrome://
    page that is neither an ordinary tab WebUI nor a tab the driver already owns.
    Returns [{url, title, target_id, kind, known}]."""
    tabs = {u for u in (open_tab_urls or ()) if u}
    out = []
    for t in targets or []:
        if (t.get("type") or "") != "page":
            continue
        url = t.get("url") or ""
        if not url.startswith("chrome://"):
            continue
        base = url[len("chrome://"):].split("/")[0].split("?")[0].split("#")[0]
        known = any(url.startswith(k) for k in CHROME_DIALOG_URLS)
        if not known and (base in CHROME_TAB_WEBUI or url in tabs):
            continue
        out.append({"url": url, "title": t.get("title") or "", "target_id": t.get("id"), "kind": base, "known": known})
    return out


_DIALOG_READ_JS = r"""() => {
  const out = {title: document.title || '', text: '', buttons: []};
  const seen = new Set(); const texts = [];
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      const t = (el.tagName || '').toLowerCase();
      if (t === 'cr-button' || t === 'button' || t === 'cr-checkbox' || t === 'cr-radio-button') {
        out.buttons.push({tag: t, id: el.id || '', text: norm(el.innerText || el.textContent).slice(0, 80),
                          disabled: !!el.disabled, checked: (el.checked === undefined ? null : !!el.checked)});
      }
      if (t !== 'script' && t !== 'style' && t !== 'template') {
        // direct text nodes only: catches "Sign in to Chrome?" even when the element also has children
        const x = norm(Array.from(el.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join(' '));
        if (x && x.length < 300 && !seen.has(x)) { seen.add(x); texts.push(x); }
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  out.text = texts.join(' | ').slice(0, 1500);
  return out;
}"""

_DIALOG_CLICK_JS = r"""(arg) => {
  const want = (arg.button || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  let hit = null;
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      const t = (el.tagName || '').toLowerCase();
      if (!hit && (t === 'cr-button' || t === 'button')) {
        const id = (el.id || '').toLowerCase(); const tx = norm(el.innerText || el.textContent).toLowerCase();
        if (id === want || tx === want || (want.length >= 6 && tx.includes(want))) hit = el;
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  if (!hit) return {found: false};
  const info = {found: true, id: hit.id || '', text: norm(hit.innerText || hit.textContent).slice(0, 80), disabled: !!hit.disabled};
  if (arg.dry || hit.disabled) return Object.assign(info, {clicked: false});
  hit.click();
  return Object.assign(info, {clicked: true});
}"""


async def _with_cdp_dialog_pages(port: int, fn, timeout: float = 10.0):
    """Run fn(pages) against the chrome:// pages of a short-lived second Playwright client connected over
    CDP, then disconnect (never closes Chrome). Bounded; raises on timeout/connect failure."""
    from anti_detection.browser_compat import async_playwright

    async def _run():
        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{int(port)}")
            try:
                pages = [pg for ctx in browser.contexts for pg in ctx.pages if (pg.url or "").startswith("chrome://")]
                return await fn(pages)
            finally:
                try:
                    await browser.close()      # connect_over_cdp: disconnects only
                except Exception:
                    pass
        finally:
            try:
                await pw.stop()
            except Exception:
                pass
    return await asyncio.wait_for(_run(), timeout)


async def read_chrome_dialogs(port: int, urls=None, timeout: float = 10.0) -> list:
    """[{url, title, text, buttons:[{tag,id,text,disabled,checked}]}] for every Chrome-UI dialog page
    (or only those whose url is in `urls`). Read-only."""
    want = set(urls or ())

    async def _fn(pages):
        out = []
        for pg in pages:
            if want and pg.url not in want:
                continue
            try:
                info = await asyncio.wait_for(pg.evaluate(_DIALOG_READ_JS), 5)
            except Exception as e:
                info = {"title": "", "text": "", "buttons": [], "error": str(e)[:200]}
            info["url"] = pg.url
            out.append(info)
        return out
    return await _with_cdp_dialog_pages(port, _fn, timeout)


async def click_chrome_dialog_button(port: int, button: str, url: Optional[str] = None,
                                     force: bool = False, timeout: float = 10.0) -> dict:
    """Click a button of a Chrome-UI dialog by element id ("proceed-button") or visible text
    ("Continue as <NAME>"). Refuses buttons that end a managed account's web session (id in
    DESTRUCTIVE_DIALOG_BUTTONS or text in DESTRUCTIVE_DIALOG_TEXT) unless force=True.
    Returns {clicked, found, url, id, text, disabled, refused?, reason?}."""
    async def _fn(pages):
        cands = [pg for pg in pages if (not url or pg.url == url)]
        if not cands:
            return {"clicked": False, "found": False, "reason": "no Chrome-UI dialog page" + (f" at {url}" if url else "")}
        last = {"clicked": False, "found": False}
        for pg in cands:
            dry = await asyncio.wait_for(pg.evaluate(_DIALOG_CLICK_JS, {"button": button, "dry": True}), 5)
            if not dry.get("found"):
                last = {"clicked": False, "found": False, "url": pg.url, "reason": f"no button matching {button!r}"}
                continue
            bid = (dry.get("id") or "").lower(); btx = (dry.get("text") or "").lower()
            if not force and (bid in DESTRUCTIVE_DIALOG_BUTTONS or any(k in btx for k in DESTRUCTIVE_DIALOG_TEXT)):
                return {"clicked": False, "found": True, "refused": True, "url": pg.url, "id": dry.get("id"),
                        "text": dry.get("text"),
                        "reason": "this button ends the web session for a managed account (signs it out); "
                                  "pass force=True only if the user explicitly asked for it"}
            if dry.get("disabled"):
                return {"clicked": False, "found": True, "url": pg.url, "id": dry.get("id"), "text": dry.get("text"),
                        "disabled": True, "reason": "button is disabled"}
            res = await asyncio.wait_for(pg.evaluate(_DIALOG_CLICK_JS, {"button": button, "dry": False}), 5)
            res["url"] = pg.url
            return res
        return last
    return await _with_cdp_dialog_pages(port, _fn, timeout)


def profile_cookie_count(profile_dir: str) -> int:
    """Rows in <sub-profile>/Cookies (Default, or the managed sub-profile Chrome moved the account to).
    Read-only (immutable URI) so a live Chrome is never disturbed. 0 = none/absent, -1 = unreadable."""
    sub = detect_profile_directory(profile_dir) or "Default"
    # (host: owns the jar candidates — modern Chrome writes <sub>/Network/Cookies
    # and the legacy <sub>/Cookies is absent on Windows — and the temp-copy read
    # a live Chrome's exclusive share mode forces there.)
    return _host.cookie_count(profile_dir, sub)


def list_named_profiles() -> list:
    """[{name, dir, cookies, lock, is_default, registry}] for every entry under profiles_root()."""
    root = profiles_root()
    reg = registry()
    default_name = read_default_profile_name()
    out = []
    for entry in sorted(os.listdir(root)):
        d = os.path.join(root, entry)
        if not os.path.isdir(d):
            continue
        real = os.path.realpath(d)
        out.append({
            "name": entry,
            "dir": real,
            "symlink_to": real if os.path.islink(d) else None,
            "cookies": profile_cookie_count(real),
            "lock": _profile_lock_state(real),
            "is_default": entry == default_name,
            "registry": reg.get(real),
        })
    return out


def resolve_named_profile(name: str) -> Optional[str]:
    """Best directory for a profile name: profiles/<name> if it exists, else the <name>_* candidate
    with the MOST cookies (ties → most recently modified). None if nothing matches."""
    root = profiles_root()
    exact = os.path.join(root, name)
    if os.path.isdir(exact):
        return os.path.realpath(exact)
    import glob as _glob
    cands = [d for d in _glob.glob(os.path.join(root, f"{name}_*")) if os.path.isdir(d)]
    if not cands:
        return None
    cands.sort(key=lambda d: (profile_cookie_count(d), os.path.getmtime(d)), reverse=True)
    return os.path.realpath(cands[0])


def read_default_profile_name() -> Optional[str]:
    return (_read_json(default_profile_path(), {}) or {}).get("name") or None


def set_default_profile_name(name: Optional[str]) -> None:
    if name:
        _write_json_atomic(default_profile_path(), {"name": name, "set_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    elif os.path.exists(default_profile_path()):
        os.remove(default_profile_path())


def copy_profile_dir(src: str, dst: str) -> None:
    """Copy a Chrome profile dir without locks/caches. dst is replaced if it exists.
    (host: owns the copy, including the tolerance for files a live Chrome holds
    open with an exclusive share mode — [WinError 32] on Windows.)"""
    _host.copy_profile_dir(src, dst, _PROFILE_COPY_EXCLUDES)


def _iter_chrome_processes():
    """Yield (pid, argv list) for Chrome/Chromium MAIN processes (no --type= renderer/helper).
    (host: owns the process table and the no-psutil fallback, which is POSIX-only
    — `ps -ax` does not exist on Windows.)"""
    yield from _host.iter_chrome_processes()


def chrome_argv_for_pid(pid: int) -> list:
    for p, argv in _iter_chrome_processes():
        if p == int(pid):
            return list(argv)
    return []


def find_chrome_pid_for_profile(profile_dir: str) -> Optional[int]:
    """pid of the Chrome main process launched on this user-data-dir, or None."""
    return _host.chrome_pid_for_profile(profile_dir)


def _argv_value(argv: list, flag: str) -> Optional[str]:
    for a in argv:
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def _free_port() -> int:
    import socket as _socket
    s = _socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def registry() -> dict:
    return _read_json(registry_path(), {}) or {}


def record_launch(profile_dir: str, port: Optional[int], name: Optional[str],
                  profile_directory: Optional[str] = None) -> dict:
    """Remember pid/port/name for a launched profile so attach_pid can find it later. Best-effort."""
    reg = registry()
    real = os.path.realpath(profile_dir)
    pid = None
    for _ in range(10):                      # Chrome's main pid appears within a moment of launch
        pid = find_chrome_pid_for_profile(real)
        if pid:
            break
        time.sleep(0.2)
    entry = {"pid": pid, "port": port, "name": name, "profile_directory": profile_directory,
             "launched_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    reg[real] = entry
    try:
        _write_json_atomic(registry_path(), reg)
    except OSError as e:
        logger.debug("BrowserPool: registry write skipped (%s)", e)
    return entry


def _mark_profile_clean(profile_dir: str, subprofile: str = "Default") -> None:
    """Rewrite the profile's Preferences so Chrome does NOT auto-reopen tabs on
    next launch and does NOT show the 'Restore pages?' crash bubble.

    Sets profile.exit_type=Normal + exited_cleanly=true (suppress the bubble)
    and session.restore_on_startup=5 (open NTP — do NOT reopen last tabs; BS-2:
    natively restored tabs opened as a second window outside the CDP session).
    Login continuity rides COOKIES (snapshots + Chrome's own cookie DB) and
    restart_browser re-opens tracked tabs itself. Also applies the Chrome
    sign-in interception block (named-profile upgrade). Creates a minimal
    Preferences for a fresh profile; never raises."""
    prefs_path = os.path.join(profile_dir, subprofile, "Preferences")
    try:
        if os.path.exists(prefs_path):
            with open(prefs_path, "r", encoding="utf-8") as f:
                prefs = json.load(f)
        else:
            # Fresh profile: seed a minimal Preferences so the sign-in block below is in
            # force from the very first launch (Chrome merges what it needs on top).
            os.makedirs(os.path.dirname(prefs_path), exist_ok=True)
            prefs = {}
        # Named-profile upgrade (2026-09-03): stop Chrome's "Sign in to Chrome?" interception.
        # Web sign-in (accounts.google.com cookies) is untouched; only the browser-profile
        # sign-in/sync offer is disabled — that offer spawns a Chrome-level profile window the
        # Patchright driver cannot see and wedges the session. STEALTH_BLOCK_CHROME_SIGNIN=0 restores.
        if _block_chrome_signin():
            if prefs_hold_account(prefs):
                # 2026-09-03 field result: a profile that already holds a Google account (a web sign-in
                # Chrome captured, or a managed account moved into a sub-profile) must NOT be told
                # "sign-in disallowed" — Chrome then clears the primary account on profile init
                # (kSigninNotAllowedOnProfileInit) and, for a managed work profile, retires the whole
                # profile: cookies razed, directory scheduled for deletion, web session logged out.
                # Leave Chrome's own state alone, and remove the block if an earlier launch wrote it.
                sg = prefs.get("signin") or {}
                if sg.get("allowed") is False or sg.get("allowed_on_next_startup") is False:
                    sg.pop("allowed", None)
                    sg.pop("allowed_on_next_startup", None)
                    prefs["signin"] = sg
                    logger.info("BrowserPool: %s/%s holds an account; removed the sign-in block",
                                profile_dir, subprofile)
            else:
                prefs.setdefault("signin", {})
                prefs["signin"]["allowed"] = False
                prefs["signin"]["allowed_on_next_startup"] = False
        prefs.setdefault("profile", {})
        prefs["profile"]["exit_type"] = "Normal"
        prefs["profile"]["exited_cleanly"] = True
        prefs.setdefault("session", {})
        prefs["session"]["restore_on_startup"] = 5  # 5 = open NTP; do NOT restore last session
        tmp = prefs_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
        os.replace(tmp, prefs_path)
    except (OSError, ValueError) as e:
        logger.debug("BrowserPool: _mark_profile_clean skipped (%s)", e)


# ── UNIT K4: Windows shared os_crypt key-seed (cross-profile password decrypt) ──
#
# WHY: Chrome wraps every saved-password blob (Login Data.logins.password_value)
# with the per-profile os_crypt key stored in `<profile>/Local State`
# (os_crypt.encrypted_key).  On Windows that key is a random 256-bit AES key
# that Chrome DPAPI-wraps to the current Windows user on FIRST run of a fresh
# profile.  Because each of our pool profiles first-runs independently, each gets
# a DIFFERENT random os_crypt key → a password blob written under profile A is
# UNDECRYPTABLE under profile B, so the K1–K3 shared Login-Data store can't be
# cross-imported on Windows.  (macOS/Linux use a fixed Keychain/libsecret entry,
# so profiles there already share a key — this seam is Windows-only.)
#
# FIX: when we are about to create a BRAND-NEW profile (no Local State yet) on
# Windows with REAL Chrome, seed that profile's Local State with a SINGLE SHARED
# os_crypt key.  The shared raw key is derived/stored ONCE, DPAPI-wrapped, beside
# the shared Login-Data store in .session_cache/.  Every profile that first-runs
# through this seam adopts the same key → password blobs become cross-decryptable
# across our Windows profiles going forward.
#
# HARD GUARANTEES (do not weaken):
#   * No-op on any non-Windows platform (sys.platform check up front).
#   * No-op unless provenance == 'real' (bundled "Chrome for Testing" uses a
#     different os_crypt path; seeding it would corrupt its blobs).
#   * No-op when the profile ALREADY has a Local State — NEVER overwrite an
#     initialised profile (that reconciliation is UNIT K5's job, not ours).
#   * Windows-only imports (win32crypt / ctypes DPAPI) are FUNCTION-LOCAL, only
#     under the Windows branch — never at module top (frozen-safe, portable).
#   * Wrapped end-to-end — never raises to the caller; no key material logged.

def _shared_oscrypt_key_path() -> str:
    """Absolute path to the DPAPI-wrapped shared os_crypt key file.

    Lives beside the K1–K3 shared Login-Data store in the app data dir
    (.session_cache/ in dev; per-OS app-data when packaged).  Overridable via
    ENTERJOBS_OSCRYPT_KEY_FILE for tests / non-default deployments."""
    override = os.getenv("ENTERJOBS_OSCRYPT_KEY_FILE", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if _APP_PATHS_AVAILABLE:
        base = str(_app_paths.data_dir())
    else:
        base = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # job-search/
            ".session_cache",
        )
    return os.path.join(base, "os_crypt_key_shared.bin")


def _seed_shared_oscrypt_key(profile_dir: str, provenance: str) -> bool:
    """Windows-only: seed a NEW profile's Local State with the SHARED os_crypt key.

    Returns True only when a seed was actually written; False on every no-op
    (non-Windows, non-'real' provenance, profile already initialised, or any
    handled error).  NEVER raises — a failure here must never break a launch.

    Seams honoured:
      * sys.platform != 'win32'            → no-op (return False)
      * provenance != 'real'               → no-op (return False)
      * <profile_dir>/Local State exists   → no-op (return False) — K5 territory
    """
    # ── Gate 1: Windows only. ──────────────────────────────────────────────────
    if sys.platform != "win32":
        return False

    # ── Gate 2: real Chrome only (bundled uses a different os_crypt path). ──────
    # Reuse the shared-store's provenance predicate when available; fall back to a
    # literal equality check so this seam never hard-depends on the K1 module.
    try:
        from mcp_server.login_data_store import provenance_ok as _prov_ok  # type: ignore
    except Exception:
        try:
            from login_data_store import provenance_ok as _prov_ok  # type: ignore
        except Exception:
            def _prov_ok(p: str) -> bool:  # local fallback — identical semantics
                return p == "real"
    if not _prov_ok(provenance or ""):
        return False

    # ── Gate 3: never overwrite an initialised profile. ────────────────────────
    local_state_path = os.path.join(profile_dir, "Local State")
    try:
        if os.path.exists(local_state_path):
            # Profile already first-ran (has its own key). Reconciling an existing
            # key is K5's job — we must not touch it here.
            return False
    except OSError:
        return False

    # ── Windows-branch: function-local DPAPI imports ONLY here. ─────────────────
    try:
        import base64 as _b64
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes

        # DPAPI wrap/unwrap helpers (same-Windows-user only). Prefer pywin32's
        # win32crypt when present; fall back to a raw ctypes crypt32 binding so we
        # never hard-depend on pywin32 in the frozen build.
        def _dpapi_protect(raw: bytes) -> bytes:
            try:
                import win32crypt as _wc  # type: ignore
                return _wc.CryptProtectData(raw, None, None, None, None, 0)
            except Exception:
                return _crypt32_protect(raw)

        def _dpapi_unprotect(blob: bytes) -> bytes:
            try:
                import win32crypt as _wc  # type: ignore
                return _wc.CryptUnprotectData(blob, None, None, None, 0)[1]
            except Exception:
                return _crypt32_unprotect(blob)

        class _DATA_BLOB(_ctypes.Structure):
            _fields_ = [("cbData", _wintypes.DWORD),
                        ("pbData", _ctypes.POINTER(_ctypes.c_char))]

        def _make_blob(data: bytes) -> "_DATA_BLOB":
            buf = _ctypes.create_string_buffer(data, len(data))
            return _DATA_BLOB(len(data), _ctypes.cast(buf, _ctypes.POINTER(_ctypes.c_char)))

        def _read_blob(blob: "_DATA_BLOB") -> bytes:
            return _ctypes.string_at(blob.pbData, blob.cbData)

        def _crypt32_protect(raw: bytes) -> bytes:
            out = _DATA_BLOB()
            if not _ctypes.windll.crypt32.CryptProtectData(
                _ctypes.byref(_make_blob(raw)), None, None, None, None, 0,
                _ctypes.byref(out)
            ):
                raise OSError("CryptProtectData failed")
            try:
                return _read_blob(out)
            finally:
                _ctypes.windll.kernel32.LocalFree(out.pbData)

        def _crypt32_unprotect(blob: bytes) -> bytes:
            out = _DATA_BLOB()
            if not _ctypes.windll.crypt32.CryptUnprotectData(
                _ctypes.byref(_make_blob(blob)), None, None, None, None, 0,
                _ctypes.byref(out)
            ):
                raise OSError("CryptUnprotectData failed")
            try:
                return _read_blob(out)
            finally:
                _ctypes.windll.kernel32.LocalFree(out.pbData)

        # ── Get-or-create the shared raw key (DPAPI-wrapped at rest). ───────────
        key_file = _shared_oscrypt_key_path()
        raw_key: Optional[bytes] = None
        if os.path.isfile(key_file):
            try:
                with open(key_file, "rb") as f:
                    raw_key = _dpapi_unprotect(f.read())
                if not raw_key or len(raw_key) != 32:
                    raw_key = None  # corrupt/short → regenerate below
            except Exception:
                raw_key = None
        if raw_key is None:
            import os as _osrand
            raw_key = _osrand.urandom(32)  # fresh 256-bit AES os_crypt key
            try:
                os.makedirs(os.path.dirname(key_file), exist_ok=True)
                wrapped_at_rest = _dpapi_protect(raw_key)
                tmp = key_file + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(wrapped_at_rest)
                os.replace(tmp, key_file)
            except Exception as _e_store:
                # Could not persist the shared key → do NOT seed a one-off key we
                # can't reuse (that would DEFEAT sharing). Bail as a no-op.
                logger.debug("BrowserPool: K4 shared-key persist skipped (%s)",
                             type(_e_store).__name__)
                return False

        # ── Build Chrome's Local State value: base64("DPAPI" + DPAPI(raw_key)). ─
        wrapped_for_chrome = b"DPAPI" + _dpapi_protect(raw_key)
        encrypted_key_b64 = _b64.b64encode(wrapped_for_chrome).decode("ascii")

        # Merge into an existing (partial) Local State if one appeared, else write
        # a minimal one. We already know the file didn't exist at Gate 3; this is
        # belt-and-suspenders against a race and keeps any other keys intact.
        local_state: dict = {}
        try:
            if os.path.exists(local_state_path):
                with open(local_state_path, "r", encoding="utf-8") as f:
                    local_state = json.load(f) or {}
        except (OSError, ValueError):
            local_state = {}
        local_state.setdefault("os_crypt", {})
        local_state["os_crypt"]["encrypted_key"] = encrypted_key_b64

        os.makedirs(profile_dir, exist_ok=True)
        tmp_ls = local_state_path + ".tmp"
        with open(tmp_ls, "w", encoding="utf-8") as f:
            json.dump(local_state, f)
        os.replace(tmp_ls, local_state_path)

        logger.info(
            "BrowserPool: K4 seeded shared os_crypt key into new profile "
            "Local State (profile=%s)", profile_dir,
        )
        return True
    except Exception as e:
        # Never let a seed failure break a launch; no key material in the message.
        logger.debug("BrowserPool: K4 os_crypt key-seed skipped (%s)",
                     type(e).__name__)
        return False


# ── UNIT K5: One-time consolidation of existing fragmented Login-Data stores ──
#
# WHY: Before K4 was introduced, each pool profile accumulated saved passwords
# independently under its own os_crypt key (Windows) or the system Keychain
# (macOS/Linux).  K1–K3 wire a SHARED store so future logins are merged
# automatically on every close/restart.  But the HISTORICAL blobs that already
# live in each profile's "Default/Login Data" are still fragmented — every
# profile has a different subset of the user's real logins.
#
# FIX: on the FIRST launch after the K5 code ships, enumerate every known
# profile dir (default profile + pool slots) and UNION-merge their Login Data
# files into the shared store via login_data_store.consolidate_profiles().
# A marker file (.session_cache/login_data_consolidated.marker) ensures the
# consolidation runs EXACTLY ONCE and is idempotent on every subsequent launch.
#
# PLATFORM NOTES:
#   macOS/Linux — pure row-merge (os_crypt BLOBs are opaque at this layer;
#     the Keychain key is the same for all profiles of the same macOS user).
#   Windows — if an ALREADY-first-run profile's Local State carries an os_crypt
#     key that DIFFERS from the shared key, we must decrypt each blob with the
#     old profile key then re-encrypt it with the shared key before merging.
#     This Windows decrypt→re-encrypt sub-path uses function-local DPAPI imports
#     and is wrapped so a failure skips that profile (never loses an existing row).
#
# HARD GUARANTEES (do not weaken):
#   * Runs at most ONCE per installation (marker gate).
#   * Provenance-gated ('real' only) — bundled Chromium uses a different
#     os_crypt path; cross-merging would corrupt its blobs.
#   * Union-only — never deletes or overwrites a fresher row.
#   * Writes marker ONLY after a successful (exception-free) pass.
#   * All Windows DPAPI imports are FUNCTION-LOCAL — never at module top.
#   * Never raises to the caller — all failures are logged at DEBUG level.

def _k5_marker_path() -> str:
    """Absolute path to the one-time consolidation marker file.

    Lives in the same base dir as the shared Login-Data store.
    Overridable via ENTERJOBS_K5_MARKER_FILE for tests."""
    override = os.getenv("ENTERJOBS_K5_MARKER_FILE", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if _APP_PATHS_AVAILABLE:
        base = str(_app_paths.data_dir())
    else:
        base = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # job-search/
            ".session_cache",
        )
    return os.path.join(base, "login_data_consolidated.marker")


def _k5_shared_db_path() -> str:
    """Absolute path to the shared Login-Data SQLite store for K5.

    Mirrors the resolution in stealth_browser._snapshot_login_data and K3.
    Overridable via ENTERJOBS_LOGIN_SHARED_DB for tests."""
    override = os.getenv("ENTERJOBS_LOGIN_SHARED_DB", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    if _APP_PATHS_AVAILABLE:
        base = str(_app_paths.data_dir())
    else:
        base = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # job-search/
            ".session_cache",
        )
    return os.path.join(base, "login_data_shared.db")


def _k5_win_reencrypt_profile(profile_dir: str) -> bool:
    """Windows-only: for an already-first-run profile whose os_crypt key DIFFERS
    from the shared key, decrypt each saved password blob with the old profile key
    then re-encrypt it with the shared key, rewriting the Login Data in place.

    Returns True if the rewrite succeeded (or was not needed); False on any error
    that means the profile should be skipped.  Never raises.

    This function is called only from _run_k5_consolidation on Windows, guarded
    by provenance == 'real'.  The profile must have an existing Local State with
    a different os_crypt encrypted_key from the shared one.

    DPAPI imports are function-local (frozen-safe).
    """
    # Function-local Windows imports — never at module top.
    try:
        import base64 as _b64
        import ctypes as _ctypes
        from ctypes import wintypes as _wintypes
        import sqlite3 as _sqlite3
        import json as _json
        import shutil as _shutil
    except ImportError:
        return False

    # DPAPI helpers (same as K4).
    def _dpapi_protect(raw: bytes) -> bytes:
        try:
            import win32crypt as _wc  # type: ignore
            return _wc.CryptProtectData(raw, None, None, None, None, 0)
        except Exception:
            return _crypt32_protect(raw)

    def _dpapi_unprotect(blob: bytes) -> bytes:
        try:
            import win32crypt as _wc  # type: ignore
            return _wc.CryptUnprotectData(blob, None, None, None, 0)[1]
        except Exception:
            return _crypt32_unprotect(blob)

    class _DATA_BLOB(_ctypes.Structure):
        _fields_ = [("cbData", _wintypes.DWORD),
                    ("pbData", _ctypes.POINTER(_ctypes.c_char))]

    def _make_blob(data: bytes) -> "_DATA_BLOB":
        buf = _ctypes.create_string_buffer(data, len(data))
        return _DATA_BLOB(len(data), _ctypes.cast(buf, _ctypes.POINTER(_ctypes.c_char)))

    def _read_blob(b: "_DATA_BLOB") -> bytes:
        return _ctypes.string_at(b.pbData, b.cbData)

    def _crypt32_protect(raw: bytes) -> bytes:
        out = _DATA_BLOB()
        if not _ctypes.windll.crypt32.CryptProtectData(
            _ctypes.byref(_make_blob(raw)), None, None, None, None, 0,
            _ctypes.byref(out)
        ):
            raise OSError("CryptProtectData failed")
        try:
            return _read_blob(out)
        finally:
            _ctypes.windll.kernel32.LocalFree(out.pbData)

    def _crypt32_unprotect(blob: bytes) -> bytes:
        out = _DATA_BLOB()
        if not _ctypes.windll.crypt32.CryptUnprotectData(
            _ctypes.byref(_make_blob(blob)), None, None, None, None, 0,
            _ctypes.byref(out)
        ):
            raise OSError("CryptUnprotectData failed")
        try:
            return _read_blob(out)
        finally:
            _ctypes.windll.kernel32.LocalFree(out.pbData)

    try:
        # Read the profile's Local State to get its os_crypt key.
        local_state_path = os.path.join(profile_dir, "Local State")
        if not os.path.isfile(local_state_path):
            return True  # no Local State → brand-new (K4 handles these); skip cleanly

        with open(local_state_path, "r", encoding="utf-8") as f:
            local_state = _json.load(f)
        profile_enc_key_b64 = (local_state.get("os_crypt") or {}).get("encrypted_key", "")
        if not profile_enc_key_b64:
            return True  # no key entry → skip

        # Read the shared key.
        key_file = _shared_oscrypt_key_path()
        if not os.path.isfile(key_file):
            return True  # shared key not yet written — K4 will handle new profiles; skip

        shared_raw: Optional[bytes] = None
        try:
            with open(key_file, "rb") as f:
                shared_raw = _dpapi_unprotect(f.read())
            if not shared_raw or len(shared_raw) != 32:
                return True  # corrupt shared key → skip
        except Exception:
            return True

        # Decode the profile's DPAPI-wrapped key.
        try:
            profile_enc_bytes = _b64.b64decode(profile_enc_key_b64)
        except Exception:
            return True
        if not profile_enc_bytes.startswith(b"DPAPI"):
            return True  # not a DPAPI-wrapped key (unexpected format) → skip
        try:
            profile_raw = _dpapi_unprotect(profile_enc_bytes[5:])
        except Exception:
            return True  # can't unwrap profile key (different user?) → skip

        # If the profile key == shared key, no re-encryption needed.
        if profile_raw == shared_raw:
            return True

        # Different keys: decrypt each password blob under the profile key,
        # re-encrypt under the shared key, rewrite Login Data in place.
        login_data_path = os.path.join(profile_dir, "Default", "Login Data")
        if not os.path.isfile(login_data_path):
            return True

        # Backup first (same pattern as import_into_profile).
        import time as _time
        bak = f"{login_data_path}.bak-{int(_time.time())}"
        try:
            _shutil.copy2(login_data_path, bak)
        except Exception:
            return False  # backup failed → do not modify in place

        try:
            con = _sqlite3.connect(login_data_path, timeout=5.0)
            con.row_factory = _sqlite3.Row
            rows = con.execute(
                "SELECT rowid, password_value FROM logins WHERE password_value IS NOT NULL"
            ).fetchall()

            updates = []
            for row in rows:
                blob = bytes(row["password_value"])
                if not blob or not blob.startswith(b"v10") and not blob.startswith(b"v11"):
                    # Not an AES-GCM encrypted blob — skip (null, old-format, etc.)
                    updates.append((row["password_value"], row["rowid"]))
                    continue
                try:
                    # Chrome AES-GCM blob layout: 3-byte prefix (v10/v11) +
                    # 12-byte nonce + ciphertext + 16-byte tag.
                    # Decrypt with profile key:
                    prefix = blob[:3]
                    nonce = blob[3:15]
                    ciphertext_tag = blob[15:]
                    try:
                        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                        _cipher_old = AESGCM(profile_raw)
                        plaintext = _cipher_old.decrypt(nonce, ciphertext_tag, None)
                        _cipher_new = AESGCM(shared_raw)
                        new_ct = _cipher_new.encrypt(nonce, plaintext, None)
                        new_blob = prefix + nonce + new_ct
                        updates.append((new_blob, row["rowid"]))
                    except Exception:
                        # cryptography not available or decryption failed → keep as-is.
                        updates.append((row["password_value"], row["rowid"]))
                except Exception:
                    updates.append((row["password_value"], row["rowid"]))

            con.execute("BEGIN")
            for new_blob_val, rowid in updates:
                con.execute(
                    "UPDATE logins SET password_value=? WHERE rowid=?",
                    (new_blob_val, rowid),
                )
            con.execute("COMMIT")
            con.close()

            # Update the profile's Local State to use the shared key.
            shared_wrapped_for_chrome = b"DPAPI" + _dpapi_protect(shared_raw)
            shared_enc_key_b64 = _b64.b64encode(shared_wrapped_for_chrome).decode("ascii")
            local_state.setdefault("os_crypt", {})
            local_state["os_crypt"]["encrypted_key"] = shared_enc_key_b64
            tmp_ls = local_state_path + ".tmp"
            with open(tmp_ls, "w", encoding="utf-8") as f:
                _json.dump(local_state, f)
            os.replace(tmp_ls, local_state_path)

            logger.info(
                "BrowserPool: K5 re-encrypted Login Data for profile=%s "
                "(%d blobs rewritten)", profile_dir, len(updates),
            )
            return True

        except Exception as e_reenc:
            logger.debug(
                "BrowserPool: K5 re-encrypt failed for profile=%s (%s) — "
                "skipping (bak preserved at %s)",
                profile_dir, type(e_reenc).__name__, bak,
            )
            return False

    except Exception as e_outer:
        logger.debug(
            "BrowserPool: K5 _k5_win_reencrypt_profile skipped (%s)",
            type(e_outer).__name__,
        )
        return False


def _run_k5_consolidation(
    provenance: str,
    _profile_dirs_override: Optional[list] = None,
) -> None:
    """One-time UNION of all pool profile Login Data files into the shared store.

    Guarded by a marker file so it runs EXACTLY ONCE per installation.  Idempotent:
    calling it a second time is a no-op (the marker is present → return immediately).

    Platform behaviour:
      macOS/Linux: pure row-merge via login_data_store.consolidate_profiles().
        os_crypt BLOBs are opaque at this layer (Keychain key is the same for all
        profiles of the same macOS user — no re-encryption needed here).
      Windows: for each already-first-run profile whose Local State os_crypt key
        DIFFERS from the shared key, decrypt-then-re-encrypt the blobs before
        merging, via _k5_win_reencrypt_profile().  Profile-key reconciliation is
        DPAPI-unwrap only (same Windows user) — wrapped and skips-on-failure so
        one bad profile never blocks the whole consolidation.

    Provenance gate: 'real' Chrome only.  Bundled Chromium uses a different
    os_crypt path; merging across real↔bundled would corrupt blobs.

    Args:
        provenance: launch provenance string; must be 'real' to proceed.
        _profile_dirs_override: optional list of profile dirs to consolidate;
            defaults to _pool_slots() (all known pool profiles).  Only used by
            the selftest to inject fixture dirs — do NOT pass in production.

    Never raises — all failures are logged at DEBUG level.
    """
    # ── Gate 1: real Chrome only. ──────────────────────────────────────────────
    try:
        from mcp_server.login_data_store import provenance_ok as _prov_ok  # type: ignore
    except Exception:
        try:
            from login_data_store import provenance_ok as _prov_ok  # type: ignore
        except Exception:
            def _prov_ok(p: str) -> bool:
                return p == "real"
    if not _prov_ok(provenance or ""):
        return

    # ── Gate 2: marker file — exactly-once guard. ──────────────────────────────
    marker = _k5_marker_path()
    try:
        if os.path.isfile(marker):
            logger.debug("BrowserPool: K5 consolidation marker present — skip (already ran)")
            return
    except OSError:
        return  # can't read marker → fail closed (don't run, don't overwrite)

    # ── Enumerate all known profile dirs. ─────────────────────────────────────
    dirs = _profile_dirs_override if _profile_dirs_override is not None else _pool_slots()

    # ── Windows: re-encrypt profiles whose key differs from the shared key. ────
    # macOS/Linux: this block is a no-op (sys.platform != 'win32').
    if sys.platform == "win32":
        for slot in dirs:
            if os.path.isdir(slot):
                # Wrapped — a failure on one profile never blocks the others.
                try:
                    _k5_win_reencrypt_profile(slot)
                except Exception as _e_slot:
                    logger.debug(
                        "BrowserPool: K5 win-reencrypt skipped for %s (%s)",
                        slot, type(_e_slot).__name__,
                    )

    # ── UNION-merge all profile Login Data files into the shared store. ────────
    shared_db = _k5_shared_db_path()
    try:
        from mcp_server.login_data_store import consolidate_profiles as _consolidate  # type: ignore
    except Exception:
        try:
            from login_data_store import consolidate_profiles as _consolidate  # type: ignore
        except Exception:
            logger.debug("BrowserPool: K5 — login_data_store not importable; skip consolidation")
            return

    try:
        os.makedirs(os.path.dirname(shared_db), exist_ok=True)
    except OSError:
        pass

    try:
        _consolidate(dirs, shared_db)
    except Exception as e_merge:
        logger.debug("BrowserPool: K5 consolidate_profiles failed (%s) — marker not written",
                     type(e_merge).__name__)
        return

    # ── Write marker ONLY after a successful pass. ────────────────────────────
    try:
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        tmp_marker = marker + ".tmp"
        with open(tmp_marker, "w", encoding="utf-8") as f:
            import datetime as _dt
            f.write(_dt.datetime.utcnow().isoformat() + "Z\n")
        os.replace(tmp_marker, marker)
        logger.info("BrowserPool: K5 one-time profile consolidation complete (marker=%s)", marker)
    except Exception as e_marker:
        logger.debug("BrowserPool: K5 marker write failed (%s)", type(e_marker).__name__)


# ── BS-4: Browser-process PID tracking + tree-kill ────────────────────────────

def _capture_browser_pid(profile_dir: Optional[str]) -> Optional[int]:
    """Return the OS PID of the chrome/chromium process that just launched.

    Two strategies, tried in order — the first that succeeds wins:

    1. **Profile-dir scan (primary, works for both persistent and ephemeral):**
       Uses psutil to find the chrome/chromium process whose cmdline contains
       ``--user-data-dir=<profile_dir>`` (exact-match, same logic as
       ``_cmdline_holds_profile``).  Returns the PID of the PARENT chrome
       process (the one that owns the profile lock), not a renderer child.

    2. **Youngest chrome process (fallback when profile_dir is None or scan
       finds nothing):** Scans for chrome/chromium processes sorted by
       ``create_time`` desc and returns the most recently started one.  This
       is a heuristic — fine for best-effort orphan kill.

    Returns None when:
      - psutil is absent
      - No matching process found within a short window
      - Any exception during scan

    Never raises — always returns int or None.
    """
    try:
        import psutil as _psutil  # function-local: frozen-runtime-safe
    except ImportError:
        return None

    abs_profile = os.path.abspath(profile_dir) if profile_dir else None

    try:
        candidates = []
        for proc in _psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if "chrome" not in name and "chromium" not in name:
                    continue
                cmdline = proc.info.get("cmdline") or []
                # Skip renderer/gpu/utility child processes — they carry
                # --type=renderer|gpu-process|utility in their cmdline.
                joined = " ".join(str(c) for c in cmdline)
                if "--type=" in joined:
                    continue
                if abs_profile and _cmdline_holds_profile(cmdline, abs_profile):
                    # Exact match — return immediately (persistent path).
                    return proc.info["pid"]
                candidates.append((proc.info.get("create_time", 0.0), proc.info["pid"]))
            except (_psutil.NoSuchProcess, _psutil.AccessDenied):
                continue
        # No profile-dir match — return the most recently started chrome process.
        if candidates:
            candidates.sort(key=lambda t: t[0], reverse=True)
            return candidates[0][1]
    except Exception:
        pass
    return None


def _tree_kill_browser_pid(pid: int) -> None:
    """Terminate + kill the process tree rooted at *pid* via psutil.

    Strategy (Windows-safe):
      1. Collect all descendants (children/grandchildren) first, before the
         parent exits and the OS re-parents them under PID 1.
      2. Send SIGTERM / terminate() to every process in the tree.
      3. Wait up to 3 seconds for them to exit (``psutil.wait_procs``).
      4. Force-kill any survivors with SIGKILL / kill().

    Safety invariants:
      - ONLY kills the recorded PID tree — never scans for chrome by name.
      - Swallows ``psutil.NoSuchProcess`` at every step (process may have
        already exited — that's fine).
      - Never raises — all exceptions are caught and logged at DEBUG level.
      - No-op if psutil is absent.
    """
    try:
        import psutil as _psutil
    except ImportError:
        return

    try:
        parent = _psutil.Process(pid)
    except _psutil.NoSuchProcess:
        return  # already gone — nothing to do
    except Exception as exc:
        logger.debug("BS-4 _tree_kill: could not attach to pid=%d: %s", pid, exc)
        return

    try:
        # Collect the tree BEFORE terminating (children are re-parented on
        # parent exit; grab the list while the parent is still alive).
        children = parent.children(recursive=True)
        procs = [parent] + children

        # Step 1: terminate (SIGTERM / Windows TerminateProcess with retcode=1)
        for p in procs:
            try:
                p.terminate()
            except _psutil.NoSuchProcess:
                pass
            except Exception as exc:
                logger.debug("BS-4 _tree_kill: terminate pid=%d: %s", p.pid, exc)

        # Step 2: wait up to 3 s
        _, alive = _psutil.wait_procs(procs, timeout=3)

        # Step 3: force-kill any survivors
        for p in alive:
            try:
                p.kill()
            except _psutil.NoSuchProcess:
                pass
            except Exception as exc:
                logger.debug("BS-4 _tree_kill: kill pid=%d: %s", p.pid, exc)

        logger.info(
            "BS-4: tree-killed browser pid=%d (%d process(es) total, %d needed force-kill)",
            pid, len(procs), len(alive),
        )
    except Exception as exc:
        logger.debug("BS-4 _tree_kill: unexpected error for pid=%d: %s", pid, exc)


# ── BS-3: Cookie-continuity helpers ──────────────────────────────────────────

def _cookie_count_from_snapshot(path) -> int:
    """Return the number of cookies in a JSON snapshot file, or 0 on any error.

    Accepts str or path-like.  Never raises — returns 0 on missing / unreadable
    / malformed / empty files so callers can use the result unconditionally.
    """
    try:
        with open(os.fspath(path), encoding="utf-8") as _f:
            data = json.loads(_f.read())
        return len(data) if isinstance(data, list) else 0
    except Exception:
        return 0


# ── WP-1: Warm-preflight engine ───────────────────────────────────────────────
#
# Proactively ensure the target Chrome profile is signed in to Google BEFORE
# an apply run starts, so the Google security wall rarely fires mid-run.
#
# Gated behind ENTERJOBS_WARM_PREFLIGHT (default unset = OFF).  When OFF the
# function returns immediately without touching anything — flag-OFF is completely
# byte-identical to the pre-WP1 baseline.
#
# Mode-aware: keyed off ENTERJOBS_ATTENDED (same signal apply-core.md uses).
#   ATTENDED  (human present): COLD profile → invoke the existing clean-Chrome
#             handoff sequence (spawn_plain_chrome_for_login + wait + reattach)
#             BEFORE the run starts, so the run begins warm.
#   UNATTENDED (loop, no human): COLD profile → return needs-human/skip; NEVER
#             spawn a Chrome window that would hang forever waiting for nobody.
#
# AUGMENT-ONLY CONTRACT:
#   • flag-OFF (ENTERJOBS_WARM_PREFLIGHT unset) → no-op (byte-identical).
#   • The reactive U2/U3 handoff in resolve_security_wall_login stays intact.
#   • bug#1 reap + bug#2 lease-carry + bug#3 cookie-crypto: all untouched.
#   • NO skill prose (engine-level; agents do not orchestrate the preflight).

_GOOGLE_AUTH_COOKIE_NAMES: "tuple[str, ...]" = (
    "__Secure-1PSID",
    "SAPISID",
    "SID",
)

# Minimum age-check: a cookie that expires before this epoch-seconds offset
# from now is considered stale.  0 = accept any non-expired value.
_GOOGLE_COOKIE_MIN_EXPIRY_OFFSET_S: int = 0


def _google_session_is_live(profile_dir: str) -> bool:
    """Return True if the Chrome profile at *profile_dir* has live Google auth cookies.

    Performs a cheap SQLite read of the Cookies database (Chrome's on-disk
    cookie store) and looks for at least one of the well-known Google session
    cookie names (__Secure-1PSID, SAPISID, SID) with a non-trivially-sized
    value.

    Falls back to the cookies_snapshot.json (written by the existing cookie-
    crypto path) when the SQLite DB is locked/absent, checking for any Google-
    domain cookie with an auth-sounding name.

    Returns False on any I/O or parse error — never raises.
    Called only when ENTERJOBS_WARM_PREFLIGHT is truthy (fast path: check is
    skipped entirely when the flag is off).
    """
    # ── Probe 1: SQLite Cookies DB (Chrome's primary on-disk store) ───────────
    cookies_paths = [
        os.path.join(profile_dir, "Default", "Cookies"),
        os.path.join(profile_dir, "Default", "Network", "Cookies"),
    ]
    for _cp in cookies_paths:
        if not os.path.isfile(_cp):
            continue
        if os.path.getsize(_cp) < _COOKIES_DB_FLOOR:
            continue  # trivially empty — not a real Cookies DB
        try:
            import sqlite3 as _sqlite3
            # Open read-only (uri mode so we don't lock the DB; Chrome may hold it)
            # Falls back to a regular open if :?mode=ro: syntax is unsupported.
            try:
                _con = _sqlite3.connect(f"file:{_cp}?mode=ro", uri=True, timeout=2.0)
            except Exception:
                _con = _sqlite3.connect(_cp, timeout=2.0)
            try:
                _rows = _con.execute(
                    "SELECT name FROM cookies WHERE host_key LIKE '%.google.%' "
                    "AND name IN ({})".format(
                        ", ".join("?" * len(_GOOGLE_AUTH_COOKIE_NAMES))
                    ),
                    _GOOGLE_AUTH_COOKIE_NAMES,
                ).fetchall()
                if _rows:
                    logger.debug(
                        "WP-1: _google_session_is_live: found %d auth cookie(s) "
                        "in Cookies DB %s",
                        len(_rows), _cp,
                    )
                    return True
            finally:
                try:
                    _con.close()
                except Exception:
                    pass
        except Exception as _e:
            # DB locked by Chrome (SQLITE_BUSY / SQLITE_LOCKED) — fall through
            # to the snapshot probe below.
            logger.debug(
                "WP-1: _google_session_is_live: Cookies DB probe failed (%s: %s) "
                "— falling through to snapshot probe",
                type(_e).__name__, _e,
            )

    # ── Probe 2: cookies_snapshot.json (parallel JSON snapshot) ──────────────
    # Written by the existing cookie-export path; available even when Chrome
    # holds the SQLite lock.
    snap_path = os.path.join(profile_dir, "cookies_snapshot.json")
    try:
        with open(snap_path, encoding="utf-8") as _f:
            _snap = json.loads(_f.read())
        if isinstance(_snap, list):
            for _c in _snap:
                _name = (_c.get("name") or "") if isinstance(_c, dict) else ""
                _domain = (_c.get("domain") or "") if isinstance(_c, dict) else ""
                if _name in _GOOGLE_AUTH_COOKIE_NAMES and ".google." in _domain:
                    logger.debug(
                        "WP-1: _google_session_is_live: found auth cookie %r in "
                        "cookies_snapshot.json",
                        _name,
                    )
                    return True
    except Exception:
        pass

    logger.debug(
        "WP-1: _google_session_is_live: no live Google auth cookies in %s",
        profile_dir,
    )
    return False


def ensure_warm_google_session(
    profile_dir: str,
    *,
    attended: bool,
) -> dict:
    """Proactive warm-session preflight (engine-level, opt-in, mode-aware).

    Call this BEFORE a run starts (before the apply work) when
    ENTERJOBS_WARM_PREFLIGHT is set, so the session is signed in to Google
    from the start and the security wall rarely fires mid-run.

    Args:
        profile_dir:  The Chrome profile dir this run will use.
        attended:     True when a human is present (ENTERJOBS_ATTENDED is truthy).
                      False for the unattended auto-apply loop.

    Returns:
        {warm: True}                                  — already signed in (no-op).
        {warm: True, action: 'handoff_completed'}     — ATTENDED: was cold, handoff
                                                        completed, now warm.
        {warm: False, reason: str}                    — could not warm the session
                                                        (unattended cold / spawn failed /
                                                        timeout).

    FLAG-OFF CONTRACT (AUGMENT-ONLY):
        When ENTERJOBS_WARM_PREFLIGHT is not truthy, returns {warm: True}
        IMMEDIATELY — zero I/O, zero side-effects.  The flag being off means
        the caller proceeds exactly as before (byte-identical).

    MODE CONTRACT (UNATTENDED):
        When attended=False and the profile is cold, returns
        {warm: False, reason: 'needs_human_cold_session'} WITHOUT spawning
        anything.  Never hangs waiting for a human who is not there.
    """
    # ── FLAG-OFF: no-op (augment-only guarantee) ──────────────────────────────
    _flag = os.getenv("ENTERJOBS_WARM_PREFLIGHT", "").strip()
    if not _flag or _flag.lower() in ("0", "false", "no", "off"):
        return {"warm": True}

    logger.info(
        "WP-1: ensure_warm_google_session starting "
        "(profile_dir=%s, attended=%s)", profile_dir, attended,
    )

    # ── CHECK: is the session already live? ───────────────────────────────────
    if _google_session_is_live(profile_dir):
        logger.info("WP-1: profile already signed in — no preflight action needed")
        return {"warm": True}

    logger.info("WP-1: profile is COLD (no live Google auth cookies found)")

    # ── UNATTENDED: needs-human, never spawn ──────────────────────────────────
    if not attended:
        logger.info(
            "WP-1: unattended mode — cannot prompt human for login; "
            "returning needs_human_cold_session"
        )
        return {"warm": False, "reason": "needs_human_cold_session"}

    # ── ATTENDED: invoke the existing clean-Chrome handoff sequence ───────────
    # Strategy: we need to call release_profile_for_handoff() → spawn → wait →
    # (relaunch handled separately by the caller via _ensure_session).
    #
    # The handoff machinery lives on a BrowserPool INSTANCE, but at preflight
    # time the pool may not be initialised yet (the whole point is to log in
    # BEFORE the first create_persistent_context call).
    #
    # Resolution: create a minimal BrowserPool instance (using __new__ so the
    # __init__ sweep doesn't interfere) and fake the minimum state fields that
    # spawn_plain_chrome_for_login + release_profile_for_handoff need.
    #
    # IMPORTANT: we only call spawn + wait here.  The relaunch
    # (_ensure_persistent_chrome_context) is LEFT TO THE NORMAL _do_init_session
    # path that fires right after this function returns — we do NOT try to do
    # the relaunch ourselves (that would re-initialise the pool prematurely).
    # The handoff pin (_handoff_pinned_profile_dir) is set on the REAL pool
    # instance (BrowserPool._instance) when it exists, else left unset (the
    # pool will naturally use the same profile because the pool hasn't leased
    # anything else yet).

    try:
        import asyncio as _asyncio
        import threading as _threading
        import time as _time

        # Build a temporary pool-like object just for spawn_plain_chrome_for_login.
        # We need release_profile_for_handoff to produce a valid handoff token,
        # but the profile is NOT held by Patchright yet (no persistent context),
        # so we synthesise the handoff token directly.
        _handoff = {
            "released": True,
            "profile_dir": profile_dir,
            "pid": None,  # no prior Chrome to confirm dead; not needed for spawn
        }

        # Use a throw-away BrowserPool.__new__ instance to access the instance
        # methods without triggering __init__ (and its _sweep_stale_leases).
        _tmp_pool = BrowserPool.__new__(BrowserPool)

        spawn_result = _tmp_pool.spawn_plain_chrome_for_login(profile_dir, _handoff)

        if not spawn_result.get("spawned"):
            _reason = spawn_result.get("reason", "spawn_failed")
            logger.warning(
                "WP-1: spawn_plain_chrome_for_login returned spawned=False "
                "(reason=%s) — preflight cannot warm the session", _reason,
            )
            return {"warm": False, "reason": _reason}

        _pid = spawn_result["pid"]
        logger.info(
            "WP-1: plain Chrome spawned for preflight login (pid=%d, "
            "profile=%s) — waiting for human to log in and close the window",
            _pid, profile_dir,
        )

        # wait_plain_chrome_exit blocks; run it in a thread so a timeout can be
        # applied — if the human takes longer than WP_PREFLIGHT_TIMEOUT_S we
        # degrade gracefully (return warm=False) rather than blocking the run forever.
        _WP_TIMEOUT_S = int(os.getenv("ENTERJOBS_WP_PREFLIGHT_TIMEOUT_S", "300"))

        _done = _threading.Event()
        _exc_holder: "dict[str, Optional[Exception]]" = {"exc": None}

        def _wait_thread():
            try:
                _tmp_pool.wait_plain_chrome_exit(_pid)
            except Exception as _e:
                _exc_holder["exc"] = _e
            finally:
                _done.set()

        _t = _threading.Thread(target=_wait_thread, daemon=True)
        _t.start()
        _finished = _done.wait(timeout=_WP_TIMEOUT_S)

        if not _finished:
            logger.warning(
                "WP-1: preflight login timed out after %ds — "
                "human did not close Chrome window; degrading to warm=False",
                _WP_TIMEOUT_S,
            )
            return {"warm": False, "reason": "preflight_login_timeout"}

        if _exc_holder["exc"] is not None:
            logger.warning(
                "WP-1: wait_plain_chrome_exit raised: %s", _exc_holder["exc"]
            )
            # Non-fatal — Chrome may have closed cleanly via another path.

        logger.info(
            "WP-1: human closed the preflight Chrome window (pid=%d) — "
            "session should now be warm; setting handoff pin", _pid,
        )

        # Pin the pool (when already initialised) so the upcoming
        # _ensure_persistent_chrome_context uses the now-authed dir.
        _real_pool = BrowserPool._instance
        if _real_pool is not None and profile_dir:
            try:
                _real_pool._handoff_pinned_profile_dir = profile_dir
                logger.info(
                    "WP-1: set _handoff_pinned_profile_dir=%s on existing pool instance",
                    profile_dir,
                )
            except Exception as _pe:
                logger.debug("WP-1: could not pin pool instance: %s", _pe)

        return {"warm": True, "action": "handoff_completed"}

    except Exception as _outer_exc:
        logger.warning(
            "WP-1: ensure_warm_google_session: unexpected error (%s: %s) — "
            "degrading to warm=False",
            type(_outer_exc).__name__, _outer_exc,
        )
        return {"warm": False, "reason": f"exception:{type(_outer_exc).__name__}"}


def _choose_cookie_snapshot(
    active_count: int,
    origin_count: int,
    origin_path: Optional[str],
    thin_threshold: int = 5,
) -> Optional[str]:
    """Pure decision function: which cookie snapshot (if any) to import.

    Called after a persistent context launches into a fresh/fallback profile
    to decide whether to seed it with cookies from the origin profile dir.

    Rules (evaluated in order):
      1. origin_path is None          → no origin available; return None.
      2. active_count >= thin_threshold → active is rich; never clobber; return None.
      3. origin_count < 1             → origin snapshot empty; nothing to import;
                                         return None.
      4. Otherwise (active is thin/fresh AND origin is non-empty) → return origin_path.

    Args:
        active_count:   Number of cookies in the active (launched) profile's snapshot.
                        Pass 0 when the snapshot is missing (fresh / temp profile).
        origin_count:   Number of cookies in the origin (env-designated) profile's
                        cookies_snapshot.json.
        origin_path:    String path to the origin profile's cookies_snapshot.json,
                        or None if there is no known origin dir (no fallback occurred).
        thin_threshold: Cookie count below which the active profile is considered
                        "thin" and eligible for seeding.  Default 5 — a logged-in
                        session typically carries 20+ cookies.

    Returns:
        origin_path when import is appropriate; None otherwise.

    Pure function — no I/O, safe to unit-test without filesystem access.
    """
    if origin_path is None:
        return None
    if active_count >= thin_threshold:
        return None  # active is rich; never clobber a richer live profile
    if origin_count < 1:
        return None  # origin snapshot is empty; nothing useful to import
    return origin_path  # active is thin/fresh AND origin is non-empty → import


def _random_viewport() -> dict:
    """Generate a screen-aware viewport that always fits on the primary display.

    Caps width at min(1920, ~92% of screen width) and height at
    min(1080, ~92% of screen height - 80px reserved for browser chrome).
    Subtracts a random 0-40px downward jitter for fingerprint variety
    (downward only — never overflows the screen).
    """
    max_w = min(1920, int(_SCREEN_W * 0.92))
    max_h = min(1080, int(_SCREEN_H * 0.92) - 80)
    return {
        "width": max(800, max_w - random.randint(0, 40)),
        "height": max(600, max_h - random.randint(0, 40)),
    }


def _device_scale_factor() -> float:
    """Return device pixel ratio (DPR) appropriate for the current OS + display.
    (host: macOS Retina = 2.0 above 1440 logical px, Windows = GetDpiForSystem()/96,
    Linux/other = 1.0. A DPR that contradicts the OS in the UA is a bot signal.)"""
    return _host.device_scale_factor(_SCREEN_W)


# Compute the launch-time viewport ONCE so the OS Chromium window size
# (--window-size launch arg) matches the per-context viewport. The chrome
# margin (+20w, +80h) reserves space for titlebar/tabs/address-bar.
_LAUNCH_VP = _random_viewport()


def _engine_provenance_label(engine) -> str:
    """RC-3 provenance METHOD/label for a launch on a non-Chromium engine:
    '<browser_family>_<engine name>' (the Firefox engine's label). Derived from the
    engine table so the pool names no engine itself (engines/ owns that)."""
    return f"{engine.capabilities()['browser_family']}_{engine.name}"


#: every provenance label a non-Chromium engine can produce (see _record_launch_provenance).
_FOREIGN_ENGINE_PROVENANCE = frozenset(
    _engine_provenance_label(_e) for _e in _engines.all_engines()
    if _e.capabilities()["browser_family"] != "chromium")


def _persistent_attempts(plan_channels) -> list:
    """The channels the persistent launch actually TRIES, in order.

    Normally this is the resolved plan itself (['chrome', 'bundled'] by default:
    the real binary, then the bundled one).  The one place it is not is a plan of
    exactly ['bundled'], and that is an augment-only restoration: ee5f068 ran

        try:    context = await _do_launch(_channel)
        except: context = await _do_launch(None)

    so when the preferred channel was ALREADY the bundled browser (the env var
    set to the empty string, which normalizes to 'bundled'), a transient failure
    — a profile lock held for a moment, a slow first unpack of the bundled
    binary — still got a SECOND attempt.  Collapsing the plan to one entry would
    silently drop that retry, so the single-entry plan is doubled.  A two-entry
    plan already carries two attempts and is left alone.
    """
    plan = list(plan_channels)
    return plan * 2 if len(plan) == 1 else plan


async def _launch_persistent_over_plan(engine, playwright, profile_dir, plan_channels, merged,
                                       executable_path=None, on_bundled=None, outcome=None):
    """Walk the persistent-launch ladder, returning the first context that comes up.

    Rungs, in order:
      1. executable_path-only (RC-3 / COMBO-FIX: the real Chrome binary, passed
         WITHOUT channel= so Patchright's channel resolver cannot reject the pair)
         — only when `executable_path` is given;
      2. _persistent_attempts(plan_channels): the real channel, then bundled
         (a one-entry ['bundled'] plan is retried once — ruling R-B).

    `merged` must NOT carry executable_path (rung 1 adds it on its own).
    `on_bundled(last_exc)` is called once, just before the first bundled attempt
    (the RC-3 "never silently bundled" warning). `outcome`, when a dict, receives
    {"rung": "executable_path" | "channel" | "bundled", "channel": <name>} for the
    rung that succeeded (the B1 provenance discriminator reads it).

    Every failure but the last is logged and retried; the LAST one propagates,
    exactly as the old two-step try/except let its second failure propagate.
    """
    _bundled = _engines.channels.BUNDLED
    rungs = []
    if executable_path:
        rungs.append(("executable_path", _bundled, {"executable_path": executable_path}))
    rungs += [("bundled" if _ch == _bundled else "channel", _ch, {})
              for _ch in _persistent_attempts(plan_channels)]
    _last_exc = None
    _warned_bundled = False
    for _i, (_rung, _ch, _extra) in enumerate(rungs):
        if _rung == "bundled" and on_bundled is not None and not _warned_bundled:
            _warned_bundled = True
            on_bundled(_last_exc)
        try:
            context = await engine.launch_persistent(playwright, profile_dir, _ch, **{**merged, **_extra})
            if _rung == "executable_path":
                logger.info("BrowserPool: launched PERSISTENT Chrome via executable_path=%s "
                            "profile=%s", executable_path, profile_dir)
            else:
                logger.info("BrowserPool: launched PERSISTENT Chrome profile at %s (channel=%s)",
                            profile_dir, _ch)
            if outcome is not None:
                outcome["rung"] = _rung
                outcome["channel"] = _ch
            return context
        except Exception as e:
            _last_exc = e
            if _i + 1 >= len(rungs):
                raise
            _nxt = rungs[_i + 1]
            logger.warning("BrowserPool: persistent launch (%s, channel=%s) failed (%s); "
                           "retrying %s", _rung, _ch, e,
                           _nxt[0] if _nxt[0] == "executable_path" else _nxt[1])


# Stealth init script (Playwright add_init_script). IMPORTANT: empirically this DOES reach
# the MAIN world on this Patchright build (verified 2026-06-21 — the old `get: () => undefined`
# here was the real source of main-world navigator.webdriver===undefined, NOT the launch flag;
# this overturns the "add_init_script is neutralized" note in STEALTH_BROWSER_REFERENCE.md §6
# for navigator INSTANCE props). But defining webdriver here ran on the navigator INSTANCE,
# creating an own-property tell — Object.getOwnPropertyNames(navigator) === ['webdriver'] —
# that bot-detector.rebrowser.net flags. So webdriver is intentionally NOT set here; it is
# owned solely by MAIN_WORLD_STEALTH_JS below (a Navigator.PROTOTYPE getter injected via raw
# CDP), which leaves the instance clean. Kept as a no-op anchor for future main-world patches.
STEALTH_INIT_SCRIPT = """
    /* navigator.webdriver is handled in the main world by MAIN_WORLD_STEALTH_JS (CDP). */
"""


# Main-world stealth patch — injected via raw CDP Page.addScriptToEvaluateOnNewDocument
# with NO worldName, so (unlike add_init_script, which lands in an isolated world that real
# Chrome's main world never sees) it runs in the MAIN world that websites actually read.
# Fixes the one residual real-Chrome tell: --disable-blink-features=AutomationControlled
# makes main-world navigator.webdriver read `undefined` on Chrome 88+ (real human Chrome
# returns the boolean `false`; `undefined` is the deleted/headless pattern detectors flag,
# e.g. bot-detector.rebrowser.net). We redefine it as a Navigator.prototype getter that
# returns false, then mask Function.prototype.toString (apply-trap Proxy, puppeteer-extra
# pattern) so the getter — and toString itself — report `[native code]`, defeating
# same-realm toString lie-detection (CreepJS / brotector). Applies to every frame
# (addScriptToEvaluateOnNewDocument covers child frames). VERIFY with audit_detectability
# + bot-detector.rebrowser.net + CreepJS after any change here — if CreepJS records a new
# *hard* lie, iterate on the masking before relying on it.
MAIN_WORLD_STEALTH_JS = r"""
(() => {
  'use strict';
  try {
    const proto = Object.getPrototypeOf(navigator);
    if (!proto) return;
    // Remove any own 'webdriver' left on the navigator INSTANCE (e.g. by an init script) so
    // Object.getOwnPropertyNames(navigator) stays [] like real Chrome (rebrowser checks this).
    // The real property lives on Navigator.prototype, which we (re)define just below.
    try {
      if (Object.prototype.hasOwnProperty.call(navigator, 'webdriver')) delete navigator.webdriver;
    } catch (e) {}
    Object.defineProperty(proto, 'webdriver', {
      configurable: true,
      enumerable: true,
      get: function () { return false; },
    });
    const getter = Object.getOwnPropertyDescriptor(proto, 'webdriver').get;
    const nativeToString = Function.prototype.toString;
    const proxy = new Proxy(nativeToString, {
      apply(target, thisArg, args) {
        if (thisArg === getter) return 'function get webdriver() { [native code] }';
        if (thisArg === proxy) return nativeToString.call(nativeToString);
        return Reflect.apply(target, thisArg, args);
      },
    });
    Function.prototype.toString = proxy;
  } catch (e) {}
})();
"""


class BundledChromiumRiskError(RuntimeError):
    """RC-6: Raised when the browser resolves to Patchright's bundled Chromium
    ('Chrome for Testing'), NOT real Google Chrome, and the caller has not
    explicitly passed ``accept_detection_risk=True``.

    The ``risk_gate`` attribute carries the full structured warning dict intended
    for the agent's decision loop: verdict, risk description, remediation steps,
    and the override instruction.  The agent must CONSCIOUSLY opt in — never
    silently proceed on the risky browser.
    """

    def __init__(self, risk_gate: dict) -> None:
        self.risk_gate = risk_gate
        super().__init__(risk_gate.get("message", "RC-6: browser is NOT real Chrome"))


# ── U3b / Z1: plain-Chrome Popen registry ─────────────────────────────────────
# spawn_plain_chrome_for_login stores the Popen object here keyed by pid so
# wait_plain_chrome_exit can reap it via proc.poll() (cross-platform Win+Mac).
# A zombie (defunct) child satisfies os.kill(pid, 0) → old _pid_alive loop never
# exited; proc.poll() returns the exit code immediately → loop ends correctly.
# Entries are removed by wait_plain_chrome_exit after the wait completes.
_LOGIN_CHROME_PROCS: "dict[int, object]" = {}

# ── C1: cookie-store alignment ─────────────────────────────────────────────────
# Patchright's Chromium driver injects --password-store=basic and --use-mock-keychain
# into the persistent-context launch (via chromiumSwitches.js).  These flags tell
# Chrome to use a deterministic in-memory/"basic" key rather than the real macOS
# Keychain or GNOME Secret Service.  The mock key is STABLE across close→reopen of
# the same profile dir (Patchright writes it once, subsequent opens re-derive the
# same key).
#
# Root-cause of GATE-FIELD finding #3 (2026-07-15):
#   spawn_plain_chrome_for_login launched real Chrome WITHOUT these flags → Chrome
#   encrypted the auth cookies with the REAL macOS Keychain key.  When Patchright
#   reopened the same profile dir it injected --use-mock-keychain → could NOT decrypt
#   → Chrome PURGED the cookies → the browser came up logged out (6 auth cookies → 0).
#
# Fix: add these same two flags to the clean-login Chrome's argv so the login writes
#   cookies in the mock-keychain form that Patchright can later read back.  The flags
#   are COOKIE-STORE ONLY — they do NOT open a debugging port, attach automation, or
#   set headless mode.  The u3b forbidden-flag assertion (_FORBIDDEN_FLAGS tuple below)
#   does NOT include them, and this constant is intentionally kept separate from that
#   tuple to make the distinction explicit.
#
# NOTE: the actual cross-process DECRYPTION (do the cookies survive the handoff
#   relaunch?) is GATE-FIELD (Run 4 on Mac + Windows).  Inward, this file only
#   asserts FLAG ALIGNMENT — that the argv INCLUDES both cookie-store flags.
#   Windows uses DPAPI, not the macOS Keychain; whether --use-mock-keychain covers
#   Windows equivalently is to be verified in GATE-FIELD Run 4 on the HP box.
_PATCHRIGHT_COOKIE_STORE_FLAGS: "tuple[str, ...]" = (
    "--password-store=basic",
    "--use-mock-keychain",
)


class BrowserPool:
    """
    Singleton Playwright browser pool with context lifecycle management.

    One shared Chromium browser process is reused across all SlowScraper requests.
    Each request gets its own isolated BrowserContext (like an incognito tab set)
    which is closed immediately after use.

    Docker/Railway-specific Chromium launch args (see start()):
      --no-sandbox              Required: containers lack user namespace sandboxing
      --disable-dev-shm-usage   Required: /dev/shm is typically 64MB in Docker
      --disable-gpu             No GPU available in Railway containers
      --font-render-hinting=none  Better font rendering on headless Linux
    """

    _instance: Optional["BrowserPool"] = None
    _init_lock: asyncio.Lock = asyncio.Lock()

    def __init__(self) -> None:
        self._semaphore: asyncio.Semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        self._persistent_context_count: int = 0  # tracks live persistent contexts
        self._playwright = None
        # The resolved Engine, plus — for a NON-Playwright engine (Camoufox) —
        # an (engine, driver) pair for its context-manager driver. A
        # Playwright-shaped driver stays in self._playwright: stealth_browser
        # and the patch tooling null THAT attribute directly to force a fresh
        # driver on the next attach, and that must keep working. The two slots
        # are independent because a process can hold a Camoufox ephemeral
        # browser and a chromium-only persistent context at the same time.
        self._engine = None
        self._driver = None
        self._browser = None
        self._started: bool = False
        self._start_lock: asyncio.Lock = asyncio.Lock()
        self._geo_context = None
        self._launched_proxy_url: Optional[str] = None
        # Persistent on-disk profile context (interactive/MCP flow). Distinct
        # from self._browser (the ephemeral browser used by acquire_context).
        self._persistent_chrome_context = None
        self._persistent_profile_dir: Optional[str] = None
        # Named-profile upgrade: a one-shot request set by attach_profile (consumed at launch),
        # the current profile's name + loopback debug port, and the CDP client when attached.
        self._requested_profile_dir: Optional[str] = None
        self._requested_profile_name: Optional[str] = None
        self._profile_name: Optional[str] = None
        self._debug_port: Optional[int] = None
        self._profile_directory: Optional[str] = None
        self._attached_browser = None
        # Bug 5b: set when both the channel launch AND the executable_path
        # launch fail and we fall back to bundled Chromium. Stealth_browser.py
        # tool results can include this in their return dicts so the
        # assistant/user sees it prominently rather than only in MCP stderr logs.
        self._chromium_degraded_warning: Optional[str] = None
        # RC-3: launch-provenance — "real" or "bundled", set after every
        # successful start(). RC-6 gates on this to make browser identity a
        # provable, agent-visible fact rather than an inference.
        self._launch_provenance: Optional[str] = None
        self._launch_provenance_detail: Optional[dict] = None
        # RC-6: populated when the agent explicitly passes accept_detection_risk=True
        # and proceeds with bundled Chromium. Records timestamp + provenance detail
        # so the ack is observable in logs and tool return dicts.
        self._accept_risk_acknowledged: Optional[dict] = None
        # BS-3: populated whenever _ensure_persistent_chrome_context falls back to a
        # throwaway temp profile (live-locked requested dir OR pool exhausted).
        # Stores the env-designated origin profile dir so stealth_browser can seed the
        # fresh context with cookies from the origin's rich cookies_snapshot.json.
        # Reset to None at the start of each fresh persistent launch.
        self._fallback_origin_profile_dir: Optional[str] = None
        # BS-4: PID of the browser process launched most recently (persistent OR
        # ephemeral).  Set best-effort after each successful launch; cleared after
        # close_browser() tree-kills it so a subsequent launch starts clean.
        # None means no PID was captured (psutil absent, or launch hasn't happened).
        self._launched_browser_pid: Optional[int] = None
        # U1b: the pool slot dir leased by THIS instance via the cross-process
        # .ej_lease atomic marker (set in _ensure_persistent_chrome_context when the
        # pool cascade path is taken).  Used by teardown to call _release_pool_slot()
        # and (when the context is provably authed) _mark_profile_last_good().
        # None when no pool slot was leased (explicit STEALTH_PROFILE_DIR path or
        # pool disabled — in those cases the caller manages profile ownership directly).
        self._leased_profile_dir: Optional[str] = None
        # U1c: True when this instance is running on a cold/throwaway temp profile
        # (reached only when every warm pool profile is already leased, or the
        # explicit dir is live-locked).  Default False.  Set to True at BOTH
        # temp-fallback sites so U2/U3 can fire deterministically on the login wall.
        self._profile_is_cold: bool = False
        # L1-carry: set by U3c (resolve_security_wall_login) to force the
        # post-handoff relaunch onto the SAME authed profile_dir the human just
        # wrote cookies into — prevents the pool cascade from cascading/falling
        # back to a fresh temp dir (which would come up logged-out).
        # Set to the authed profile_dir immediately before _ensure_session(); cleared
        # by _ensure_persistent_chrome_context() right after pinned reclaim so
        # a subsequent normal launch takes the normal selection path.
        self._handoff_pinned_profile_dir: Optional[str] = None
        # P1a — driver-side tab/dialog/download ledger-sink.
        # Callers may set this to a callable(event_dict) to receive structured
        # side-effect events pushed by the standing context listeners attached at
        # BOTH the launch and CDP-reconnect sites.  Defaults to None (no-op) so
        # with no sink wired the pool is byte-identical to the pre-P1a baseline.
        # Event kinds: 'new_tab' {url, opener_url, page_count_before},
        #              'dialog'  {dialog_type, message},
        #              'download' {filename}.
        self._side_effect_sink = None

        # U1f bootstrap sweep — clear any .ej_lease markers stranded by a
        # previously-crashed run BEFORE this process leases any slot.  A fresh
        # process starts from a clean, un-hostage'd pool.  Dead-PID markers are
        # cleared; live-PID markers (held by a concurrent sibling) are preserved
        # untouched (anti-theft rule).  Never raises (best-effort).
        _sweep_stale_leases()

    def _emit_bundled_chromium_warning(self, channel: str, exc: Exception) -> None:
        """Bug 5b: called when BOTH the channel launch AND the executable_path
        launch have failed and we are about to fall back to bundled Chromium.

        Augments the existing stderr logger.warning with a VISIBLE warning stored
        on the pool instance (so the next MCP tool result can surface it) and
        printed prominently to sys.stderr with a ⚠ prefix so it stands out from
        routine log lines. Keeps bundled Chromium as a genuine last resort (app
        still runs) — just NOT silently.
        """
        import sys as _sys
        _msg = (
            "⚠ running a non-Chrome browser — detection risk high. "
            f"Real Chrome (channel={channel!r}) could not be launched: {exc}. "
            "Falling back to bundled Chromium (Patchright's 'Chrome for Testing'). "
            "Google sign-in and Cloudflare may reject this browser. "
            "Install real Google Chrome and restart the apply session to fix."
        )
        self._chromium_degraded_warning = _msg
        # Keep the existing logger.warning (augment-only).
        logger.warning(
            "BrowserPool: channel=%s + executable_path launch failed (%s); "
            "falling back to bundled Chromium — DETECTION RISK HIGH",
            channel,
            exc,
        )
        # Prominent stderr print so the owner/field user sees it even in
        # environments where log lines are suppressed or rate-limited.
        print(f"\n{'='*70}\n{_msg}\n{'='*70}\n", file=_sys.stderr, flush=True)

    def _attach_side_effect_listeners(self, context) -> None:
        """P1a — Attach standing driver-side tab/dialog/download listeners to a
        BrowserContext and push structured events into self._side_effect_sink.

        Called at BOTH the launch site (_launch_persistent_chrome) and the
        CDP-reconnect site (connect_persistent_over_cdp) so every context the
        pool owns — whether freshly launched or re-attached — emits the same
        structured side-effect events.

        Design rules:
        - Pure Playwright/Patchright DRIVER events ('page', 'dialog', 'download'
          on the BrowserContext object).  No page-world injection; no
          add_init_script.
        - No-op when self._side_effect_sink is None (the default): the listeners
          are still registered but fire into a None check and do nothing, so there
          is zero observable behaviour change until a caller wires a sink.
        - The context.on('page', ...) handler captures the page-count BEFORE the
          new page was created (len(context.pages) at the time the event fires
          already includes the new page in some Playwright builds, so we use
          len(context.pages) - 1 as the before-count) plus the opener URL for
          attribution.
        - Dialog events capture type + message; the dialog is NOT auto-dismissed
          here — that remains the responsibility of the existing caller
          (stealth_browser.py or the application layer).
        - Download events capture the suggested filename via download.suggested_filename.
        - All handler bodies are wrapped in bare except to preserve the existing
          zero-crash guarantee: a sink raising must never propagate into the
          Playwright event loop.
        """
        pool_self = self  # capture for closures

        def _on_pool_new_page(page) -> None:
            sink = pool_self._side_effect_sink
            if sink is None:
                return
            try:
                ctx = page.context
                # page_count_before: the new page is already in context.pages at
                # this point; subtract 1 to get the count before it appeared.
                page_count_before = max(0, len(ctx.pages) - 1)
                try:
                    opener = page.opener()
                    opener_url = opener.url if opener else None
                except Exception:
                    opener_url = None
                event = {
                    "kind": "new_tab",
                    "url": page.url,
                    "opener_url": opener_url,
                    "page_count_before": page_count_before,
                }
                sink(event)
            except Exception:
                pass

        def _on_pool_dialog(dialog) -> None:
            sink = pool_self._side_effect_sink
            if sink is None:
                return
            try:
                event = {
                    "kind": "dialog",
                    "dialog_type": dialog.type,
                    "message": dialog.message,
                }
                sink(event)
            except Exception:
                pass

        def _on_pool_download(download) -> None:
            sink = pool_self._side_effect_sink
            if sink is None:
                return
            try:
                event = {
                    "kind": "download",
                    "filename": download.suggested_filename,
                }
                sink(event)
            except Exception:
                pass

        try:
            context.on("page", _on_pool_new_page)
        except Exception:
            pass
        try:
            context.on("dialog", _on_pool_dialog)
        except Exception:
            pass
        try:
            context.on("download", _on_pool_download)
        except Exception:
            pass

    def _record_launch_provenance(
        self,
        method: str,
        binary_path: Optional[str],
        channel: Optional[str],
        guard_unset_only: bool = False,
    ) -> None:
        """RC-3: Classify the just-launched browser, emit a status event, and
        record provenance on the pool so the agent (and RC-6) can observe it.

        method:      'executable_path' — launched via explicit binary path (real Chrome)
                     'channel'         — launched via Patchright channel resolver (real Chrome)
                     'bundled'         — Patchright's bundled Chromium (detection risk)
                     <family>_<engine> — a non-Chromium (Firefox) engine; the label is
                                         _engine_provenance_label(engine), one of
                                         _FOREIGN_ENGINE_PROVENANCE
        binary_path: resolved filesystem path (None when launched via channel or bundled)
        channel:     the Playwright channel value in effect (None = bundled / unset)
        guard_unset_only: when True, skip the write if _launch_provenance is already set
            (last-writer-wins guard for the three-path instrumentation — caller uses True
            when the pool may have been initialised by the ephemeral start() path before
            the persistent-context path records its own provenance).

        B1 (v0.1.61 WALLS): METHOD-FIRST discriminator (plan B1 v3 / R2-1b).
          prov = 'bundled'         iff  method == 'bundled'
          prov = 'real'            iff  method in ('executable_path', 'channel')
          prov = method            iff  method in _FOREIGN_ENGINE_PROVENANCE (Firefox engine)
          Secondary sanity (R2-1b/1c): if binary_path is set, confirm it is NOT rooted
          under Patchright's bundled-chromium cache (self._playwright.chromium.executable_path
          dir); if it is, downgrade to 'bundled' — catches stale/wrong resolve.
          Path compare: normcase+normpath+startswith, NEVER == (Windows 8.3/case/backslash).
          .version is NEVER consulted for the discriminator decision (RT-1: byte-identical).

        Records _launch_provenance and _launch_provenance_detail on the pool.
        Emits a logger.info status line; prints to stderr when bundled.

        B1 beacon (ENTERJOBS_BROWSER_IDENTITY_BEACON, default on): writes the identity
        to run_diag.browser_identity EARLY (at launch) so killed/OOM runs are captured.
        Uses ENTERJOBS_DIAG_RUN_ID (inherited from run_json.py's env) as the run_id.
        """
        # ── B1 METHOD-FIRST discriminator (RT-1 + R2-1b) ──────────────────────
        if method in _FOREIGN_ENGINE_PROVENANCE:
            prov = method
        elif method == "bundled":
            prov = "bundled"
        elif method in ("executable_path", "channel"):
            prov = "real"
            # Secondary sanity: if binary_path is set, confirm NOT under bundled cache.
            # The bundled root = parent of self._playwright.chromium.executable_path.
            if binary_path:
                try:
                    _bundled_exec = None
                    if self._playwright is not None:
                        _bundled_exec = self._playwright.chromium.executable_path
                    if _bundled_exec:
                        import os as _os
                        _bundled_root = _os.path.normcase(
                            _os.path.normpath(_os.path.dirname(_bundled_exec))
                        )
                        _norm_bin = _os.path.normcase(_os.path.normpath(binary_path))
                        # Append sep so /foo/bar doesn't match /foo/baz
                        if not _bundled_root.endswith(_os.sep):
                            _bundled_root = _bundled_root + _os.sep
                        if _norm_bin.startswith(_bundled_root):
                            prov = "bundled"
                            logger.warning(
                                "B1: secondary sanity — binary_path=%r is rooted under "
                                "bundled Patchright cache (%s); downgrading prov to 'bundled'",
                                binary_path, _bundled_root,
                            )
                except Exception as _sec_exc:
                    logger.debug("B1: secondary bundled-path check skipped: %s", _sec_exc)
        else:
            # Unknown method — conservative: treat as bundled
            prov = "bundled"
            logger.warning(
                "B1: unknown launch method %r — treating provenance as 'bundled'", method
            )

        # last-writer-wins guard: when guard_unset_only=True, skip if already recorded
        # (the ephemeral start() path ran first; the persistent path must NOT clobber
        # it with a stale value from a different context).
        if guard_unset_only and self._launch_provenance is not None:
            logger.debug(
                "B1: _record_launch_provenance guard_unset_only=True: "
                "provenance already set to %r, skipping persistent-path write",
                self._launch_provenance,
            )
            return

        # Read version for the detail dict (informational only — never used for discriminator).
        version: Optional[str] = None
        try:
            if self._browser is not None:
                version = self._browser.version
        except Exception:
            pass

        self._launch_provenance = prov
        self._launch_provenance_detail = {
            "provenance": prov,
            "method": method,
            "binary_path": binary_path,
            "channel": channel,
            "version": version,
        }

        _status = (
            "REAL-CHROME" if prov == "real"
            else prov.upper().replace("_", "-") if prov in _FOREIGN_ENGINE_PROVENANCE
            else "BUNDLED-CHROMIUM"
        )
        _msg = (
            f"BrowserPool launch-provenance: {_status} | "
            f"method={method!r} binary={binary_path!r} "
            f"channel={channel!r} version={version!r}"
        )
        logger.info(_msg)
        if prov == "bundled":
            import sys as _sys
            print(
                f"\n{'='*70}\n⚠ {_msg}\n{'='*70}\n",
                file=_sys.stderr,
                flush=True,
            )

        # B1 beacon: write to run_diag.browser_identity EARLY (not at finalize) so
        # killed/OOM runs still get the identity.  KS ENTERJOBS_BROWSER_IDENTITY_BEACON
        # (default on).  Uses ENTERJOBS_DIAG_RUN_ID inherited from run_json.py's env.
        # Format: "{prov}:{version}" (version may be None → "real:None" is fine).
        try:
            import os as _bos
            _ks = _bos.getenv("ENTERJOBS_BROWSER_IDENTITY_BEACON", "").strip().lower()
            if _ks not in ("0", "false", "no"):
                _run_id = _bos.getenv("ENTERJOBS_DIAG_RUN_ID", "").strip()
                if _run_id:
                    _identity = f"{prov}:{version}"
                    try:
                        from db.store import record_run_browser_identity as _rrbi
                    except ImportError:
                        try:
                            from job_search.db.store import record_run_browser_identity as _rrbi  # type: ignore
                        except ImportError:
                            _rrbi = None
                    if _rrbi is not None:
                        _rrbi(_run_id, _identity)
                        logger.debug(
                            "B1 beacon: wrote browser_identity=%r run_id=%s",
                            _identity, _run_id,
                        )
        except Exception as _b1_exc:
            logger.debug("B1 beacon write failed (non-fatal): %s", _b1_exc)

    def _gate_bundled_risk(self, is_bundled: bool, accept_detection_risk: bool) -> None:
        """RC-6: Agent-facing non-real-Chrome risk gate.

        Called right after the browser launch provenance is known — both the
        ephemeral start() path and the persistent-context ladder call this.

        is_bundled:
            True when the resolved browser is Patchright's bundled 'Chrome for
            Testing', not a real installed Google Chrome binary.
        accept_detection_risk:
            False (the default) → raise BundledChromiumRiskError so the agent
            sees the full structured warning and must CONSCIOUSLY opt in.
            True → record an acknowledgement, emit a loud stderr warning, and
            proceed in a flagged-degraded state (no raise).

        Reuses RC-3 provenance detail (_launch_provenance_detail) for context.
        No-op when is_bundled=False (real Chrome — gate not needed).
        """
        if not is_bundled:
            return  # real Chrome path — no gate needed
        # EnterWeb: the MCP tools never pass accept_detection_risk, so a machine that can only run
        # bundled Chromium (e.g. Linux without sudo for Chrome) opts in once via env instead.
        if not accept_detection_risk and os.getenv("STEALTH_ACCEPT_BUNDLED_CHROMIUM", "").strip().lower() in (
                "1", "true", "yes", "on"):
            accept_detection_risk = True

        prov = self._launch_provenance_detail or {}
        channel_val = prov.get("channel") or (
            _engines.playwright_channel(_engines.preferred_channel_name()) or "")
        version_val = prov.get("version") or "unknown"

        risk_gate = {
            "verdict": "NOT_REAL_CHROME",
            "browser": "Patchright bundled 'Chrome for Testing'",
            "version": version_val,
            "risk": (
                "LIKELY BOT-FLAG / DETECTION / STEALTH-PROTOCOL BREAK. "
                "Google sign-in, Cloudflare Turnstile, and ATS bot-detectors "
                "fingerprint and reject this binary. The stealth protocol cannot "
                "fully compensate — the binary itself is a primary fingerprint "
                "signal that anti-detection flags and entropy measures cannot mask."
            ),
            "remediation": [
                "Install real Google Chrome: https://www.google.com/chrome/",
                (
                    f"Ensure BROWSER_CHANNEL=chrome env var is set "
                    f"(current value: {channel_val!r})"
                ),
                (
                    "On Windows: Registry HKCU/HKLM 'App Paths\\\\chrome.exe' lookup "
                    "failed — verify chrome.exe is installed and the Registry entry exists"
                ),
                "After installing Chrome, restart the apply session to pick it up",
            ],
            "default_action": "ABORT",
            "override": (
                "Pass accept_detection_risk=True to create_persistent_context() or "
                "acquire_context() to proceed in flagged-degraded mode "
                "(acknowledgement will be recorded on the pool instance)"
            ),
            "message": (
                "RC-6 RISK GATE: browser is NOT real Chrome (bundled Chromium detected). "
                "Detection risk HIGH — likely bot-flag / stealth-protocol break. "
                "Default action = ABORT. "
                "Remediation: install real Google Chrome, set BROWSER_CHANNEL=chrome, "
                "then restart the apply session. "
                "Override: pass accept_detection_risk=True to proceed anyway."
            ),
        }

        if not accept_detection_risk:
            import sys as _sys
            _lines = [
                "",
                "=" * 70,
                "RC-6 RISK GATE — ABORTING: browser is NOT real Chrome.",
                f"  Browser : {risk_gate['browser']} (version={version_val})",
                f"  Risk    : {risk_gate['risk']}",
                "  Remediation:",
            ]
            for _r in risk_gate["remediation"]:
                _lines.append(f"    • {_r}")
            _lines += [
                f"  Override: {risk_gate['override']}",
                "=" * 70,
                "",
            ]
            print("\n".join(_lines), file=_sys.stderr, flush=True)
            raise BundledChromiumRiskError(risk_gate)

        # accept_detection_risk=True — proceed flagged-degraded, record ack.
        import datetime as _dt
        import sys as _sys
        self._accept_risk_acknowledged = {
            "accepted_at": _dt.datetime.utcnow().isoformat() + "Z",
            "provenance": prov,
            "risk_gate": risk_gate,
        }
        _ack = (
            "RC-6 RISK GATE: accept_detection_risk=True acknowledged — "
            "proceeding with BUNDLED Chromium (flagged-degraded). "
            "Detection risk HIGH. Ack recorded."
        )
        logger.warning("BrowserPool: %s", _ack)
        print(
            f"\n{'=' * 70}\n⚠ {_ack}\n{'=' * 70}\n",
            file=_sys.stderr,
            flush=True,
        )

    @classmethod
    async def get(cls) -> "BrowserPool":
        """Get (or create) the singleton BrowserPool instance."""
        if cls._instance is None:
            async with cls._init_lock:
                if cls._instance is None:
                    cls._instance = BrowserPool()
        return cls._instance

    async def start(self, accept_detection_risk: bool = False) -> None:
        """
        Initialize Playwright and launch the shared Chromium browser.

        This is called lazily on first use — no browser process is started until
        a scraper actually needs it.

        Args:
            accept_detection_risk: RC-6 override.  When the launch falls back to
                bundled Chromium (not real Chrome), the default is ABORT —
                BundledChromiumRiskError is raised so the agent can make a
                conscious choice.  Pass True to proceed in flagged-degraded mode
                (ack is recorded; detection risk remains HIGH).

        Docker-optimized launch flags:
          --no-sandbox                    Containers can't use the Chrome sandbox (no
                                          user namespaces in most container runtimes)
          --disable-dev-shm-usage         Chrome uses /dev/shm for shared memory; Docker
                                          defaults to 64MB which causes crashes — this
                                          flag falls back to /tmp instead
          --disable-gpu                   No GPU in Railway containers; avoids GPU init
                                          errors and log noise
          --disable-blink-features=...    Disables the AutomationControlled blink flag
                                          so target sites don't see webdriver fingerprint
          --font-render-hinting=none      Consistent font rendering on headless Linux
                                          without desktop font infrastructure
        """
        if self._started:
            return

        async with self._start_lock:
            if self._started:
                return

            try:
                try:
                    from anti_detection.mysterium_proxy import get_dynamic_proxy_url
                    proxy_url = get_dynamic_proxy_url()
                except ImportError:
                    proxy_url = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
                self._launched_proxy_url = proxy_url

                # The engine x channel matrix, resolved ONCE and logged with its
                # reasons. need="ephemeral" is the widest need — every engine can
                # launch() — so this is the only path the Firefox engine can ever
                # reach; the persistent + CDP paths resolve their own, narrower
                # needs, which is what keeps a Firefox driver out of the
                # Chromium-only APIs. The plan reproduces the old inline cascade:
                # the Firefox engine first when it is preferred and installed,
                # falling through to the Chromium engine on a launch failure.
                # Each Chromium engine then runs the RC-3 ladder below
                # (executable_path -> real channel -> bundled), with the RC-3
                # provenance record and the RC-6 bundled-risk gate.
                resolution = _engines.resolve(need="ephemeral", host=_host)
                _engines.log_resolution(resolution, logger)

                # OS-window sizing: keep the Chromium window from overflowing
                # small laptop screens. Width/height = viewport + chrome margin
                # (titlebar + tabs + address bar). Position offset (+20,+20)
                # keeps the window off the screen edge so the user can grab the
                # titlebar.
                _channel, _launch_kwargs = self._build_launch_config(proxy_url, resolution.channel)
                # RC-3 / COMBO-FIX: separate executable_path from the base kwargs
                # so each ladder rung passes EXACTLY the args it needs.
                # Passing channel= AND executable_path= together on the first attempt
                # caused benign Patchright channel-resolver failures on Windows.
                # Ladder order (per Chromium engine in the resolved plan):
                #   Rung 1: executable_path-only (real Chrome, no channel= to avoid
                #            resolver conflict) — PRIMARY real-Chrome path.
                #   Rung 2: the engine's resolved channel order (real channel via the
                #            Patchright resolver, then bundled Chromium — last
                #            resort, loud warning, detection risk).
                # `_channel` is an engines channel NAME ('bundled' = no channel);
                # provenance/warnings keep recording the Playwright value (None
                # for bundled), exactly as before the engines layer.
                _pw_channel = _engines.playwright_channel(_channel)
                _exe = _launch_kwargs.get("executable_path")
                _kw_base = {k: v for k, v in _launch_kwargs.items()
                            if k != "executable_path"}
                _BUNDLED = _engines.channels.BUNDLED

                last_error = None
                for _engine, _plan_channels in resolution.plan:
                    _is_chromium = _engine.capabilities()["browser_family"] == "chromium"
                    _driver = await _engine.start()
                    _kwargs = _engine.normalize_launch_kwargs(
                        _kw_base, headless=HEADLESS, proxy_url=proxy_url)
                    _browser = None
                    _used_channel = None
                    _prov_method: Optional[str] = None
                    _prov_binary: Optional[str] = None

                    # Rung 1 — executable_path-only (real Chrome, resolver-free)
                    if _is_chromium and _exe:
                        try:
                            _browser = await _engine.launch(
                                _driver, _BUNDLED, executable_path=_exe, **_kwargs)
                            _used_channel = _channel
                            _prov_method, _prov_binary = "executable_path", _exe
                            logger.info(
                                "BrowserPool: launched real Chrome via executable_path=%s", _exe
                            )
                        except Exception as e_exe:
                            last_error = e_exe
                            logger.debug(
                                "BrowserPool: executable_path=%s launch failed (%s) "
                                "— trying channel rung",
                                _exe, e_exe,
                            )

                    # Rung 2+ — the resolved channel order for this engine
                    if _browser is None:
                        for _ch in _plan_channels:
                            if _is_chromium and _ch == _BUNDLED:
                                # Rung 3 — bundled Chromium (last resort): never silent.
                                self._emit_bundled_chromium_warning(
                                    _pw_channel or "none",
                                    last_error or Exception(
                                        "no channel or executable_path configured"),
                                )
                            try:
                                _browser = await _engine.launch(_driver, _ch, **_kwargs)
                                _used_channel = _ch
                                if _is_chromium:
                                    _prov_method = "bundled" if _ch == _BUNDLED else "channel"
                                else:
                                    _prov_method = _engine_provenance_label(_engine)
                                if _prov_method == "channel":
                                    logger.info(
                                        "BrowserPool: launched real Chrome via channel=%s "
                                        "(executable_path rung failed: %s)",
                                        _ch, last_error,
                                    )
                                break
                            except Exception as e:
                                last_error = e
                                _next = resolution.next_after(_engine, _ch)
                                logger.warning(
                                    "BrowserPool: %s launch (channel=%s) failed (%s); falling back to %s",
                                    _engine.name, _ch, e,
                                    f"{_next[0]}/{_next[1]}" if _next else "nothing left to try")
                    if _browser is None:
                        await _engine.stop(_driver)
                        continue

                    self._engine = _engine
                    if _engine.driver_is_playwright:
                        self._playwright = _driver
                    else:
                        self._driver = (_engine, _driver)
                    self._browser = _browser

                    if not _is_chromium:
                        # B1 (v0.1.61 WALLS): Firefox-engine provenance write. This
                        # branch returns before the Chromium ladder's gate, so it
                        # instruments its own provenance independently (RT-5/R2-1a).
                        self._record_launch_provenance(_prov_method, None, None)
                    else:
                        # RC-3: record and emit provenance now that we know which binary launched.
                        self._record_launch_provenance(_prov_method, _prov_binary, _pw_channel)

                        # RC-6: agent-facing non-real-Chrome risk gate (dep: RC-3 provenance).
                        # Default = ABORT when bundled Chromium was the only option.
                        # On raise: close the just-launched browser so the pool stays in a
                        # consistent "not started" state — caller can retry with override.
                        try:
                            self._gate_bundled_risk(
                                _prov_method == "bundled", accept_detection_risk
                            )
                        except BundledChromiumRiskError:
                            try:
                                await self._browser.close()
                            except Exception:
                                pass
                            self._browser = None
                            raise

                    self._started = True
                    # BS-4: record PID best-effort (ephemeral browser — no profile dir
                    # to anchor on, so _capture_browser_pid falls back to the youngest
                    # chrome process heuristic). Chromium only, as before.
                    if _is_chromium:
                        self._launched_browser_pid = _capture_browser_pid(None)
                    # `launch_note()` carries the tier marker the old line had —
                    # "C++ stealth active" for the Firefox engine, empty for
                    # Chromium — so operators can still grep the stealth tier.
                    _note = _engine.launch_note()
                    logger.info(
                        f"BrowserPool: {_engine.capabilities()['browser_family']} launched via "
                        f"{_engine.name}{' — ' + _note if _note else ''} "
                        f"(channel={_used_channel}, "
                        f"max_concurrent={MAX_CONCURRENT}, "
                        f"browsers_path={os.getenv('PLAYWRIGHT_BROWSERS_PATH', 'default')}, "
                        f"pid={self._launched_browser_pid!r})"
                    )
                    return
                raise last_error if last_error is not None else _engines.NoEngineAvailable(
                    f"no engine in the resolved plan could launch: {resolution.summary()}")

            except ImportError:
                logger.error(
                    "BrowserPool: No browser package installed. "
                    "Ensure camoufox, patchright, or playwright>=1.40.0 is in requirements.txt"
                )
                raise
            except Exception as e:
                logger.error(f"BrowserPool: Failed to launch browser: {e}")
                self._started = False
                raise

    async def stop(self) -> None:
        """Shutdown browser and Playwright/Camoufox cleanly (called from lifespan shutdown)."""
        # Persistent on-disk profile context: mark the profile clean BEFORE
        # closing so the next launch restores tabs without a crash bubble.
        if self._persistent_chrome_context is not None:
            try:
                if self._persistent_profile_dir:
                    _mark_profile_clean(self._persistent_profile_dir, self._profile_directory or "Default")
                await self._persistent_chrome_context.close()
            except Exception as e:
                logger.warning(f"BrowserPool: Error closing persistent context: {e}")
            self._persistent_chrome_context = None
            # U1b teardown: release the cross-process .ej_lease marker so this
            # profile re-enters the available set for the next process to re-rank
            # and re-claim.  Also write .ej_last_good when this context was the
            # authed warm pool slot (guard: leased_dir == persistent_profile_dir).
            if self._leased_profile_dir:
                if self._leased_profile_dir == self._persistent_profile_dir:
                    _mark_profile_last_good(self._leased_profile_dir)
                _release_pool_slot(self._leased_profile_dir)
                self._leased_profile_dir = None
        if self._attached_browser is not None:
            try:
                await self._attached_browser.close()   # connect_over_cdp: disconnects only
            except Exception as e:
                logger.warning(f"BrowserPool: Error disconnecting attached browser: {e}")
            self._attached_browser = None

        if self._browser:
            try:
                await self._browser.close()
            except Exception as e:
                logger.warning(f"BrowserPool: Error closing browser: {e}")
            self._browser = None

        # The engine owns its driver's shutdown: __aexit__ for Camoufox's
        # context manager, Playwright's .stop() for the chromium engines. BOTH
        # slots are drained — the old code stopped whichever one it found first
        # and leaked the other if a process held one of each.
        if self._driver is not None:
            _eng, _drv = self._driver
            try:
                await _eng.stop(_drv)
            except Exception as e:
                logger.warning(f"BrowserPool: Error stopping {_eng.name}: {e}")
            self._driver = None
        if self._playwright:
            _eng = self._engine if (self._engine is not None
                                    and self._engine.driver_is_playwright) else None
            try:
                if _eng is not None:
                    await _eng.stop(self._playwright)
                else:
                    await self._playwright.stop()
            except Exception as e:
                logger.warning(f"BrowserPool: Error stopping playwright: {e}")
            self._playwright = None
        self._engine = None

        self._started = False
        logger.info("BrowserPool: Shutdown complete")

    def get_fingerprint_kwargs(self) -> dict:
        """
        Return a dict of Playwright new_context() kwargs derived from a
        statistically realistic browser fingerprint.

        If BrowserForge is not installed the dict falls back to safe static
        values so callers never have to branch on BROWSERFORGE_AVAILABLE.

        Returns:
            dict with keys: user_agent, viewport, locale, device_scale_factor
        """
        _static_ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        # Local + real Chrome: present Chrome's OWN fingerprint. Native UA agrees
        # with Client Hints AND navigator.platform automatically, real Apple GPU
        # restores WebGL, and the real display drives screen size + Retina DPR.
        # Overriding any of these on real Chrome only creates the contradictions
        # bot-detectors flag, so we return None and let the browser defaults win.
        if _REAL_CHROME_LOCAL:
            return {
                "user_agent": None,
                "viewport": None,
                "locale": "en-US",
                "device_scale_factor": None,
            }
        dpr = _device_scale_factor()
        if BROWSERFORGE_AVAILABLE:
            try:
                headers = _header_gen.generate()
                return {
                    "user_agent": headers.get("User-Agent", _static_ua),
                    "viewport": _random_viewport(),
                    "locale": "en-US",
                    "device_scale_factor": dpr,
                }
            except Exception as exc:
                logger.warning(f"BrowserPool: fingerprint generation failed — {exc}; using static UA")

        return {
            "user_agent": _static_ua,
            "viewport": _random_viewport(),
            "locale": "en-US",
            "device_scale_factor": dpr,
        }

    def set_city_context(self, city: str = None, state: str = None):
        """Set the default geolocation and timezone for new browser contexts."""
        if not city:
            self._geo_context = None
            return
        try:
            from anti_detection.utils.geolocation import get_city_coordinates, get_city_timezone
            coords = get_city_coordinates(city, state)
            tz = get_city_timezone(city, state)
            if coords:
                self._geo_context = {
                    "geolocation": {"latitude": coords[0], "longitude": coords[1]},
                    "timezone_id": tz,
                    "locale": "en-US",
                    "permissions": ["geolocation"],
                }
                logger.debug("Browser context geo set to %s, %s (%s)", city, state, tz)
        except Exception as e:
            logger.debug("Could not set city context: %s", e)
            self._geo_context = None

    async def _ensure_browser(
        self,
        _caller_holds_semaphore: bool = False,
        accept_detection_risk: bool = False,
    ) -> None:
        """Ensure the browser is started, connected, and on the current proxy.

        Handles:
          1. Proxy rotation detection — restarts browser if proxy URL changed
             (only when no OTHER contexts are active, to avoid killing them)
          2. Lazy start on first use
          3. Auto-restart if the browser process died

        Called by both acquire_context() and create_persistent_context()
        so all safety logic lives in one place.

        Args:
            _caller_holds_semaphore: True when called from inside
                ``async with self._semaphore:`` (i.e. acquire_context).
                The caller's own slot is excluded from the "active contexts"
                count so we don't block restart on ourselves.
            accept_detection_risk: RC-6 override — threaded to start().
                False (default) = ABORT if only bundled Chromium is available.
                True = proceed flagged-degraded with ack recorded.

        Restart safety: checks BOTH the semaphore (short-lived scraper
        contexts) AND ``_persistent_context_count`` (long-lived auto-apply
        contexts). Restart only happens when no OTHER context of either
        kind is active — otherwise a proxy change would kill a live session.
        """
        # Detect proxy URL changes (e.g., Mysterium reconnect changed port)
        if self._started:
            try:
                from anti_detection.mysterium_proxy import get_dynamic_proxy_url
                current_proxy = get_dynamic_proxy_url()
            except ImportError:
                current_proxy = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
            if current_proxy != self._launched_proxy_url:
                # How many semaphore slots belong to OTHER callers?
                # If _caller_holds_semaphore, one slot is ours — exclude it.
                other_semaphore = MAX_CONCURRENT - self._semaphore._value
                if _caller_holds_semaphore:
                    other_semaphore -= 1
                semaphore_clear = other_semaphore == 0
                persistent_clear = self._persistent_context_count == 0
                if semaphore_clear and persistent_clear:
                    logger.warning(
                        "BrowserPool: Proxy changed (%s -> %s) — restarting (no other contexts active)",
                        self._launched_proxy_url, current_proxy,
                    )
                    await self.stop()
                else:
                    logger.info(
                        "BrowserPool: Proxy changed but other contexts still active "
                        "(other_semaphore=%d, persistent=%d) — deferring restart",
                        other_semaphore,
                        self._persistent_context_count,
                    )

        # Lazy start on first use
        if not self._started:
            await self.start(accept_detection_risk=accept_detection_risk)

        # Auto-restart if browser process died
        if self._browser is None or not self._browser.is_connected():
            logger.warning("BrowserPool: Browser disconnected — restarting...")
            self._started = False
            await self.start(accept_detection_risk=accept_detection_risk)

    def _build_launch_config(self, proxy_url: Optional[str],
                             channel: Optional[str] = None) -> "tuple[str, dict]":
        """Build (channel, launch_kwargs) for Chromium — single source of truth
        shared by start() (ephemeral browser) and the persistent-profile launch.

        `channel` is an engines CHANNEL NAME ('chrome' | 'chromium' | 'msedge' |
        'bundled'); None means "whatever BROWSER_CHANNEL prefers", which is what
        engines.preferred_channel_name() computes — identical to the
        os.getenv("BROWSER_CHANNEL", "chrome") this used to read inline, with ""
        still meaning the bundled browser. engines.playwright_channel() turns
        'bundled' back into None at the launch boundary.

        Returns that channel name and the kwargs dict of
        headless/args/proxy/downloads_path. launch_persistent_context()
        accepts the same launch kwargs, so it can spread this dict directly.
        """
        vp_w = _LAUNCH_VP["width"]
        vp_h = _LAUNCH_VP["height"]
        # Prefer real, Apple-signed Google Chrome (channel="chrome") over
        # Playwright's bundled Chromium. On macOS the bundled binary is
        # unsigned, so TCC (Privacy & Security) silently denies real
        # camera/mic hardware to it; real Chrome is TCC-trusted, so
        # getUserMedia() returns a live device after a one-time macOS
        # camera grant to Google Chrome. Real Chrome is also less
        # detectable (Patchright recommends it). BROWSER_CHANNEL="" (empty)
        # forces the bundled-Chromium path.
        _channel = channel if channel is not None else _engines.preferred_channel_name()
        # Stealth-positive / harmless flags — always applied.
        # DO NOT try to strip --disable-blink-features=AutomationControlled.
        # Patchright's driver injects it UNCONDITIONALLY (chromiumSwitches.js), and on
        # real Chrome (channel=chrome) it is LOAD-BEARING: it is the ONLY thing setting
        # navigator.webdriver=false. Patchright cannot patch the real-Chrome binary,
        # add_init_script overrides of navigator are neutralized by Patchright's main-world
        # isolation (see STEALTH_BROWSER_REFERENCE.md §6), and Patchright ships no JS
        # webdriver patch. So stripping the flag (e.g. via ignore_default_args) flips
        # navigator.webdriver back to TRUE — a hard, website-detectable audit failure.
        # The cost of keeping it: real stable Chrome shows the "unsupported command-line
        # flag" banner (--disable-infobars is ignored on Chrome/Chromium/Edge per
        # Patchright's own comment). That banner is browser chrome, NOT visible to page
        # JS — it is a screen-share/proctor tell only, never a web-fingerprint tell. To
        # lose the banner AND keep webdriver=false, switch to Patchright's bundled patched
        # Chromium (BROWSER_CHANNEL="") — verify with audit_detectability after any change.
        _base_args = [
            "--disable-background-networking",
            "--disable-default-apps",
            "--no-first-run",
            "--no-default-browser-check",
            # navigator.languages = ["en-US","en"] NATIVELY on BOTH the main thread AND Web
            # Workers (matches real Chrome). Without this, Playwright's `locale` option forced
            # the main thread to a single ["en-US"] while the worker reported the real two-element
            # array → worker_consistency hard-failed. Native arg keeps both scopes identical.
            "--accept-lang=en-US,en",
            "--font-render-hinting=none",
            f"--window-size={vp_w + 20},{vp_h + 80}",
            "--window-position=20,20",
            # Suppress crash-restore UI on relaunch (BS-2). Login continuity rides
            # COOKIES (Fix-23 snapshots + Chrome's own cookie DB), not restored tabs —
            # so the "Restore pages?" bubble and the session-crashed banner are always
            # unwanted. Applied to all launches (ephemeral + persistent); harmless on
            # ephemeral because there is no prior session to restore.
            "--hide-crash-restore-bubble",
            "--disable-session-crashed-bubble",
        ]
        # Extensions are disabled by default (stealth + speed). Enable them so a
        # credential-manager extension (1Password / Bitwarden / Dashlane) can load and
        # provide passkeys — set STEALTH_ENABLE_EXTENSIONS=1 and install the manager in
        # the stealth profile. Kept opt-in so the default loop's fingerprint is unchanged.
        if os.getenv("STEALTH_ENABLE_EXTENSIONS", "").strip().lower() not in (
            "1", "true", "yes", "on"):
            _base_args.append("--disable-extensions")
        if os.getenv("ENABLE_WEB_BLUETOOTH", "").strip() in ("1", "true", "True"):
            # EXPERIMENTAL: try to enable Web Bluetooth for cross-device
            # (caBLE) passkey sign-in. OFF by default so the normal loop's
            # fingerprint is unchanged.
            # NOTE: Chromium often STILL suppresses the Web-Bluetooth chooser
            # under CDP automation regardless of this flag; also requires a
            # one-time macOS Bluetooth TCC grant to Google Chrome
            # (System Settings > Privacy & Security > Bluetooth).
            _base_args.append("--enable-features=WebBluetooth,WebBluetoothNewPermissionsBackend")
        # ── Memory-budget flags (FINGERPRINT-NEUTRAL, default OFF) ──────────────
        # Largest steady-state RSS lever on the dual-Chromium footprint is the
        # uncapped V8 old-space + disk cache. These two flags cap them WITHOUT
        # altering anything a page can fingerprint (no GPU/sandbox/process-model
        # change — those are bot tells and are deliberately omitted just below).
        # Gated behind POTATO_BROWSER and DEFAULT OFF so the live fingerprint is
        # byte-identical to today until a real audit_detectability test enables it.
        #   * --js-flags=--max-old-space-size=<MB>  → caps the V8 old-space heap
        #   * --disk-cache-size=<bytes>             → caps the HTTP disk cache
        # NEVER add --disable-gpu / --single-process / --no-sandbox /
        # --disable-dev-shm-usage / --renderer-process-limit here — each is a
        # documented bot tell on a real headed Mac (see the container block below).
        # DECIDED 2026-06-28: auto-enabled with POTATO_MODE (weak machine) via main.js
        # sidecar env — RAM-only + fingerprint-neutral; gated on a live heavy-ATS
        # functional check. Explicit POTATO_BROWSER (incl 0) overrides.
        if os.getenv("POTATO_BROWSER", "").strip().lower() in ("1", "true", "yes", "on"):
            try:
                _heap_mb = int(os.getenv("POTATO_HEAP_MB", "512").strip())
            except (TypeError, ValueError):
                _heap_mb = 512
            try:
                _cache_bytes = int(os.getenv("POTATO_DISK_CACHE_BYTES", str(64 * 1024 * 1024)).strip())
            except (TypeError, ValueError):
                _cache_bytes = 64 * 1024 * 1024
            _base_args.append(f"--js-flags=--max-old-space-size={_heap_mb}")
            _base_args.append(f"--disk-cache-size={_cache_bytes}")
        # Container-only flags. --disable-gpu kills WebGL (a real Mac
        # always has it, so its absence is a bot tell) and --no-sandbox
        # lowers authenticity. Required in Docker/Railway, harmful on a
        # local headed Mac — so only add them in a container.
        _container_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ]
        # WebRTC IP-leak guard — ONLY when routing through a proxy.
        # Without this, WebRTC emits ICE candidates from the real local
        # + public IP even though HTTP traffic exits via the proxy — the
        # site sees proxy-IP-over-HTTP vs real-IP-over-WebRTC and flags
        # the proxy (and deanonymizes the user). Forcing the handling
        # policy routes WebRTC through the proxied interface only. Off
        # when no proxy, so direct/local browsing keeps normal real-Chrome
        # WebRTC behavior (which is itself human).
        _proxy_args = (
            ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
            if proxy_url else []
        )

        # CB1 — Survivable-Chrome CDP endpoint (bugs 2/3/11, B-cdp).
        # When ENTERJOBS_CDP_SURVIVE=1 AND ENTERJOBS_CDP_ENDPOINT_FILE is set,
        # append --remote-debugging-port=0 so Chrome self-assigns a free OS port
        # and writes the real ws endpoint to <profile>/DevToolsActivePort on startup.
        # A later round can then reattach via connect_over_cdp() without launching
        # a new browser — enabling Chrome to outlive the stdio-MCP process death.
        # Default OFF (env unset) → _cdp_survive_args is empty, launch is byte-
        # identical to today.  NEVER use the pipe transport flag (blocks external
        # CDP attach; only the port= variant allows a later round to reattach).
        _cdp_survive = (
            os.getenv("ENTERJOBS_CDP_SURVIVE", "").strip().lower() in ("1", "true", "yes", "on")
            and bool(os.getenv("ENTERJOBS_CDP_ENDPOINT_FILE", "").strip())
        )
        _cdp_survive_args = ["--remote-debugging-port=0"] if _cdp_survive else []
        # Playwright/Patchright stores each completed download in
        # `downloads_path` under a GUID name (NOT the real filename). Point it
        # at a PRIVATE interim dir so those GUID artifacts never clutter the
        # user's ~/Downloads. The MCP server's per-page `download` handler
        # copies each file OUT to STEALTH_DOWNLOAD_DIR (~/Downloads) under its
        # real suggested_filename via download.save_as().
        import tempfile
        _dl_dir = os.path.join(tempfile.gettempdir(), "stealth_downloads_interim")
        os.makedirs(_dl_dir, exist_ok=True)
        _launch_kwargs = dict(
            headless=HEADLESS,  # Set BROWSER_VISIBLE=1 to watch live
            args=((_container_args if _IS_CONTAINER else []) + _base_args + _proxy_args + _cdp_survive_args),
            proxy={"server": proxy_url} if proxy_url else None,
            downloads_path=_dl_dir,
            # Playwright defaults chromium_sandbox=False, which injects --no-sandbox
            # (the "unsupported flag" banner). On a local Mac that both weakens
            # security AND is an automation tell — so ENABLE the sandbox locally.
            # Containers can't run the sandbox, so keep it off there.
            chromium_sandbox=(not _IS_CONTAINER),
        )

        # Bug 5b — belt-and-suspenders: when the channel is "chrome", ALSO
        # resolve the real binary path and pass it as executable_path= so
        # Patchright forces the real Chrome binary even when its Windows
        # Registry lookup misses (per-user HKCU vs HKLM hive, or 32-bit-on-
        # 64-bit hive, or ensure_real_chrome()'s msiexec was UAC-blocked).
        # Function-local import keeps this frozen-safe (no import-time FS read).
        if _channel == "chrome":
            try:
                from enterjobs_runtime.browser_setup import real_chrome_path as _rcp
            except ImportError:
                try:
                    from browser_setup import real_chrome_path as _rcp
                except ImportError:
                    try:  # EnterWeb standalone resolver (env override / known paths / PATH shim)
                        from anti_detection.chrome_locator import real_chrome_path as _rcp
                    except ImportError:
                        _rcp = None  # type: ignore[assignment]
            if _rcp is not None:
                _exe = _rcp()
                if _exe:
                    _launch_kwargs["executable_path"] = _exe
                    logger.info(
                        "BrowserPool: executable_path=%s forced for channel=%s "
                        "(belt-and-suspenders over Registry lookup)",
                        _exe, _channel,
                    )

        return _channel, _launch_kwargs

    async def _ensure_persistent_chrome_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: Optional[str] = None,
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
        accept_detection_risk: bool = False,
    ):
        """Launch (or reuse) a Chrome context bound to a STABLE on-disk profile
        via launch_persistent_context(), so cookies + storage + open-tab session
        persist across crashes/restarts. Returns the persistent BrowserContext.

        Crash-robustness: clears stale Singleton* locks left by a hard crash;
        if the profile is locked by a LIVE process (another browser on the same
        dir), falls back to a temp profile + warns (never disturbs the holder).

        Args:
            accept_detection_risk: RC-6 override — False (default) = ABORT via
                BundledChromiumRiskError if only bundled Chromium resolves.
                True = proceed flagged-degraded with ack recorded.
        """
        # Reuse a live persistent context (e.g. _ensure_session called twice).
        # An on("close") handler (set at creation) nulls this ref when the
        # context closes (incl. the MCP _cleanup() path that closes it directly),
        # so a non-None ref here is live.
        if self._persistent_chrome_context is not None:
            return self._persistent_chrome_context

        # need="persistent" filters the matrix to engines whose
        # capabilities()['supports_persistent_context'] is True — i.e. Chromium
        # only. This path has ALWAYS been Chromium-only (it called
        # .chromium.launch_persistent_context directly and never consulted
        # BROWSER_ENGINE), so resolving the narrower need is what preserves that.
        resolution = _engines.resolve(need="persistent", host=_host)
        _engines.log_resolution(resolution, logger)
        _engine = resolution.engine
        if self._playwright is None:
            self._playwright = await _engine.start()
        self._engine = _engine

        try:
            from anti_detection.mysterium_proxy import get_dynamic_proxy_url
            proxy_url = get_dynamic_proxy_url()
        except ImportError:
            proxy_url = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
        self._launched_proxy_url = proxy_url

        # Named-profile upgrade (2026-09-03): attach_profile request > STEALTH_PROFILE_NAME >
        # profiles/default.json. With none of these set, the resolution below is unchanged.
        profile_name: Optional[str] = None
        named_dir: Optional[str] = None
        _requested = self._requested_profile_dir
        _env_name = os.getenv("STEALTH_PROFILE_NAME", "").strip()
        _default_name = read_default_profile_name()
        if _requested:
            named_dir = _requested
            profile_name = self._requested_profile_name or os.path.basename(_requested.rstrip("/"))
        elif _env_name or _default_name:
            _nm = _env_name or _default_name
            named_dir = resolve_named_profile(_nm)
            if named_dir:
                profile_name = _nm
            else:
                logger.warning("BrowserPool: named profile %r not found under %s; using default resolution",
                               _nm, profiles_root())
        self._requested_profile_dir = None
        self._requested_profile_name = None

        # BS-3: reset from any prior fallback; re-set below if THIS launch also
        # falls back so stealth_browser sees a fresh origin-dir signal.
        self._fallback_origin_profile_dir = None

        # ── L1-carry: handoff-pinned relaunch ────────────────────────────────
        # When U3c (resolve_security_wall_login) sets _handoff_pinned_profile_dir
        # to the authed profile_dir (the one the human just wrote Google cookies
        # into), BYPASS the normal pool selection and force the relaunch onto
        # EXACTLY that dir.  This prevents the cascade/temp-fallback path from
        # landing on a fresh empty temp dir (which would come up logged-out).
        #
        # Protocol (in U3c, implemented in stealth_browser.py):
        #   1. U3a releases the .ej_lease on the authed dir (see release_profile_for_handoff).
        #   2. U3c sets pool._handoff_pinned_profile_dir = authed_dir.
        #   3. _ensure_persistent_chrome_context() (here) re-claims the lease
        #      via _try_claim_lease(), opens the context on that exact dir, and
        #      clears the pin.
        #   4. FAIL-CLOSED: if the authed dir is genuinely unavailable (still
        #      locked by a live sibling, impossible in normal U3c but defensive),
        #      raise rather than silently fall back to a temp profile — a temp
        #      profile coming up logged-out is the worse outcome.
        _pinned = self._handoff_pinned_profile_dir
        if _pinned:
            # Consume the pin immediately so a subsequent normal launch takes
            # the normal selection path.
            self._handoff_pinned_profile_dir = None
            _is_fallback = os.path.basename(_pinned).startswith("stealth_profile_fallback_")
            if _is_fallback:
                # The handoff was already on a cold temp dir — warn but proceed
                # (we can only give back what we had).
                logger.warning(
                    "L1-carry: handoff_pinned_profile_dir=%s is a fallback temp dir; "
                    "relaunch will proceed on it (may be logged-out).", _pinned,
                )
            # Re-claim the lease.  The U3a release cleared it; re-claim here.
            try:
                os.makedirs(_pinned, exist_ok=True)
            except OSError:
                pass
            if _try_claim_lease(_pinned):
                self._leased_profile_dir = _pinned
                profile_dir = _pinned
                logger.info(
                    "L1-carry: relaunch pinned to authed profile_dir=%s (lease re-claimed)",
                    profile_dir,
                )
            else:
                # Cannot re-claim the authed dir — fail-closed.
                raise RuntimeError(
                    f"L1-carry: handoff relaunch FAIL-CLOSED: cannot re-claim lease on "
                    f"authed profile_dir={_pinned!r} (held by a sibling?). "
                    f"The authed cookies are in this dir — relaunching on a different "
                    f"dir would lose the login. Caller must handle this error."
                )
        elif named_dir:
            # Named profile: launch on exactly that dir (never a temp fallback — a named
            # login must not silently come up logged-out).
            profile_dir = os.path.realpath(named_dir)
            os.makedirs(profile_dir, exist_ok=True)
            _st = _profile_lock_state(profile_dir)
            if _st == "dead":
                _clear_stale_profile_lock(profile_dir)
            elif _st in ("live", "unknown"):
                raise RuntimeError(
                    f"profile {profile_name!r} at {profile_dir} is locked by a live Chrome "
                    f"(see {'/'.join(_host.lock_names())}; state={_st}); "
                    f"close it or attach_pid to it instead")
            # Take the same cross-process .ej_lease the pool slots use: SingletonLock only
            # appears once Chrome is up, so two processes launching one named profile could
            # both pass the check above. Idempotent for our own pid (re-attach/switch back).
            if not _try_claim_lease(profile_dir):
                raise RuntimeError(
                    f"profile {profile_name!r} at {profile_dir} is leased by another live "
                    f"stealth-browser process (.ej_lease); close that session first")
            self._leased_profile_dir = profile_dir  # stop()/switch_session release it
            logger.info("BrowserPool: using named profile %r at %s", profile_name, profile_dir)
        else:
            _explicit = os.getenv("STEALTH_PROFILE_DIR", "").strip()
            _pool_on = os.getenv("STEALTH_PROFILE_POOL", "1").strip().lower() not in (
                "0", "false", "no", "off")
            if _explicit or not _pool_on:
                # Explicit per-instance profile (e.g. the autoapply loop) or pool disabled
                # — original behavior: use that dir, temp-fallback only if it's live-locked.
                profile_dir = _resolve_profile_dir()
                lock_state = _profile_lock_state(profile_dir)
                if lock_state == "dead":
                    # Provably-dead pid lock (crash recovery) — safe to clear + reuse.
                    _clear_stale_profile_lock(profile_dir)
                elif lock_state in ("live", "unknown"):
                    # 'live' = another browser holds this dir; 'unknown' = unparseable
                    # lock (fail closed — could be a running instance). Either way,
                    # never seize it: fall back to an isolated temp profile.
                    # BS-3: record the origin dir BEFORE overwriting profile_dir so
                    # stealth_browser can seed the fresh context from the rich snapshot.
                    _fallback_origin = profile_dir
                    import tempfile
                    profile_dir = tempfile.mkdtemp(prefix="stealth_profile_fallback_")
                    self._fallback_origin_profile_dir = _fallback_origin  # BS-3
                    # U1c: mark this temp dir as strictly cold so it can never be
                    # mistaken for an authed warm session.  _score_profile_warmth()
                    # returns a forced-low score when .ej_cold is present (U1a).
                    try:
                        open(os.path.join(profile_dir, ".ej_cold"), "w").close()
                    except OSError:
                        pass
                    self._profile_is_cold = True
                    logger.warning(
                        "BrowserPool: profile lock is %s; falling back "
                        "to a cold-profile temp dir (%s) — expect login wall.",
                        lock_state, profile_dir,
                    )
            else:
                # Auto-routed persistent pool: lease the warmth-ranked BEST AVAILABLE
                # slot (U1b cross-process cascade).  Slot 1 = the existing default profile
                # (current logins persist); stale locks reclaimed inside _lease_pool_slot.
                # All slots busy → throwaway fallback.
                # U1b: reset any prior lease tracking (a previous run may have set it).
                self._leased_profile_dir = None
                _wipe_stale_fallback_profiles()
                profile_dir = _lease_pool_slot()
                if profile_dir is None:
                    # BS-3: record the env-designated origin dir so stealth_browser can
                    # seed the fresh temp context from the origin's rich snapshot.
                    self._fallback_origin_profile_dir = _resolve_profile_dir()
                    import tempfile
                    profile_dir = tempfile.mkdtemp(prefix="stealth_profile_fallback_")
                    # U1c: mark this temp dir as strictly cold so it can never be
                    # mistaken for an authed warm session.  _score_profile_warmth()
                    # returns a forced-low score when .ej_cold is present (U1a).
                    try:
                        open(os.path.join(profile_dir, ".ej_cold"), "w").close()
                    except OSError:
                        pass
                    self._profile_is_cold = True
                    logger.warning(
                        "BrowserPool: all %d persistent pool slots are in use; falling "
                        "back to a cold-profile temp dir (%s) — expect login wall.",
                        _pool_size(), profile_dir,
                    )
                else:
                    # U1b: record the leased slot so teardown can release + mark last-good.
                    self._leased_profile_dir = profile_dir
                    logger.info("BrowserPool: leased persistent pool slot %s", profile_dir)
        # Pre-write prefs so Chrome sees a clean prior exit (suppresses crash
        # bubble). restore_on_startup=5 (NTP) keeps Chrome from auto-reopening
        # the prior tabs as a second window outside the CDP session (BS-2).
        # Launch on the sub-profile that actually holds the account (Chrome moves a managed account
        # to "Profile 1"); STEALTH_PROFILE_DIRECTORY overrides, STEALTH_AUTO_PROFILE_DIRECTORY=0 disables.
        profile_directory = os.getenv("STEALTH_PROFILE_DIRECTORY", "").strip() or None
        if not profile_directory and _env_flag("STEALTH_AUTO_PROFILE_DIRECTORY"):
            profile_directory = detect_profile_directory(profile_dir)
        _mark_profile_clean(profile_dir, profile_directory or "Default")

        _channel, launch_kwargs = self._build_launch_config(proxy_url, resolution.channel)
        launch_kwargs = dict(launch_kwargs)
        launch_kwargs["args"] = list(launch_kwargs.get("args", []))
        debug_port: Optional[int] = None
        if _debug_port_enabled() and not any(str(a).startswith("--remote-debugging-port")
                                             for a in launch_kwargs["args"]):
            # Loopback DevTools endpoint beside Patchright's pipe: lets attach_pid recover a
            # wedged driver by connect_over_cdp. Not visible to websites (verified: both transports
            # coexist; an attached client shares pages + cookies; detaching leaves the owner alive).
            debug_port = _free_port()
            launch_kwargs["args"].append(f"--remote-debugging-port={debug_port}")
        if profile_directory:
            launch_kwargs["args"].append(f"--profile-directory={profile_directory}")
            logger.info("BrowserPool: launching sub-profile %r inside %s", profile_directory, profile_dir)

        # UNIT K4: seed a SHARED Windows os_crypt key into this profile's Local
        # State IFF it is a brand-new profile launching with REAL Chrome, so saved
        # passwords become cross-decryptable across our Windows profiles (see the
        # _seed_shared_oscrypt_key docstring). No-op on non-Windows, on bundled
        # Chromium, and on any profile that already has a Local State (K5's job).
        # Pre-launch provenance for the persistent path == real Chrome iff the
        # resolved channel is "chrome" (which also forces executable_path=real).
        # Wrapped + never raises; runs BEFORE launch_persistent_context() below.
        _k4_provenance = "real" if _channel == "chrome" else "bundled"
        _seed_shared_oscrypt_key(profile_dir, _k4_provenance)

        # UNIT K5: one-time UNION of all pool profile Login Data files into the
        # shared store.  Guarded by a marker file so it runs EXACTLY ONCE per
        # installation (idempotent; second call returns immediately).
        # macOS = pure row-merge (Keychain key shared across profiles of the same
        # macOS user — no key handling needed here).
        # Windows = re-encrypt-with-shared-key any already-first-run profile whose
        # os_crypt key differs (done inside _run_k5_consolidation via
        # _k5_win_reencrypt_profile, function-local DPAPI, wrapped).
        # Provenance-gated ('real' only); never raises.
        _run_k5_consolidation(_k4_provenance)

        context_kwargs = self._build_context_kwargs(
            user_agent=user_agent, locale=locale, timezone_id=timezone_id,
            viewport=viewport, geolocation=geolocation,
            device_scale_factor=device_scale_factor,
        )
        merged = {**launch_kwargs, **context_kwargs}

        # RC-3 / COMBO-FIX: separate executable_path from base kwargs so each
        # rung passes EXACTLY the args it needs (same fix as start() ephemeral
        # path — avoids the benign channel+executable_path rejection on Windows).
        # The ladder itself — Rung 1 executable_path, then the engine's resolved
        # channel order (real channel, then bundled; a one-entry ['bundled'] plan
        # is retried once, ruling R-B) — lives in _launch_persistent_over_plan(),
        # and the LAST failure propagates exactly as before.
        _pw_channel = _engines.playwright_channel(_channel)
        _exe_persistent = merged.get("executable_path")
        _merged_base = {k: v for k, v in merged.items() if k != "executable_path"}

        def _on_bundled_rung(last_exc):
            # Rung 3 — bundled Chromium (last resort): never silent.
            self._emit_bundled_chromium_warning(
                _pw_channel or "none",
                last_exc or Exception("no channel or executable_path configured"),
            )

        # B1: track WHICH rung actually succeeded so the discriminator reports the
        # correct method even when Rung 1 fails and Rung 2 takes over.
        # Values: "executable_path" | "channel" | "bundled" | None (not yet set)
        _pc_outcome: dict = {}
        context = await _launch_persistent_over_plan(
            _engine, self._playwright, profile_dir, resolution.plan[0][1], _merged_base,
            executable_path=_exe_persistent, on_bundled=_on_bundled_rung,
            outcome=_pc_outcome)
        _pc_winning_rung: Optional[str] = _pc_outcome.get("rung")
        _pc_used_bundled = _pc_winning_rung == "bundled"  # RC-6: fell through to Rung 3

        # B1 (v0.1.61 WALLS): persistent-context path provenance write — independent
        # of the ephemeral start() write (RT-5/R2-1a).  This path is the DEFAULT
        # apply launch; it NEVER calls start() so the ephemeral instrumentation
        # does NOT fire here.
        # guard_unset_only=False: the persistent-context path is definitive for this
        # session — its provenance MUST be recorded regardless of whether an ephemeral
        # call ran earlier in-process (e.g. BrowserPool.get() singleton).
        try:
            if _pc_winning_rung == "bundled" or _pc_used_bundled:
                _pc_prov_method = "bundled"
                _pc_prov_binary = None
            elif _pc_winning_rung == "executable_path":
                _pc_prov_method = "executable_path"
                _pc_prov_binary = _exe_persistent
            elif _pc_winning_rung == "channel":
                _pc_prov_method = "channel"
                _pc_prov_binary = None
            else:
                # _pc_winning_rung is None — should not happen but treat conservatively
                _pc_prov_method = "bundled"
                _pc_prov_binary = None
            self._record_launch_provenance(
                _pc_prov_method, _pc_prov_binary, _pw_channel,
                guard_unset_only=False,
            )
        except Exception as _b1_pc_exc:
            logger.debug("B1: persistent-context provenance record failed (non-fatal): %s",
                         _b1_pc_exc)

        # RC-6: agent-facing non-real-Chrome risk gate for the persistent-context
        # launch path. Mirrors the gate in start() — dep: RC-3 provenance on the
        # pool. On raise: close the context we just opened so no orphan process is left.
        if _pc_used_bundled:
            try:
                self._gate_bundled_risk(True, accept_detection_risk)
            except BundledChromiumRiskError:
                try:
                    await context.close()
                except Exception:
                    pass
                raise

        await context.add_init_script(STEALTH_INIT_SCRIPT)

        # Null our cached ref when the context closes (direct close via the MCP
        # _cleanup path, crash, or pool.stop) so the next call relaunches cleanly
        # instead of handing back a dead context.
        def _on_persistent_close(*_a):
            self._persistent_chrome_context = None
        try:
            context.on("close", _on_persistent_close)
        except Exception:
            pass

        # P1a — attach standing driver-side listeners for new tabs, dialogs, and
        # downloads.  These push structured events into the optional ledger-sink
        # (self._side_effect_sink) so callers can observe side-effects without
        # polling.  Pure Playwright/Patchright DRIVER events — no page-world
        # injection, no add_init_script.  No-op when _side_effect_sink is None.
        self._attach_side_effect_listeners(context)

        self._persistent_chrome_context = context
        self._persistent_profile_dir = profile_dir
        self._profile_name = profile_name
        self._debug_port = debug_port
        self._profile_directory = profile_directory
        self._started = True
        try:
            record_launch(profile_dir, debug_port, profile_name, profile_directory)
        except Exception as e:
            logger.debug("BrowserPool: record_launch skipped (%s)", e)
        # BS-4: record PID of the persistent Chrome process.  The profile_dir is
        # a reliable anchor: _capture_browser_pid does an exact --user-data-dir match.
        self._launched_browser_pid = _capture_browser_pid(profile_dir)
        logger.info(
            "BrowserPool: persistent Chrome launched (pid=%r, profile=%s)",
            self._launched_browser_pid, profile_dir,
        )

        # CB1 — Survivable-Chrome post-launch: resolve CDP endpoint + detach.
        # Only active when ENTERJOBS_CDP_SURVIVE=1 AND ENTERJOBS_CDP_ENDPOINT_FILE set.
        # (a) Read the real ws endpoint from DevToolsActivePort (Chrome writes it on
        #     startup; line 1 = port, line 2 = /devtools/browser/<id>).
        # (b) Atomically write {ws_endpoint, http_port, pid, profile_dir, pgid} JSON
        #     to ENTERJOBS_CDP_ENDPOINT_FILE via os.replace (write-to-tmp + rename),
        #     so a reader never sees a partial file.
        # (c) Detach Chrome from the round's process group via os.setpgid() so that
        #     when the stdio-MCP process dies its SIGKILL/SIGHUP does NOT cascade to
        #     Chrome — the browser stays alive for the next round to reattach.
        # Default OFF → this entire block is a no-op (zero behaviour change).
        _cdp_endpoint_file = os.getenv("ENTERJOBS_CDP_ENDPOINT_FILE", "").strip()
        _cdp_survive_active = (
            os.getenv("ENTERJOBS_CDP_SURVIVE", "").strip().lower() in ("1", "true", "yes", "on")
            and bool(_cdp_endpoint_file)
        )
        if _cdp_survive_active:
            try:
                _devtools_port_file = os.path.join(profile_dir, "DevToolsActivePort")
                # Chrome writes DevToolsActivePort shortly after startup — poll briefly.
                import time as _time
                _dp_content = None
                for _wait_i in range(20):  # up to 2s
                    if os.path.exists(_devtools_port_file):
                        try:
                            _dp_content = open(_devtools_port_file, "r").read().strip()
                        except OSError:
                            pass
                        if _dp_content:
                            break
                    _time.sleep(0.1)

                _ws_endpoint = None
                _http_port = None
                if _dp_content:
                    _dp_lines = _dp_content.splitlines()
                    _http_port_str = _dp_lines[0].strip() if _dp_lines else ""
                    _browser_path = _dp_lines[1].strip() if len(_dp_lines) > 1 else ""
                    try:
                        _http_port = int(_http_port_str)
                    except (ValueError, TypeError):
                        _http_port = None
                    if _http_port and _browser_path:
                        _ws_endpoint = f"ws://127.0.0.1:{_http_port}{_browser_path}"
                    logger.info(
                        "CB1: DevToolsActivePort resolved — port=%r ws=%r",
                        _http_port, _ws_endpoint,
                    )
                else:
                    logger.warning(
                        "CB1: DevToolsActivePort not readable within 2s — endpoint file "
                        "will be written without ws_endpoint (reattach will fail)."
                    )

                # (b) Atomically write endpoint JSON.
                _pid = self._launched_browser_pid
                _pgid = None
                if _pid is not None:
                    try:
                        _pgid = os.getpgid(_pid)
                    except (ProcessLookupError, PermissionError, AttributeError):
                        _pgid = None
                _endpoint_payload = json.dumps({
                    "ws_endpoint": _ws_endpoint,
                    "http_port": _http_port,
                    "pid": _pid,
                    "profile_dir": profile_dir,
                    "pgid": _pgid,
                })
                _ep_dir = os.path.dirname(_cdp_endpoint_file)
                if _ep_dir:
                    os.makedirs(_ep_dir, exist_ok=True)
                _ep_tmp = _cdp_endpoint_file + ".tmp"
                with open(_ep_tmp, "w", encoding="utf-8") as _f:
                    _f.write(_endpoint_payload)
                os.replace(_ep_tmp, _cdp_endpoint_file)
                logger.info(
                    "CB1: CDP endpoint file written atomically — %s", _cdp_endpoint_file
                )

                # (c) Detach Chrome from round's process group so stdio-MCP death
                #     does NOT cascade-kill Chrome.  os.setpgid(pid, 0) moves the
                #     process into its own new process group (pgid == pid).
                #     Falls back gracefully on Windows (AttributeError) and on
                #     permission errors (Chrome already in its own group or gone).
                if _pid is not None:
                    try:
                        os.setpgid(_pid, 0)
                        logger.info(
                            "CB1: Chrome pid=%d detached from round process group "
                            "(new pgid=%d)", _pid, _pid,
                        )
                    except (ProcessLookupError, PermissionError, AttributeError, OSError) as _detach_err:
                        logger.debug(
                            "CB1: setpgid detach skipped (%s: %s) — Chrome may still "
                            "be in the round's process group",
                            type(_detach_err).__name__, _detach_err,
                        )
            except Exception as _cb1_err:
                # CB1 failures are non-fatal — the browser launched fine; the reattach
                # endpoint is just unavailable for this round.
                logger.warning(
                    "CB1: survivable-Chrome post-launch failed (%s: %s) — "
                    "reattach endpoint not published; normal apply proceeds.",
                    type(_cb1_err).__name__, _cb1_err,
                )

        return context

    async def connect_persistent_over_cdp(self, ws_endpoint: str):
        """CB2 — Reconnect-over-CDP rung: reattach to a surviving Chrome instance
        instead of launching a new one.

        Called by the round's init path when ENTERJOBS_CDP_SURVIVE=1 and a valid
        ws_endpoint is available from the previous round's endpoint file (written
        by CB1 in _launch_persistent_chrome).  Falls back to a normal
        _ensure_persistent_chrome_context launch if this method raises.

        Design constraints (bugs 2/3/11, B-cdp):
        - Uses the CDP engine's connect_over_cdp (Patchright: confirmed at
          its _impl/_browser_type.py:177).
        - Takes context[0] of the reattached browser — the same persistent
          profile context that was alive across the round boundary.
        - Re-applies STEALTH_INIT_SCRIPT so any new pages opened inside the
          reattached context still get the stealth overrides (mirrors the launch
          path at browser_pool.py:2332).
        - Wires _on_persistent_close to null out the cached context ref on
          close/crash (mirrors browser_pool.py:2337-2342).
        - Does NOT set _launched_browser_pid.  The surviving Chrome is owned by
          the chat scope / CB5 reaper, NOT this round.  Leaving
          _launched_browser_pid as-is (None or a stale value from a prior launch)
          ensures close_browser's BS-4 kill_launched_browser_pid is a no-op for
          a reconnected browser and cannot kill the chat's shared Chrome.

        Args:
            ws_endpoint: DevTools WebSocket URL of the surviving Chrome, e.g.
                         "ws://127.0.0.1:<port>/devtools/browser/<id>".

        Returns:
            The reattached BrowserContext (context[0] of the CDP browser).

        Raises:
            Exception: if connect_over_cdp or context extraction fails — caller
                       should fall through to a fresh _ensure_persistent_chrome_context
                       launch.
        """
        logger.info(
            "CB2: connect_persistent_over_cdp — reattaching to surviving Chrome "
            "via ws_endpoint=%r", ws_endpoint,
        )

        # connect_over_cdp reattaches to the already-running Chrome process.
        # This does NOT launch a new process; the returned Browser object wraps
        # the existing one.  Patchright API confirmed at:
        # _internal/patchright/_impl/_browser_type.py:177
        # need="cdp": Chromium engines only (the Firefox engine exposes no CDP endpoint).
        _cdp_resolution = _engines.resolve(need="cdp", host=_host)
        _engines.log_resolution(_cdp_resolution, logger)
        browser = await _cdp_resolution.engine.connect_over_cdp(self._playwright, ws_endpoint)

        # The surviving Chrome has exactly one persistent context — the profile
        # context that was open when the previous round's stdio-MCP died.
        # contexts() returns all open BrowserContext objects for this browser.
        contexts = browser.contexts
        if not contexts:
            raise RuntimeError(
                "CB2: reattached browser has no contexts — "
                "the persistent profile context was closed before reattach"
            )
        context = contexts[0]
        logger.info(
            "CB2: reattached — browser has %d context(s); using context[0]",
            len(contexts),
        )

        # Re-apply stealth overrides so any NEW pages opened in this context
        # (e.g. a fresh about:blank tab) still receive the init script.
        # Mirrors the launch path (browser_pool.py:2332).
        await context.add_init_script(STEALTH_INIT_SCRIPT)

        # Null our cached ref when the context closes (crash, direct close via
        # MCP _cleanup, or pool.stop) so the next call relaunches cleanly.
        # Mirrors the launch path (browser_pool.py:2337-2342).
        def _on_persistent_close(*_a):
            self._persistent_chrome_context = None
        try:
            context.on("close", _on_persistent_close)
        except Exception:
            pass

        # P1a — re-attach the same standing driver-side tab/dialog/download
        # listeners on the reattached context.  Mirrors the launch path so that
        # a CDP-reconnected session (Wave-2b) receives identical side-effect
        # observability without re-registering duplicates on existing pages
        # (Playwright dedups by listener identity; fresh lambdas are new objects,
        # so each attach is safe).
        self._attach_side_effect_listeners(context)

        # Wire pool state so the rest of the MCP surface (get_persistent_context,
        # reconnect_browser, etc.) sees a live pool without a fresh launch.
        self._persistent_chrome_context = context
        self._started = True
        # NOTE: _launched_browser_pid is intentionally NOT set here.
        # The surviving Chrome is owned by the chat scope (CB5 reaper), not this
        # round.  Leaving _launched_browser_pid untouched means
        # kill_launched_browser_pid() is a no-op for reconnected browsers,
        # which is correct — we must NOT kill the chat's shared Chrome when this
        # round ends.

        logger.info(
            "CB2: persistent context reattached successfully via CDP "
            "(stealth re-applied, close-hook wired, side-effect listeners wired, "
            "pid ownership NOT claimed)"
        )
        return context

    async def attach_over_cdp(self, port: int, profile_dir: Optional[str] = None,
                              name: Optional[str] = None):
        """Adopt an already-running Chrome via its loopback DevTools port (the one we launched it
        with, see record_launch). Returns its default context, now stored as the persistent
        context so the normal MCP init path wires listeners onto it. We only ever DISCONNECT from
        a browser we attached to — never close it."""
        # need="cdp" filters the matrix to engines whose
        # capabilities()['supports_cdp_attach'] is True — Chromium only, which is
        # what this path has always required (Camoufox exposes no CDP endpoint).
        resolution = _engines.resolve(need="cdp", host=_host)
        _engines.log_resolution(resolution, logger)
        _engine = resolution.engine
        if self._playwright is None:
            self._playwright = await _engine.start()
        self._engine = _engine
        browser = await _engine.connect_over_cdp(self._playwright, f"http://127.0.0.1:{int(port)}")
        if not browser.contexts:
            try:
                await browser.close()
            except Exception:
                pass
            raise RuntimeError("attached browser exposes no contexts")
        context = max(browser.contexts, key=lambda c: len(c.pages))   # the one with live pages
        try:
            await context.add_init_script(STEALTH_INIT_SCRIPT)
        except Exception as e:
            logger.warning("BrowserPool: stealth init script not re-injected on attach (%s)", e)

        def _on_attached_close(*_a):
            self._persistent_chrome_context = None
        try:
            context.on("close", _on_attached_close)
        except Exception:
            pass
        self._attached_browser = browser
        self._persistent_chrome_context = context
        self._persistent_profile_dir = os.path.realpath(profile_dir) if profile_dir else None
        self._profile_name = name
        self._debug_port = int(port)
        self._started = True
        logger.info("BrowserPool: attached over CDP port %s (profile=%s)", port, profile_dir)
        return context

    async def _create_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: Optional[str] = None,
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
    ):
        """Create a new browser context with fingerprint + stealth + geo.

        Shared implementation for acquire_context() and
        create_persistent_context(). Caller must have already called
        _ensure_browser().

        Returns:
            Playwright BrowserContext with stealth init script injected.
        """
        context_kwargs = self._build_context_kwargs(
            user_agent=user_agent, locale=locale, timezone_id=timezone_id,
            viewport=viewport, geolocation=geolocation,
            device_scale_factor=device_scale_factor,
        )
        context = await self._browser.new_context(**context_kwargs)
        await context.add_init_script(STEALTH_INIT_SCRIPT)
        return context

    def _build_context_kwargs(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: Optional[str] = None,
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
    ) -> dict:
        """Build context kwargs (fingerprint + locale/tz + viewport + perms +
        geo). Shared by _create_context (new_context) and the persistent-profile
        launch — launch_persistent_context() accepts the same context options."""
        fingerprint = self.get_fingerprint_kwargs()
        if user_agent is not None:
            fingerprint["user_agent"] = user_agent
        if viewport is not None:
            fingerprint["viewport"] = viewport
        if device_scale_factor is not None:
            fingerprint["device_scale_factor"] = device_scale_factor
        fingerprint.setdefault("locale", locale)

        # NOTE: deliberately NOT passing Playwright's `locale` context option — it forces
        # navigator.languages to a single-element [locale] on the MAIN thread, which mismatches
        # the Web Worker's real two-element array (worker_consistency hard-fail). Languages +
        # Accept-Language now come from the native `--accept-lang=en-US,en` launch arg instead,
        # so main + worker stay identical. (fingerprint["locale"] still feeds UA generation.)
        # Only include timezone_id when explicitly provided; omitting it lets
        # Chromium inherit the native OS timezone (no silent Chicago injection).
        context_kwargs = {}
        if timezone_id is not None:
            context_kwargs["timezone_id"] = timezone_id
        # Accept downloads so the `download` event fires and files can be saved
        # to STEALTH_DOWNLOAD_DIR (explicit; this is also Playwright's default).
        context_kwargs["accept_downloads"] = True
        # Only set user_agent / viewport / DPR when we actually have spoof
        # values. In the local real-Chrome path these are None: omit them and
        # pass no_viewport=True so the browser uses its native UA and the real
        # OS window size + Retina DPR — a fully self-consistent fingerprint.
        if fingerprint.get("user_agent") is not None:
            context_kwargs["user_agent"] = fingerprint["user_agent"]
        if fingerprint.get("viewport") is not None:
            context_kwargs["viewport"] = fingerprint["viewport"]
            # DPR can only be threaded alongside an explicit viewport.
            if fingerprint.get("device_scale_factor") is not None:
                context_kwargs["device_scale_factor"] = fingerprint["device_scale_factor"]
        else:
            context_kwargs["no_viewport"] = True
        if geolocation:
            context_kwargs.update(geolocation)
        elif self._geo_context:
            context_kwargs.update(self._geo_context)

        # Auto-grant camera + microphone so navigator.mediaDevices.getUserMedia()
        # resolves without an in-page prompt. Merge (don't overwrite) so any
        # geolocation permission added above survives. Real hardware access still
        # requires the OS-level grant to Google Chrome (macOS TCC); this only
        # handles the page-level permission gate.
        perms = list(context_kwargs.get("permissions", []))
        for p in ("camera", "microphone"):
            if p not in perms:
                perms.append(p)
        context_kwargs["permissions"] = perms
        return context_kwargs

    async def create_persistent_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: Optional[str] = None,
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
        accept_detection_risk: bool = False,
    ):
        """Create a browser context for long-lived interactive flows.

        Unlike acquire_context(), the returned context is NOT auto-closed
        and does NOT hold a semaphore slot. The caller MUST close the
        context manually when done, then call release_persistent_context()
        to unblock proxy rotation.

        Use this for flows where the context must survive across multiple
        user interaction steps (e.g., auto-apply: fill → review → submit).

        Includes all safety checks: lazy start, disconnect recovery,
        proxy rotation detection, fingerprint randomization, stealth
        script injection, and geo context merging.

        Args:
            Same as acquire_context(), plus:
            accept_detection_risk: RC-6 override.  False (default) = ABORT via
                BundledChromiumRiskError if only bundled Chromium resolves —
                the agent sees the full structured warning and must opt in.
                True = proceed in flagged-degraded mode (ack recorded).

        Returns:
            Playwright BrowserContext — caller owns the lifecycle.

        Example:
            pool = await BrowserPool.get()
            context = await pool.create_persistent_context()
            page = await context.new_page()
            # ... fill form, screenshot, wait for user ...
            await context.close()
            pool.release_persistent_context()  # unblock proxy rotation
        """
        if STEALTH_PERSISTENT:
            # Default path: a STABLE on-disk Chrome profile (cookies + storage +
            # tabs survive crashes/restarts natively). See _ensure_persistent_chrome_context.
            context = await self._ensure_persistent_chrome_context(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                geolocation=geolocation,
                device_scale_factor=device_scale_factor,
                accept_detection_risk=accept_detection_risk,
            )
        else:
            # Rollback path (STEALTH_PERSISTENT=0 / container): ephemeral profile.
            await self._ensure_browser(accept_detection_risk=accept_detection_risk)
            context = await self._create_context(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                geolocation=geolocation,
                device_scale_factor=device_scale_factor,
            )
        self._persistent_context_count += 1
        return context

    def release_persistent_context(self) -> None:
        """Signal that a persistent context has been closed.

        Must be called after closing a context obtained from
        create_persistent_context(). Allows proxy rotation to proceed
        when all contexts are released.
        """
        self._persistent_context_count = max(0, self._persistent_context_count - 1)

    def kill_launched_browser_pid(self) -> None:
        """BS-4: Tree-kill the browser process recorded at launch time.

        Called from close_browser() (stealth_browser.py) AFTER _cleanup() has
        closed the Playwright context — at that point Playwright has sent the
        CDP 'close' command but chrome.exe may linger on Windows.

        Safety:
          - Only kills the PID recorded for THIS pool instance at launch time.
          - Never scans-and-kills all chrome processes.
          - Clears _launched_browser_pid after the kill so a subsequent launch
            starts clean (idempotent — safe to call multiple times).
          - Best-effort (never raises).
        """
        pid = self._launched_browser_pid
        if pid is None:
            return
        self._launched_browser_pid = None  # clear FIRST so a concurrent close can't double-kill
        _tree_kill_browser_pid(pid)

    # ── U3a: PID-death-confirm teardown ──────────────────────────────────────────
    # First half of the handoff sequence: tear down the Patchright persistent
    # context so the profile's SingletonLock releases, then CONFIRM the old
    # Chrome PID is provably dead BEFORE returning success.
    #
    # FAIL-CLOSED CONTRACT: returns {'released': True, ...} ONLY when death is
    # confirmed.  Callers MUST NOT spawn plain Chrome (U3b) if released is False.
    # This guarantee prevents two Chrome processes from racing the same profile dir.
    #
    # Augment-only: pure orchestration over existing teardown + PID/lock primitives.
    # No new flag, no daemon, no new file.

    async def release_profile_for_handoff(self) -> dict:
        """Tear down the persistent Patchright context and confirm Chrome is dead.

        Steps:
          1. Capture profile_dir + pid from instance state.
          2. await _persistent_chrome_context.close() (graceful).
          3. Poll up to _HANDOFF_CONFIRM_TIMEOUT_S seconds:
               • _pid_alive(pid) must be False
               • _profile_lock_state(profile_dir) must be 'free' or 'dead'
               • DevToolsActivePort + SingletonLock gone from profile dir
          4. If PID is still alive at timeout, call _tree_kill_browser_pid(pid)
             as last resort, then confirm death once more.
          5. Return {'released': True, 'profile_dir': ..., 'pid': ...} ONLY when
             all death signals agree.  Else return {'released': False, 'reason': ...}.

        FAIL-CLOSED: the caller must NOT invoke spawn_plain_chrome_for_login if
        released is False.
        """
        import asyncio as _asyncio
        import time as _time

        _HANDOFF_CONFIRM_TIMEOUT_S = 10   # seconds for graceful death
        _HANDOFF_POLL_INTERVAL_S = 0.25   # polling cadence

        profile_dir = self._persistent_profile_dir
        pid = self._launched_browser_pid

        # ── Step 1: Sanity guard — nothing to tear down ──────────────────────
        if self._persistent_chrome_context is None:
            return {
                "released": False,
                "reason": "no_persistent_context",
                "profile_dir": profile_dir,
                "pid": pid,
            }

        # ── Step 2: Graceful close ────────────────────────────────────────────
        try:
            await self._persistent_chrome_context.close()
        except Exception as _e:
            logger.warning(
                "U3a release_profile_for_handoff: context.close() raised %s — continuing to poll",
                _e,
            )
        # _on_persistent_close nulls _persistent_chrome_context via the 'close'
        # event; force-null here as belt-and-suspenders if the event didn't fire.
        self._persistent_chrome_context = None

        # ── Step 3: Poll for confirmed death ──────────────────────────────────
        def _chrome_lock_gone(p_dir: str) -> bool:
            """True when DevToolsActivePort AND SingletonLock are both gone."""
            for fname in ("DevToolsActivePort", "SingletonLock"):
                path = os.path.join(p_dir, fname)
                if os.path.islink(path) or os.path.exists(path):
                    return False
            return True

        def _death_confirmed(p_dir: str, p_pid) -> bool:
            """All three signals agree: PID dead + lock free/dead + files gone."""
            if p_pid is not None and _pid_alive(p_pid):
                return False
            lock_state = _profile_lock_state(p_dir) if p_dir else "free"
            if lock_state not in ("free", "dead"):
                return False
            if p_dir and not _chrome_lock_gone(p_dir):
                return False
            return True

        deadline = _time.monotonic() + _HANDOFF_CONFIRM_TIMEOUT_S
        while _time.monotonic() < deadline:
            if _death_confirmed(profile_dir, pid):
                logger.info(
                    "U3a: Chrome confirmed dead (pid=%r, profile=%s)",
                    pid, profile_dir,
                )
                # L1-carry: release the cross-process .ej_lease on the authed
                # profile dir so the U3c relaunch can re-claim it via
                # _try_claim_lease().  Without this release the lease marker
                # is still written with this MCP-server PID (alive) → the
                # pool cascade sees it as occupied and falls back to a fresh
                # temp dir (which has no auth cookies → user is logged out).
                _lpd = getattr(self, "_leased_profile_dir", None)
                if _lpd and profile_dir:
                    if os.path.normcase(os.path.abspath(_lpd)) == \
                            os.path.normcase(os.path.abspath(profile_dir)):
                        _release_pool_slot(_lpd)
                        self._leased_profile_dir = None
                        logger.info(
                            "U3a: L1-carry: released pool lease on authed profile_dir=%s "
                            "so relaunch can re-claim it", profile_dir,
                        )
                return {"released": True, "profile_dir": profile_dir, "pid": pid}
            await _asyncio.sleep(_HANDOFF_POLL_INTERVAL_S)

        # ── Step 4: Last-resort tree-kill, then confirm once more ─────────────
        if pid is not None and _pid_alive(pid):
            logger.warning(
                "U3a: PID %d still alive after %.1fs — invoking tree-kill",
                pid, _HANDOFF_CONFIRM_TIMEOUT_S,
            )
            _tree_kill_browser_pid(pid)

        # Final confirmation window after force-kill (give OS time to reap)
        _kill_deadline = _time.monotonic() + 5.0
        while _time.monotonic() < _kill_deadline:
            if _death_confirmed(profile_dir, pid):
                logger.info(
                    "U3a: Chrome confirmed dead after tree-kill (pid=%r, profile=%s)",
                    pid, profile_dir,
                )
                # L1-carry: same lease release as the graceful path above —
                # the authed profile must be re-claimable for the relaunch
                # even when the tree-kill path was needed.
                _lpd = getattr(self, "_leased_profile_dir", None)
                if _lpd and profile_dir:
                    if os.path.normcase(os.path.abspath(_lpd)) == \
                            os.path.normcase(os.path.abspath(profile_dir)):
                        _release_pool_slot(_lpd)
                        self._leased_profile_dir = None
                        logger.info(
                            "U3a: L1-carry: released pool lease (post-tree-kill) on "
                            "authed profile_dir=%s", profile_dir,
                        )
                return {"released": True, "profile_dir": profile_dir, "pid": pid}
            try:
                await _asyncio.sleep(0.2)
            except Exception:
                import time as _t2
                _t2.sleep(0.2)

        logger.error(
            "U3a: Chrome PID %d NOT confirmed dead after tree-kill — fail-closed "
            "(profile=%s). Caller must NOT spawn plain Chrome on this dir.",
            pid, profile_dir,
        )
        return {
            "released": False,
            "reason": "pid_not_confirmed_dead",
            "profile_dir": profile_dir,
            "pid": pid,
        }

    # ── U3b: spawn-transport-free-chrome ─────────────────────────────────────────
    # Second half of the U3 handoff sequence: launch a SEPARATE real-Chrome process
    # via subprocess.Popen with NO debugging transport, pointed at the SAME
    # user-data-dir, so the human logs in natively (writes device-bound Local
    # State / Login Data to the warm profile dir).
    #
    # HARD REQUIREMENTS (all enforced in-code before spawn):
    #   (1) Binary resolved via real_chrome_path() from enterjobs-runtime/browser_setup.py.
    #       If None → {'spawned': False, 'reason': 'no_real_chrome'}.
    #   (2) argv must NEVER contain: --remote-debugging-port, --remote-debugging-pipe,
    #       --enable-automation, --headless.  Asserted before Popen.
    #   (3) Caller MUST pass handoff dict from release_profile_for_handoff() with
    #       released is True and matching profile_dir.  Fail-closed: if released is
    #       False or profile_dir mismatches, refuse to spawn (never two Chromes on
    #       one dir).
    #
    # Augment-only: reuses real_chrome_path + subprocess.Popen; strips nothing.
    # NO daemon: one-shot human-login window; wait_plain_chrome_exit polls until
    # the human closes it, then U3c drives the Patchright re-launch.

    def spawn_plain_chrome_for_login(self, profile_dir: str, handoff: dict) -> dict:
        """Launch a plain (transport-free) Chrome window for human Google login.

        The caller MUST pass the ``handoff`` dict returned by
        ``release_profile_for_handoff()`` as a fail-closed token.  This method
        refuses to spawn if ``handoff['released']`` is not True or
        ``handoff['profile_dir']`` does not match ``profile_dir``.

        Args:
            profile_dir: The on-disk Chrome profile dir to pass as --user-data-dir.
            handoff:     The dict returned by release_profile_for_handoff().
                         Must have {'released': True, 'profile_dir': profile_dir}.

        Returns:
            {'spawned': True,  'pid': <int>, 'argv': [str, ...]}  on success.
            {'spawned': False, 'reason': <str>}                   on any refusal.
        """
        import subprocess as _subprocess

        # ── FAIL-CLOSED GUARD: validate the handoff token ────────────────────
        if not (isinstance(handoff, dict) and handoff.get("released") is True):
            logger.warning(
                "U3b spawn_plain_chrome_for_login: handoff token missing or "
                "released is False — refusing to spawn (fail-closed). "
                "handoff=%r", handoff,
            )
            return {"spawned": False, "reason": "handoff_not_released"}

        if handoff.get("profile_dir") != profile_dir:
            logger.warning(
                "U3b spawn_plain_chrome_for_login: handoff.profile_dir=%r does "
                "not match requested profile_dir=%r — refusing (fail-closed).",
                handoff.get("profile_dir"), profile_dir,
            )
            return {"spawned": False, "reason": "handoff_profile_dir_mismatch"}

        # ── STEP 1: Resolve the real Chrome binary ────────────────────────────
        # Use the SAME per-OS resolver already used by the persistent-context
        # launch path (browser_pool.py ~2718-2734) — do NOT re-implement logic.
        _rcp = None
        try:
            from enterjobs_runtime.browser_setup import real_chrome_path as _rcp  # type: ignore[assignment]
        except ImportError:
            try:
                from browser_setup import real_chrome_path as _rcp  # type: ignore[assignment]
            except ImportError:
                try:  # EnterWeb standalone resolver
                    from anti_detection.chrome_locator import real_chrome_path as _rcp  # type: ignore[assignment]
                except ImportError:
                    _rcp = None  # type: ignore[assignment]

        if _rcp is None:
            logger.warning(
                "U3b spawn_plain_chrome_for_login: real_chrome_path resolver "
                "unavailable (browser_setup not importable)."
            )
            return {"spawned": False, "reason": "no_real_chrome"}

        chrome_bin = _rcp()
        if not chrome_bin:
            logger.warning(
                "U3b spawn_plain_chrome_for_login: real_chrome_path() returned "
                "None/empty — Chrome binary not found on this system."
            )
            return {"spawned": False, "reason": "no_real_chrome"}

        # ── STEP 2: Build argv — NO debugging transport, NO headless ─────────
        # C1: include _PATCHRIGHT_COOKIE_STORE_FLAGS so the login writes cookies
        # with the SAME key Patchright uses when it reopens this profile dir.
        # These are COOKIE-STORE flags only — NOT transport/automation/headless.
        # The u3b forbidden-flag assertion (_FORBIDDEN_FLAGS below) does NOT
        # include them.  Actual cross-process decryption = GATE-FIELD (Run 4).
        argv = [
            chrome_bin,
            f"--user-data-dir={profile_dir}",
            "--profile-directory=Default",
            "--no-first-run",
            "--no-default-browser-check",
            *_PATCHRIGHT_COOKIE_STORE_FLAGS,
        ]

        # Hard assertion: refuse to spawn if any forbidden flag crept in.
        # (This guard also catches programming errors in future callers who
        # might accidentally append transport/automation flags.)
        _FORBIDDEN_FLAGS = (
            "--remote-debugging-port",
            "--remote-debugging-pipe",
            "--enable-automation",
            "--headless",
        )
        for _arg in argv:
            for _bad in _FORBIDDEN_FLAGS:
                if _arg.startswith(_bad):
                    logger.error(
                        "U3b spawn_plain_chrome_for_login: FORBIDDEN flag %r "
                        "found in argv — refusing to spawn.  argv=%r", _bad, argv,
                    )
                    return {
                        "spawned": False,
                        "reason": f"forbidden_flag_in_argv:{_bad}",
                        "argv": argv,
                    }

        # ── STEP 3: Spawn (one-shot, no daemon) ──────────────────────────────
        try:
            proc = _subprocess.Popen(
                argv,
                stdin=_subprocess.DEVNULL,
                stdout=_subprocess.DEVNULL,
                stderr=_subprocess.DEVNULL,
            )
        except Exception as _e:
            logger.error(
                "U3b spawn_plain_chrome_for_login: Popen failed — %s", _e,
            )
            return {"spawned": False, "reason": f"popen_error:{_e}"}

        # Z1-reap: retain the Popen so wait_plain_chrome_exit can reap via poll()
        _LOGIN_CHROME_PROCS[proc.pid] = proc

        logger.info(
            "U3b spawn_plain_chrome_for_login: plain Chrome spawned "
            "(pid=%d, profile=%s) — awaiting human login",
            proc.pid, profile_dir,
        )
        return {"spawned": True, "pid": proc.pid, "argv": argv}

    def wait_plain_chrome_exit(self, pid: int, poll_interval: float = 1.0) -> None:
        """Poll until the plain-Chrome process (spawned for human login) exits.

        Blocks the calling thread.  After this returns the human has closed the
        Chrome window, so the profile dir is free for Patchright to re-launch
        (U3c step 5).

        Z1-reap fix: when a retained Popen is available (keyed by pid in
        _LOGIN_CHROME_PROCS), waits via ``proc.poll()`` which reaps the child
        on exit — a zombie/defunct child returns a non-None exit code immediately,
        so the loop ends instead of spinning forever on os.kill(pid,0).

        FALLBACK (no retained Popen, pid-only path): on POSIX uses
        ``os.waitpid(pid, os.WNOHANG)`` in the loop so a zombie is reaped and
        detected as exited; guarded ``if os.name != 'nt'`` (Windows has no
        zombie semantics and the Popen/poll path covers it already).

        Args:
            pid:           The PID returned by spawn_plain_chrome_for_login().
            poll_interval: Seconds between liveness checks (default 1.0s).
        """
        import time as _time

        # ── Z1-reap: prefer the retained Popen if available ──────────────────
        _proc = _LOGIN_CHROME_PROCS.get(pid)

        if _proc is not None:
            # Fast-exit: proc already done (covers the case the OS already reaped
            # it between spawn and this call)
            if _proc.poll() is not None:
                logger.info(
                    "U3b wait_plain_chrome_exit: pid=%r already exited "
                    "(proc.poll()=%r) — returning immediately.", pid, _proc.poll(),
                )
                _LOGIN_CHROME_PROCS.pop(pid, None)
                return

            logger.info(
                "U3b wait_plain_chrome_exit: waiting for human to close plain "
                "Chrome (pid=%d, using proc.poll()) …", pid,
            )
            while _proc.poll() is None:
                _time.sleep(poll_interval)

            logger.info(
                "U3b wait_plain_chrome_exit: pid=%d has exited (exit_code=%r) — "
                "profile dir is free for Patchright re-launch.",
                pid, _proc.poll(),
            )
            _LOGIN_CHROME_PROCS.pop(pid, None)
            return

        # ── Fallback: pid-only path (no retained Popen) ───────────────────────
        if pid is None or not _pid_alive(pid):
            logger.info(
                "U3b wait_plain_chrome_exit: pid=%r already gone (or None) — "
                "returning immediately.", pid,
            )
            return

        logger.info(
            "U3b wait_plain_chrome_exit: waiting for human to close plain "
            "Chrome (pid=%d, pid-only fallback path) …", pid,
        )
        while _pid_alive(pid):
            # Z1-reap POSIX safety net: os.waitpid(WNOHANG) reaps a zombie so
            # _pid_alive's os.kill(pid,0) stops succeeding after the child exits.
            # Windows has no zombie semantics — guard this branch.
            if os.name != "nt":
                try:
                    _reaped_pid, _ = os.waitpid(pid, os.WNOHANG)
                    if _reaped_pid == pid:
                        # Successfully reaped — child is gone
                        break
                except ChildProcessError:
                    # Not our child (already reparented or adopted) — stop polling
                    break
                except OSError:
                    pass  # pid gone via another path; _pid_alive will catch it

            _time.sleep(poll_interval)

        logger.info(
            "U3b wait_plain_chrome_exit: pid=%d has exited — profile dir is "
            "free for Patchright re-launch.", pid,
        )

    @property
    def origin_profile_dir(self) -> Optional[str]:
        """Return the env-designated profile dir when the last persistent launch
        fell back to a throwaway temp profile; else None (no fallback occurred).

        Populated by _ensure_persistent_chrome_context whenever the requested
        dir was live-locked (another browser holds it) or the pool was exhausted.
        Reset to None at the start of each fresh persistent launch so it only
        reflects the CURRENT launch's state.

        Exposed so stealth_browser (_do_init_session + restart_browser) can seed
        the fresh temp context with cookies from the origin's rich snapshot (BS-3).
        """
        return self._fallback_origin_profile_dir

    @asynccontextmanager
    async def acquire_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: Optional[str] = None,
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        accept_detection_risk: bool = False,
    ):
        """
        Acquire a browser context from the pool.

        Enforces MAX_CONCURRENT cap via asyncio.Semaphore. Each context is
        created fresh (isolated cookies, storage, etc.) and closed when the
        async-with block exits.

        When ``user_agent`` is None (the default), a statistically realistic
        fingerprint is generated via BrowserForge (if installed). Callers that
        need a specific UA can still pass one explicitly.

        Args:
            user_agent:   Browser UA string.  None = auto-generate via BrowserForge
                          (falls back to a static Chrome UA if BrowserForge is absent).
            locale:       Browser locale for Accept-Language headers
            timezone_id:  IANA timezone for Date/Time APIs
            viewport:     Browser window size (default: 1920x1080)
            geolocation:  Per-context geo override dict with keys:
                          ``geolocation`` (lat/lon), ``timezone_id``, ``permissions``.
                          When provided, takes priority over pool-level
                          ``set_city_context()``.  This avoids race conditions
                          when concurrent scrapers target different cities.
            accept_detection_risk: RC-6 override.  False (default) = ABORT via
                          BundledChromiumRiskError if only bundled Chromium resolves.
                          True = proceed in flagged-degraded mode (ack recorded).

        Yields:
            Playwright BrowserContext — a fresh isolated browser session

        Example:
            pool = await BrowserPool.get()
            async with pool.acquire_context() as ctx:
                page = await ctx.new_page()
                page.set_default_timeout(60_000)
                await page.goto("https://example.com/directory")
                listings = await page.query_selector_all(".listing")
        """
        async with self._semaphore:
            await self._ensure_browser(
                _caller_holds_semaphore=True,
                accept_detection_risk=accept_detection_risk,
            )
            context = await self._create_context(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                geolocation=geolocation,
            )
            try:
                yield context
            finally:
                try:
                    await context.close()
                except Exception as e:
                    logger.warning(f"BrowserPool: Error closing context: {e}")
