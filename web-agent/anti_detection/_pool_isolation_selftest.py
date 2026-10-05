#!/usr/bin/env python3.11
"""Headless self-test for the fail-CLOSED profile-lock reclaim fix (UNIT NB-BROWSER-ISO).

The bug: a SECOND browser instance could seize a running (FIRST) instance's live
Chrome user-data-dir because _profile_lock_state() returned the reclaimable
'stale' for BOTH a provably-dead pid AND an unparseable/garbage lock. The fix
splits that into 'dead' (provably-dead pid — reclaimable, preserves crash
recovery) vs 'unknown' (unparseable — FAIL CLOSED, never reclaimed), and every
reclaim path now reclaims ONLY 'dead'.

Cases (all must PASS; exits non-zero on any FAIL):
  A  a 'live' lock on slot 1  -> _lease_pool_slot() returns slot 2; slot 1's
     SingletonLock is UNTOUCHED (never disturb the running holder).
  B  an UNPARSEABLE ('garbage-no-pid') lock on slot 1 -> returns slot 2 and
     slot 1's lock is NOT removed. THIS IS THE FIX (pre-fix it reclaimed slot 1).
  C  a provably-DEAD pid lock on slot 1 -> reclaims slot 1 (crash recovery kept).
  D  explicit STEALTH_PROFILE_DIR pointing at a dir with an unparseable lock ->
     resolves to a temp fallback, NOT the locked dir.
  E  a dead-pid explicit dir -> lock cleared + the dir reused (not temp-fallback).

This test drives the REAL functions in anti_detection.browser_pool. It never
launches a browser (headless-safe): it fabricates SingletonLock symlinks and
asserts the reclaim decision + which lock files survive.
"""
import os
import sys
import tempfile

# Make `anti_detection` importable whether run from job-search/ or elsewhere.
_HERE = os.path.dirname(os.path.abspath(__file__))
_JOBSEARCH = os.path.dirname(_HERE)
for _p in (_JOBSEARCH, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import anti_detection.browser_pool as bp  # noqa: E402


# ── helpers ───────────────────────────────────────────────────────────────────
def _dead_pid() -> int:
    """A pid that is provably NOT alive (parseable so it classifies as 'dead')."""
    pid = 999999
    while bp._pid_alive(pid):
        pid -= 1
    return pid


def _write_lock(profile_dir: str, target: str) -> str:
    """Create a Chrome SingletonLock symlink pointing at `target`."""
    os.makedirs(profile_dir, exist_ok=True)
    lock = os.path.join(profile_dir, "SingletonLock")
    if os.path.islink(lock) or os.path.exists(lock):
        os.unlink(lock)
    os.symlink(target, lock)
    return lock


def _lock_present(profile_dir: str) -> bool:
    lock = os.path.join(profile_dir, "SingletonLock")
    return os.path.islink(lock) or os.path.exists(lock)


_HOST = "selftest-host"
_results = []


def _record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── shared setup: two controlled pool slots ────────────────────────────────────
_base = tempfile.mkdtemp(prefix="pool_isolation_selftest_")
_slot1 = os.path.join(_base, "slot_1")
_slot2 = os.path.join(_base, "slot_2")
os.makedirs(_slot1, exist_ok=True)
os.makedirs(_slot2, exist_ok=True)

# Monkeypatch _pool_slots so _lease_pool_slot iterates OUR isolated dirs, not the
# real default profile. We restore it after the pool-path cases.
_orig_pool_slots = bp._pool_slots
bp._pool_slots = lambda: [_slot1, _slot2]


def _reset_slots():
    for s in (_slot1, _slot2):
        lock = os.path.join(s, "SingletonLock")
        if os.path.islink(lock) or os.path.exists(lock):
            os.unlink(lock)


# ── Case A: live lock on slot 1 → lease slot 2, slot 1 untouched ───────────────
_reset_slots()
_write_lock(_slot1, f"{_HOST}-{os.getpid()}")  # our OWN pid = provably alive
leased = bp._lease_pool_slot()
okA = (leased == _slot2) and _lock_present(_slot1) \
    and bp._profile_lock_state(_slot1) == "live"
_record("A live-not-reclaimed",
        okA, f"leased={leased!r} slot1_lock_present={_lock_present(_slot1)}")

# ── Case B: unparseable lock on slot 1 → lease slot 2, slot 1 NOT reclaimed ────
_reset_slots()
_write_lock(_slot1, "garbage-no-pid")  # unparseable → 'unknown'
_stateB = bp._profile_lock_state(_slot1)
leasedB = bp._lease_pool_slot()
okB = (_stateB == "unknown") and (leasedB == _slot2) and _lock_present(_slot1)
_record("B unknown-not-reclaimed [the fix]",
        okB, f"state={_stateB!r} leased={leasedB!r} slot1_lock_present={_lock_present(_slot1)}")

# ── Case C: provably-dead pid lock on slot 1 → reclaim slot 1 ──────────────────
_reset_slots()
_write_lock(_slot1, f"{_HOST}-{_dead_pid()}")  # parseable + dead → 'dead'
_stateC = bp._profile_lock_state(_slot1)
leasedC = bp._lease_pool_slot()
okC = (_stateC == "dead") and (leasedC == _slot1) and (not _lock_present(_slot1))
_record("C dead-reclaimed [crash recovery]",
        okC, f"state={_stateC!r} leased={leasedC!r} slot1_lock_present={_lock_present(_slot1)}")

# restore the real pool-slot resolver before touching the explicit path
_reset_slots()
bp._pool_slots = _orig_pool_slots


# ── explicit-path helper: reproduce the _ensure_persistent_chrome_context branch ──
def _explicit_resolve(profile_dir: str):
    """Mirror the explicit-profile branch's dir-resolution decision WITHOUT
    launching a browser. Returns the profile_dir the launcher would actually
    use (either the resolved dir, cleared; or a temp fallback)."""
    lock_state = bp._profile_lock_state(profile_dir)
    if lock_state == "dead":
        bp._clear_stale_profile_lock(profile_dir)
        return profile_dir
    elif lock_state in ("live", "unknown"):
        return tempfile.mkdtemp(prefix="stealth_profile_fallback_")
    return profile_dir  # 'free'


# ── Case D: explicit dir with unparseable lock → temp fallback, NOT the dir ────
_explicit_unknown = os.path.join(_base, "explicit_unknown")
os.makedirs(_explicit_unknown, exist_ok=True)
_write_lock(_explicit_unknown, "garbage-no-pid")
os.environ["STEALTH_PROFILE_DIR"] = _explicit_unknown
_resolvedD = bp._resolve_profile_dir()
_usedD = _explicit_resolve(_resolvedD)
okD = (_resolvedD == _explicit_unknown) and (_usedD != _explicit_unknown) \
    and ("stealth_profile_fallback_" in os.path.basename(_usedD)) \
    and _lock_present(_explicit_unknown)  # locked dir left untouched
_record("D explicit-unknown->temp-fallback",
        okD, f"used={os.path.basename(_usedD)!r} locked_dir_untouched={_lock_present(_explicit_unknown)}")

# ── Case E: explicit dir with dead-pid lock → cleared + reused (no fallback) ───
_explicit_dead = os.path.join(_base, "explicit_dead")
os.makedirs(_explicit_dead, exist_ok=True)
_write_lock(_explicit_dead, f"{_HOST}-{_dead_pid()}")
os.environ["STEALTH_PROFILE_DIR"] = _explicit_dead
_resolvedE = bp._resolve_profile_dir()
_usedE = _explicit_resolve(_resolvedE)
okE = (_usedE == _explicit_dead) and (not _lock_present(_explicit_dead))
_record("E explicit-dead->reuse",
        okE, f"used={os.path.basename(_usedE)!r} lock_cleared={not _lock_present(_explicit_dead)}")

os.environ.pop("STEALTH_PROFILE_DIR", None)


# ── verdict ────────────────────────────────────────────────────────────────────
_failed = [n for (n, ok, _d) in _results if not ok]
print()
if _failed:
    print(f"SELFTEST FAIL — {len(_failed)}/{len(_results)} case(s) failed: {_failed}")
    sys.exit(1)
print(f"SELFTEST PASS — all {len(_results)} cases passed")
sys.exit(0)
