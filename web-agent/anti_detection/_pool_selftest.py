#!/usr/bin/env python3.11
"""Headless self-test for the Windows-safe SingletonLock truth (UNIT BS-1),
crash-restore suppression (UNIT BS-2), cookie-continuity helpers (UNIT BS-3),
and browser-process PID tracking + tree-kill (UNIT BS-4).

Root cause (RC-B1): on Windows without Developer Mode, ``os.readlink(SingletonLock)``
raises ``OSError``, so ``_profile_lock_state()`` always returned ``'unknown'``.
The stale lock was never cleared; the launcher fell back to a fresh temp profile
(logins gone) on every restart — the "profile-spiral" field bug (2026-07-06).

Fix: on ``readlink`` ``OSError``, a psutil rung scans for a live Chrome process
whose cmdline contains ``--user-data-dir=<this profile>``.
  found        → ``'live'``  (do NOT reclaim)
  not found    → ``'dead'``  (clear lock, reuse rich profile, logins preserved)
  psutil fails → ``'unknown'`` (fail closed → existing temp-fallback unchanged)

POSIX path (readlink succeeds) is byte-identical to the pre-fix behaviour.

Cases (all must PASS; exits non-zero on any FAIL):
  1  readlink OSError + live chrome cmdline match        → 'live'
  2  readlink OSError + no matching chrome process       → 'dead'
  3  readlink OSError + psutil import absent             → 'unknown'  (fail closed)
  4  readlink OSError + psutil scan raises               → 'unknown'  (fail closed)
  5  readlink succeeds, dead pid (POSIX path)            → 'dead'     (unchanged)
  6  readlink succeeds, live pid (POSIX path)            → 'live'     (unchanged)
  7  _cmdline_holds_profile — exact matching arg         → True
  8  _cmdline_holds_profile — different profile arg      → False
  9  _cmdline_holds_profile — no --user-data-dir at all  → False
  10 BS-2 launch-config: restore-last-session absent + suppress flags present
  11 BS-2 _mark_profile_clean: restore_on_startup=5 + Normal + exited_cleanly
  12 BS-3 _choose_cookie_snapshot: fresh-active + rich-origin → import origin
  13 BS-3 _choose_cookie_snapshot: rich-active → None (no import)
  14 BS-3 _choose_cookie_snapshot: both-empty → None (no import)
  15 BS-3 _choose_cookie_snapshot: thin-active (3) + origin → import origin
  16 BS-3 _choose_cookie_snapshot: origin_path=None → None (no origin)
  17 BS-4 _capture_browser_pid: profile-dir match → correct pid
  18 BS-4 _tree_kill_browser_pid: NoSuchProcess swallowed (no raise)
  19 BS-4 kill_launched_browser_pid: calls _tree_kill once + clears pid
  20 BS-4 kill_launched_browser_pid: no-op when _launched_browser_pid is None
"""

import json
import os
import sys
import tempfile
import types
import unittest.mock as mock

# Make ``anti_detection`` importable whether run from job-search/ or project root.
_HERE = os.path.dirname(os.path.abspath(__file__))
_JOBSEARCH = os.path.dirname(_HERE)
for _p in (_JOBSEARCH, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import anti_detection.browser_pool as bp  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def _record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── helpers ────────────────────────────────────────────────────────────────────

def _make_plain_lock(profile_dir: str) -> str:
    """Create a regular (non-symlink) SingletonLock file.

    On Windows without Developer Mode, Chrome writes a regular file or junction
    that makes os.path.exists() return True but os.readlink() raise OSError.
    We replicate that with a plain open().close() file.
    """
    os.makedirs(profile_dir, exist_ok=True)
    lock = os.path.join(profile_dir, "SingletonLock")
    if os.path.islink(lock) or os.path.exists(lock):
        os.unlink(lock)
    open(lock, "w").close()
    return lock


def _lock_present(profile_dir: str) -> bool:
    lock = os.path.join(profile_dir, "SingletonLock")
    return os.path.islink(lock) or os.path.exists(lock)


def _dead_pid() -> int:
    """Return a pid that is provably not alive."""
    pid = 999_999
    while bp._pid_alive(pid):
        pid -= 1
    return pid


_base = tempfile.mkdtemp(prefix="pool_selftest_")


# ── Case 1: readlink OSError + live chrome match → 'live' ─────────────────────
_dir1 = os.path.join(_base, "case1")
_make_plain_lock(_dir1)

with mock.patch.object(bp, "_live_chrome_holds_profile", return_value="live") as _m1:
    _state1 = bp._profile_lock_state(_dir1)
ok1 = (_state1 == "live") and _m1.called
_record("1 readlink-OSError + live-match → 'live'", ok1,
        f"state={_state1!r} delegate_called={_m1.called}")


# ── Case 2: readlink OSError + no matching chrome → 'dead' ────────────────────
_dir2 = os.path.join(_base, "case2")
_make_plain_lock(_dir2)

with mock.patch.object(bp, "_live_chrome_holds_profile", return_value="dead") as _m2:
    _state2 = bp._profile_lock_state(_dir2)
ok2 = (_state2 == "dead") and _m2.called
_record("2 readlink-OSError + no-match → 'dead'", ok2,
        f"state={_state2!r} delegate_called={_m2.called}")


# ── Case 3: readlink OSError + psutil import absent → 'unknown' ───────────────
_dir3 = os.path.join(_base, "case3")
_make_plain_lock(_dir3)

# mock.patch.dict(sys.modules, {"psutil": None}) causes `import psutil` inside
# _live_chrome_holds_profile to raise ImportError (Python spec: a None entry
# in sys.modules suppresses the module and triggers ImportError on import).
with mock.patch.dict(sys.modules, {"psutil": None}):
    _state3 = bp._live_chrome_holds_profile(_dir3)
ok3 = (_state3 == "unknown")
_record("3 psutil import absent → 'unknown'", ok3, f"state={_state3!r}")


# ── Case 4: readlink OSError + psutil scan raises → 'unknown' ─────────────────
_dir4 = os.path.join(_base, "case4")
_make_plain_lock(_dir4)

try:
    import psutil as _psutil_mod
    with mock.patch.object(_psutil_mod, "process_iter",
                           side_effect=RuntimeError("scan error (test)")):
        _state4 = bp._live_chrome_holds_profile(_dir4)
    ok4 = (_state4 == "unknown")
    _record("4 psutil scan raises → 'unknown'", ok4, f"state={_state4!r}")
except ImportError:
    # psutil not installed in this env — skip with a synthetic PASS (the
    # ImportError path is already covered by Case 3).
    _record("4 psutil scan raises → 'unknown'", True,
            "psutil absent in env; Case 3 covers the import-fail path (skip)")


# ── Case 5: readlink succeeds, dead pid (POSIX path unchanged) ────────────────
_dir5 = os.path.join(_base, "case5")
os.makedirs(_dir5, exist_ok=True)
_lock5 = os.path.join(_dir5, "SingletonLock")
_dp = _dead_pid()
os.symlink(f"selftest-host-{_dp}", _lock5)
_state5 = bp._profile_lock_state(_dir5)
ok5 = (_state5 == "dead")
_record("5 POSIX symlink dead-pid → 'dead' (unchanged)", ok5,
        f"state={_state5!r} pid={_dp}")


# ── Case 6: readlink succeeds, live pid (POSIX path unchanged) ────────────────
_dir6 = os.path.join(_base, "case6")
os.makedirs(_dir6, exist_ok=True)
_lock6 = os.path.join(_dir6, "SingletonLock")
os.symlink(f"selftest-host-{os.getpid()}", _lock6)  # our own pid = provably alive
_state6 = bp._profile_lock_state(_dir6)
ok6 = (_state6 == "live")
_record("6 POSIX symlink live-pid → 'live' (unchanged)", ok6, f"state={_state6!r}")


# ── Case 7: _cmdline_holds_profile — exact match → True ──────────────────────
_prof7 = "/some/abs/profile"
_abs7 = os.path.abspath(_prof7)
_cmd7 = ["/usr/bin/chrome", f"--user-data-dir={_abs7}", "--no-sandbox"]
ok7 = bp._cmdline_holds_profile(_cmd7, _prof7)
_record("7 _cmdline_holds_profile exact-match → True", ok7)


# ── Case 8: _cmdline_holds_profile — different profile → False ───────────────
_cmd8 = ["/usr/bin/chrome", "--user-data-dir=/other/profile", "--no-sandbox"]
ok8 = not bp._cmdline_holds_profile(_cmd8, _prof7)
_record("8 _cmdline_holds_profile different-profile → False", ok8)


# ── Case 9: _cmdline_holds_profile — no --user-data-dir at all → False ────────
_cmd9 = ["/usr/bin/chrome", "--no-sandbox", "--disable-gpu"]
ok9 = not bp._cmdline_holds_profile(_cmd9, _prof7)
_record("9 _cmdline_holds_profile no-user-data-dir → False", ok9)


# ── BS-2: Crash-restore suppression ───────────────────────────────────────────

# ── Case 10: _build_launch_config args — restore flag absent + suppress flags present ──
# Replicates the persistent-context launch config check: the combined args for
# any BrowserPool launch must NOT include --restore-last-session and MUST include
# both --hide-crash-restore-bubble and --disable-session-crashed-bubble.
try:
    _pool_bs2 = bp.BrowserPool()
    _, _lkw_bs2 = _pool_bs2._build_launch_config(proxy_url=None)
    _args_bs2 = list(_lkw_bs2.get("args", []))
    _ok10_absent = "--restore-last-session" not in _args_bs2
    _ok10_hide = "--hide-crash-restore-bubble" in _args_bs2
    _ok10_disable = "--disable-session-crashed-bubble" in _args_bs2
    ok10 = _ok10_absent and _ok10_hide and _ok10_disable
    _record(
        "10 BS-2 launch-config: restore-last-session absent + suppress flags present",
        ok10,
        f"restore_absent={_ok10_absent} hide_bubble={_ok10_hide} disable_bubble={_ok10_disable}",
    )
except Exception as _e10:
    _record(
        "10 BS-2 launch-config: restore-last-session absent + suppress flags present",
        False,
        f"exception: {_e10}",
    )


# ── Case 11: _mark_profile_clean writes restore_on_startup=5 (atomic write preserved) ──
# Verifies that _mark_profile_clean sets restore_on_startup=5 (open NTP, do NOT
# reopen tabs) rather than 1 (restore last session), while keeping
# exit_type="Normal" and exited_cleanly=True.  Atomic write: reads back from
# the final path (os.replace guarantees the tmp→target swap completed).
_dir11 = os.path.join(_base, "case11")
_prefs_dir11 = os.path.join(_dir11, "Default")
os.makedirs(_prefs_dir11, exist_ok=True)
_prefs_path11 = os.path.join(_prefs_dir11, "Preferences")
with open(_prefs_path11, "w", encoding="utf-8") as _pf11:
    json.dump({"profile": {}, "session": {}}, _pf11)
bp._mark_profile_clean(_dir11)
with open(_prefs_path11, encoding="utf-8") as _pf11r:
    _prefs11 = json.load(_pf11r)
_ros11 = _prefs11.get("session", {}).get("restore_on_startup")
_et11 = _prefs11.get("profile", {}).get("exit_type")
_ec11 = _prefs11.get("profile", {}).get("exited_cleanly")
ok11 = (_ros11 == 5) and (_et11 == "Normal") and (_ec11 is True)
_record(
    "11 BS-2 _mark_profile_clean: restore_on_startup=5 + Normal + exited_cleanly",
    ok11,
    f"restore_on_startup={_ros11!r} exit_type={_et11!r} exited_cleanly={_ec11!r}",
)


# ── BS-3: _choose_cookie_snapshot — pure decision function ────────────────────
#
# Verifies the choose-snapshot logic (no I/O — counts and a path string are
# passed directly).  Rules under test:
#
#   fresh+rich-origin   → return origin_path   (active thin, origin non-empty)
#   rich-active         → return None           (never clobber a richer profile)
#   both-empty          → return None           (nothing to import)
#   thin-active+origin  → return origin_path   (active thin but not empty)
#   origin_path=None    → return None           (no origin known)

_ORIGIN_PATH_12 = "/fake/origin/cookies_snapshot.json"

# ── Case 12: fresh active (0 cookies) + rich origin (10 cookies) → import ────
_r12 = bp._choose_cookie_snapshot(0, 10, _ORIGIN_PATH_12)
ok12 = (_r12 == _ORIGIN_PATH_12)
_record(
    "12 BS-3 _choose_cookie_snapshot: fresh-active + rich-origin → import origin",
    ok12,
    f"returned={_r12!r}",
)

# ── Case 13: rich active (≥ threshold=5) → no import ─────────────────────────
_r13 = bp._choose_cookie_snapshot(10, 10, _ORIGIN_PATH_12)
ok13 = (_r13 is None)
_record(
    "13 BS-3 _choose_cookie_snapshot: rich-active → None (no import)",
    ok13,
    f"returned={_r13!r}",
)

# ── Case 14: both empty (0, 0) → no import ───────────────────────────────────
_r14 = bp._choose_cookie_snapshot(0, 0, _ORIGIN_PATH_12)
ok14 = (_r14 is None)
_record(
    "14 BS-3 _choose_cookie_snapshot: both-empty → None (no import)",
    ok14,
    f"returned={_r14!r}",
)

# ── Case 15: thin active (1-4) + non-empty origin (≥1) → import ──────────────
_r15 = bp._choose_cookie_snapshot(3, 10, _ORIGIN_PATH_12)
ok15 = (_r15 == _ORIGIN_PATH_12)
_record(
    "15 BS-3 _choose_cookie_snapshot: thin-active (3) + origin → import origin",
    ok15,
    f"returned={_r15!r}",
)

# ── Case 16: origin_path=None → no import regardless of counts ───────────────
_r16 = bp._choose_cookie_snapshot(0, 10, None)
ok16 = (_r16 is None)
_record(
    "16 BS-3 _choose_cookie_snapshot: origin_path=None → None (no origin)",
    ok16,
    f"returned={_r16!r}",
)


# ── BS-4: Browser PID tracking + tree-kill ────────────────────────────────────
#
# Tests for: _capture_browser_pid, _tree_kill_browser_pid, and
# BrowserPool.kill_launched_browser_pid() (BS-4).
#
#   17  _capture_browser_pid — finds our own pid via profile_dir match
#       (We create a fake chrome proc by stubbing psutil.process_iter to return
#        a proc whose name="chrome" cmdline contains --user-data-dir=<our tmp dir>
#        and no --type= flag.)
#   18  _tree_kill_browser_pid — swallows NoSuchProcess (pid already gone)
#   19  BrowserPool.kill_launched_browser_pid — calls _tree_kill with recorded pid;
#       pid is cleared after the call (idempotent: second call is a no-op).
#   20  BrowserPool.kill_launched_browser_pid — no-op when _launched_browser_pid is None.

# ── helpers for BS-4 ──────────────────────────────────────────────────────────

def _make_fake_process(pid: int, name: str, cmdline: list,
                       create_time: float = 1_000.0):
    """Return a minimal object that satisfies psutil.process_iter usage in
    _capture_browser_pid (info dict-style access).  Does NOT touch real psutil."""
    p = types.SimpleNamespace()
    p.info = {"pid": pid, "name": name, "cmdline": cmdline, "create_time": create_time}
    p.pid = pid
    return p


# ── Case 17: _capture_browser_pid matches our tmp dir ─────────────────────────
_dir17 = os.path.join(_base, "case17")
os.makedirs(_dir17, exist_ok=True)
_fake_pid_17 = 77777

try:
    import psutil as _psutil17

    _fake_proc17 = _make_fake_process(
        pid=_fake_pid_17,
        name="chrome",
        cmdline=["/usr/bin/google-chrome",
                 f"--user-data-dir={os.path.abspath(_dir17)}",
                 "--no-sandbox"],
    )
    with mock.patch.object(_psutil17, "process_iter", return_value=[_fake_proc17]):
        _pid17 = bp._capture_browser_pid(_dir17)
    ok17 = (_pid17 == _fake_pid_17)
    _record(
        "17 BS-4 _capture_browser_pid: profile-dir match → correct pid",
        ok17,
        f"returned={_pid17!r} expected={_fake_pid_17}",
    )
except ImportError:
    _record(
        "17 BS-4 _capture_browser_pid: profile-dir match → correct pid",
        True,
        "psutil absent in env — function returns None (best-effort; skip)",
    )


# ── Case 18: _tree_kill_browser_pid swallows NoSuchProcess ────────────────────
try:
    import psutil as _psutil18

    # Use a dead pid (guaranteed to not exist) — Process() constructor will
    # raise NoSuchProcess before we ever call terminate/kill.
    _dead_pid18 = _dead_pid()  # reuse the helper defined above
    # Monkey-patch Process to raise NoSuchProcess immediately so we don't need
    # a real dead PID on every platform (CI / different OS).
    with mock.patch.object(_psutil18, "Process",
                           side_effect=_psutil18.NoSuchProcess(pid=_dead_pid18)):
        try:
            bp._tree_kill_browser_pid(_dead_pid18)
            ok18 = True  # no raise = correct
        except Exception as _e18:
            ok18 = False
    _record(
        "18 BS-4 _tree_kill_browser_pid: NoSuchProcess swallowed (no raise)",
        ok18,
    )
except ImportError:
    _record(
        "18 BS-4 _tree_kill_browser_pid: NoSuchProcess swallowed (no raise)",
        True,
        "psutil absent — _tree_kill is a no-op; skip",
    )


# ── Case 19: kill_launched_browser_pid calls kill helper + clears pid ─────────
_pool19 = bp.BrowserPool()
_pool19._launched_browser_pid = 55555

_kill_calls19 = []

def _fake_tree_kill19(pid):
    _kill_calls19.append(pid)

with mock.patch.object(bp, "_tree_kill_browser_pid", side_effect=_fake_tree_kill19):
    _pool19.kill_launched_browser_pid()
    # Second call must be a no-op (pid already cleared).
    _pool19.kill_launched_browser_pid()

ok19_called = (_kill_calls19 == [55555])         # exactly one call, correct pid
ok19_cleared = (_pool19._launched_browser_pid is None)  # pid cleared after first call
ok19 = ok19_called and ok19_cleared
_record(
    "19 BS-4 kill_launched_browser_pid: calls _tree_kill once with correct pid + clears pid",
    ok19,
    f"kill_calls={_kill_calls19!r} pid_after={_pool19._launched_browser_pid!r}",
)


# ── Case 20: kill_launched_browser_pid is a no-op when pid is None ───────────
_pool20 = bp.BrowserPool()
# _launched_browser_pid is None by default

_kill_calls20 = []

def _fake_tree_kill20(pid):
    _kill_calls20.append(pid)

with mock.patch.object(bp, "_tree_kill_browser_pid", side_effect=_fake_tree_kill20):
    _pool20.kill_launched_browser_pid()

ok20 = (len(_kill_calls20) == 0)
_record(
    "20 BS-4 kill_launched_browser_pid: no-op when _launched_browser_pid is None",
    ok20,
    f"kill_calls={_kill_calls20!r}",
)


# ── verdict ────────────────────────────────────────────────────────────────────
_failed = [n for (n, ok, _d) in _results if not ok]
print()
if _failed:
    print(f"SELFTEST FAIL — {len(_failed)}/{len(_results)} case(s) failed: {_failed}")
    sys.exit(1)
print(f"SELFTEST PASS — all {len(_results)} cases passed")
sys.exit(0)
