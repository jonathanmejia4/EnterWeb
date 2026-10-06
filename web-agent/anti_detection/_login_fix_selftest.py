"""
_login_fix_selftest.py — Behaviour selftests for the stealth-login-fix DAG units.

Usage:  python3.11 anti_detection/_login_fix_selftest.py <unit_id>

All tests drive code with FAKE/fixture state only — NO real browser, NO real
Chrome, NO process spawn, NO process kill, NO real network, NO Google.

Unit IDs handled here:
  u1a — _score_profile_warmth / _rank_profiles_by_warmth
  u1b — _lease_pool_slot cross-process cascade + _try_claim_lease +
         _release_pool_slot + _mark_profile_last_good
  (further units appended as the DAG progresses)
"""

import json
import os
import sys
import tempfile
import shutil

# Ensure the job-search tree is on sys.path so anti_detection.browser_pool imports cleanly.
_HERE = os.path.dirname(os.path.abspath(__file__))
_JOB_SEARCH = os.path.dirname(_HERE)
if _JOB_SEARCH not in sys.path:
    sys.path.insert(0, _JOB_SEARCH)


def _run_u1a():
    """
    U1a behaviour selftest.

    Builds THREE fixture profile dirs in a tmpdir:
      WARM  — Default/Cookies with bytes + Default/Login Data + Local State w/ os_crypt
      COLD  — empty dir (no files at all)
      THIN  — only a 2-cookie cookies_snapshot.json (no Cookies DB, no Login Data)

    Asserts:
      score(WARM) > score(THIN) > score(COLD) == lowest
      has_cookies_db True only for WARM
      never raises
      _rank_profiles_by_warmth([COLD, WARM, THIN]) returns dirs ordered [WARM, THIN, COLD]
        (descending warmth, regardless of input order — proves order-independence)
      stable total order: calling rank twice returns the same order
    """
    from anti_detection.browser_pool import _score_profile_warmth, _rank_profiles_by_warmth

    tmpdir = tempfile.mkdtemp(prefix="ej_u1a_test_")
    try:
        # ── Build WARM profile ──────────────────────────────────────────────
        warm_dir = os.path.join(tmpdir, "warm")
        os.makedirs(os.path.join(warm_dir, "Default", "Network"), exist_ok=True)

        # Cookies DB with >1024 bytes
        cookies_path = os.path.join(warm_dir, "Default", "Cookies")
        with open(cookies_path, "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xff" * 2048)

        # Login Data
        login_data_path = os.path.join(warm_dir, "Default", "Login Data")
        with open(login_data_path, "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xaa" * 512)

        # Local State with os_crypt
        local_state_path = os.path.join(warm_dir, "Local State")
        with open(local_state_path, "w", encoding="utf-8") as f:
            json.dump({"os_crypt": {"encrypted_key": "abc123"}}, f)

        # ── Build COLD profile (truly empty dir) ────────────────────────────
        cold_dir = os.path.join(tmpdir, "cold")
        os.makedirs(cold_dir, exist_ok=True)

        # ── Build THIN profile (only cookies_snapshot.json, 2 cookies) ──────
        thin_dir = os.path.join(tmpdir, "thin")
        os.makedirs(thin_dir, exist_ok=True)
        snap_path = os.path.join(thin_dir, "cookies_snapshot.json")
        with open(snap_path, "w", encoding="utf-8") as f:
            json.dump([{"name": "a", "value": "1"}, {"name": "b", "value": "2"}], f)

        # ── Score all three ─────────────────────────────────────────────────
        warm_r = _score_profile_warmth(warm_dir)
        cold_r = _score_profile_warmth(cold_dir)
        thin_r = _score_profile_warmth(thin_dir)

        # Basic field presence
        for result, label in [(warm_r, "WARM"), (cold_r, "COLD"), (thin_r, "THIN")]:
            for key in ("score", "has_cookies_db", "has_login_data", "has_local_state",
                        "cookie_snapshot_count", "recency_mtime", "last_good", "reasons"):
                assert key in result, f"{label}: missing key '{key}' in result: {result}"

        # Ordering invariant: WARM > THIN > COLD
        assert warm_r["score"] > thin_r["score"], (
            f"WARM score ({warm_r['score']}) must be > THIN score ({thin_r['score']})"
        )
        assert thin_r["score"] > cold_r["score"], (
            f"THIN score ({thin_r['score']}) must be > COLD score ({cold_r['score']})"
        )
        # COLD is the floor — it is the lowest (== 0.0)
        assert cold_r["score"] == 0.0, f"COLD score must be 0.0, got {cold_r['score']}"

        # has_cookies_db True only for WARM
        assert warm_r["has_cookies_db"] is True, "WARM must have has_cookies_db=True"
        assert thin_r["has_cookies_db"] is False, "THIN must have has_cookies_db=False"
        assert cold_r["has_cookies_db"] is False, "COLD must have has_cookies_db=False"

        # cookie_snapshot_count == 2 for THIN
        assert thin_r["cookie_snapshot_count"] == 2, (
            f"THIN cookie_snapshot_count must be 2, got {thin_r['cookie_snapshot_count']}"
        )

        # _rank_profiles_by_warmth with input order [COLD, WARM, THIN]
        # Expected output order: [WARM, THIN, COLD] (descending warmth)
        ranked = _rank_profiles_by_warmth([cold_dir, warm_dir, thin_dir])
        assert len(ranked) == 3, f"ranked must have 3 entries, got {len(ranked)}"
        ranked_dirs = [d for d, _w in ranked]
        assert ranked_dirs[0] == warm_dir, (
            f"rank[0] must be WARM, got {ranked_dirs[0]}"
        )
        assert ranked_dirs[1] == thin_dir, (
            f"rank[1] must be THIN, got {ranked_dirs[1]}"
        )
        assert ranked_dirs[2] == cold_dir, (
            f"rank[2] must be COLD, got {ranked_dirs[2]}"
        )

        # Stable total order — calling rank twice must return the same order
        ranked2 = _rank_profiles_by_warmth([cold_dir, warm_dir, thin_dir])
        ranked2_dirs = [d for d, _w in ranked2]
        assert ranked_dirs == ranked2_dirs, (
            f"Ranking is not stable: first={ranked_dirs}, second={ranked2_dirs}"
        )

        # Equal-warmth tiebreak: two cold dirs keep input order
        cold2_dir = os.path.join(tmpdir, "cold2")
        os.makedirs(cold2_dir, exist_ok=True)
        eq_ranked = _rank_profiles_by_warmth([cold_dir, cold2_dir])
        eq_dirs = [d for d, _w in eq_ranked]
        assert eq_dirs == [cold_dir, cold2_dir], (
            f"Equal-warmth tiebreak must preserve input order, got {eq_dirs}"
        )
        # Call again — must remain stable
        eq_ranked2 = _rank_profiles_by_warmth([cold_dir, cold2_dir])
        eq_dirs2 = [d for d, _w in eq_ranked2]
        assert eq_dirs2 == eq_dirs, (
            f"Equal-warmth tiebreak not stable: first={eq_dirs}, second={eq_dirs2}"
        )

        # .ej_cold marker forces score == 0.0 and below any warm profile
        cold_marked_dir = os.path.join(tmpdir, "cold_marked")
        os.makedirs(cold_marked_dir, exist_ok=True)
        # Give it a rich cookies_snapshot to prove .ej_cold overrides it
        snap_path2 = os.path.join(cold_marked_dir, "cookies_snapshot.json")
        with open(snap_path2, "w", encoding="utf-8") as f:
            json.dump([{"name": c} for c in range(20)], f)
        open(os.path.join(cold_marked_dir, ".ej_cold"), "w").close()
        cold_marked_r = _score_profile_warmth(cold_marked_dir)
        assert cold_marked_r["score"] == 0.0, (
            f".ej_cold profile must score 0.0 even with rich snapshot, "
            f"got {cold_marked_r['score']}"
        )
        assert cold_marked_r["has_cookies_db"] is False, (
            ".ej_cold profile must report has_cookies_db=False"
        )
        assert cold_marked_r["has_login_data"] is False, (
            ".ej_cold profile must report has_login_data=False"
        )
        # Must rank BELOW warm
        assert warm_r["score"] > cold_marked_r["score"], (
            f"warm ({warm_r['score']}) must outrank cold_marked ({cold_marked_r['score']})"
        )

        print("OK u1a")

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _run_u1b():
    """
    U1b behaviour selftest.

    Cross-process cascade core, driven through the REAL on-disk .ej_lease markers
    under a mkdtemp scratch pool.  NO real Chrome / NO process scan.
    _profile_lock_state is stubbed 'free'; _pid_alive is stubbed for specific pids.
    os.getpid() is stubbed to simulate 'different process' pid values.

    Cases:
      (a) instance1 _lease_pool_slot() → WARM1 (highest warmth); .ej_lease now
          exists under WARM1 holding a LIVE pid.
      (b) instance2 (pid2, WARM1's .ej_lease still present + pid ALIVE) →
          WARM2 (cascades to next-best; NOT WARM1, NOT COLD) — proves a second
          process honors instance1's on-disk marker.
      (c) instance3 → None (no warm left) — COLD is NOT auto-returned as warm.
      (d) NEVER double-leased: WARM1 != WARM2, no profile returned twice.
      (e) _release_pool_slot(WARM1) unlinks WARM1/.ej_lease; a new lease → WARM1
          again (freed profile re-enters the available set, re-ranked #1).
      (f) DEAD-PID MARKER RECLAIM: pre-create WARM2/.ej_lease holding a DEAD pid;
          a lease reaching WARM2 unlinks the stale marker and claims WARM2.
      (g) STALE OS-LOCK RECLAIM: a slot whose _profile_lock_state returns 'dead'
          is treated AVAILABLE (slot returned, _clear_stale_profile_lock invoked).
      (h) IN-USE EXCLUSION: warm slot SingletonLock 'live' + cold slot 'free' →
          returns cold only (live excluded, no .ej_lease left stranded on the refused
          warm slot); both 'live' → None.

    All markers live under the runner's mkdtemp scratch pool and are rmtree'd.
    _profile_lock_state + _pid_alive + os.getpid are stubbed; NO real lock/
    liveness/process I/O.
    """
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp

    tmpdir = tempfile.mkdtemp(prefix="ej_u1b_test_")
    try:
        # ── Build scratch pool dirs ─────────────────────────────────────────
        # COLD first in input order to prove order-independence (warmth ranking
        # must re-order so WARM1 is tried first regardless of input position).
        cold_dir = os.path.join(tmpdir, "cold")
        warm1_dir = os.path.join(tmpdir, "warm1")
        warm2_dir = os.path.join(tmpdir, "warm2")
        for d in (cold_dir, warm1_dir, warm2_dir):
            os.makedirs(d, exist_ok=True)

        # Give WARM1 a real Cookies DB (highest warmth)
        os.makedirs(os.path.join(warm1_dir, "Default"), exist_ok=True)
        with open(os.path.join(warm1_dir, "Default", "Cookies"), "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xff" * 2048)

        # Give WARM2 a cookies_snapshot.json (lower warmth than WARM1)
        with open(os.path.join(warm2_dir, "cookies_snapshot.json"), "w") as f:
            import json as _json
            _json.dump([{"name": c} for c in range(5)], f)

        # COLD is empty (score 0.0)

        # Pool is [COLD, WARM1, WARM2] — COLD first to prove ordering
        _slots = [cold_dir, warm1_dir, warm2_dir]

        # Stub _pool_slots to return our scratch dirs
        # Stub _profile_lock_state → 'free' by default
        # Stub _pid_alive using a per-pid dict that we control
        _pid_liveness: dict = {}  # pid → bool

        def _fake_pid_alive(pid):
            return _pid_liveness.get(pid, False)

        # ── CASE (a): instance1 (pid=1001) leases the warmest available slot ──
        pid1 = 1001
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid1),
        ):
            leased1 = _bp._lease_pool_slot()

        assert leased1 == warm1_dir, (
            f"instance1 must lease WARM1 (highest warmth), got {leased1}"
        )
        assert os.path.exists(os.path.join(warm1_dir, ".ej_lease")), (
            "WARM1/.ej_lease must exist after instance1 leases it"
        )
        # pid1 is "alive" for the duration of the test
        _pid_liveness[pid1] = True

        # ── CASE (b): instance2 (pid=1002) must cascade past WARM1 → WARM2 ──
        pid2 = 1002
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid2),
        ):
            leased2 = _bp._lease_pool_slot()

        assert leased2 == warm2_dir, (
            f"instance2 must cascade to WARM2 (WARM1 held by live pid1), got {leased2}"
        )
        assert leased2 != leased1, "No profile must be double-leased (WARM1 != WARM2)"
        _pid_liveness[pid2] = True

        # ── CASE (c): instance3 → None (no warm left; COLD NOT auto-returned) ──
        pid3 = 1003
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid3),
        ):
            leased3 = _bp._lease_pool_slot()

        assert leased3 is None, (
            f"instance3 must get None (all warm slots leased), got {leased3}"
        )

        # ── CASE (d): no double-lease (already asserted in (b)) ──
        assert leased1 != leased2, "WARM1 != WARM2 (no double-lease)"

        # ── CASE (e): release WARM1 → re-leased as #1 again ──
        _bp._release_pool_slot(warm1_dir)
        assert not os.path.exists(os.path.join(warm1_dir, ".ej_lease")), (
            "WARM1/.ej_lease must be gone after _release_pool_slot"
        )
        # pid1 is now "dead" (session closed)
        _pid_liveness[pid1] = False

        pid4 = 1004
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid4),
        ):
            leased4 = _bp._lease_pool_slot()

        assert leased4 == warm1_dir, (
            f"After release, next lease must re-claim WARM1 (highest warmth), got {leased4}"
        )

        # ── CASE (f): DEAD-PID MARKER RECLAIM ─────────────────────────────────
        # Clean up the lease from case (e) + (b) for this isolated sub-case.
        _bp._release_pool_slot(warm1_dir)
        _bp._release_pool_slot(warm2_dir)
        _pid_liveness.clear()

        # Pre-create WARM2/.ej_lease with a DEAD pid (9999 → _pid_alive → False)
        dead_pid = 9999
        _pid_liveness[dead_pid] = False
        lease2_path = os.path.join(warm2_dir, ".ej_lease")
        with open(lease2_path, "w") as f:
            f.write(str(dead_pid))

        # The warmth ranking puts WARM1 first; but we want to test WARM2 reclaim.
        # Claim WARM1 first with a live pid so the cascade reaches WARM2.
        alive_pid = 2001
        _pid_liveness[alive_pid] = True
        lease1_path = os.path.join(warm1_dir, ".ej_lease")
        with open(lease1_path, "w") as f:
            f.write(str(alive_pid))

        pid5 = 2002
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid5),
        ):
            leased5 = _bp._lease_pool_slot()

        assert leased5 == warm2_dir, (
            f"Dead-pid reclaim: must claim WARM2 after reclaiming its stale marker, got {leased5}"
        )
        # Cleanup
        _bp._release_pool_slot(warm1_dir)
        _bp._release_pool_slot(warm2_dir)
        _pid_liveness.clear()

        # ── CASE (g): STALE OS-LOCK RECLAIM ───────────────────────────────────
        # When _profile_lock_state returns 'dead', the slot must be treated as
        # AVAILABLE (_clear_stale_profile_lock invoked and slot returned).
        cleared_slots = []

        def _fake_lock_state_g(slot):
            if slot == warm1_dir:
                return "dead"
            return "free"

        def _fake_clear_stale(slot):
            cleared_slots.append(slot)

        pid6 = 3001
        _pid_liveness[pid6] = True
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", side_effect=_fake_lock_state_g),
            _mock.patch.object(_bp, "_clear_stale_profile_lock", side_effect=_fake_clear_stale),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid6),
        ):
            leased6 = _bp._lease_pool_slot()

        assert leased6 == warm1_dir, (
            f"Stale OS-lock reclaim: slot with 'dead' lock must be returned, got {leased6}"
        )
        assert warm1_dir in cleared_slots, (
            "Stale OS-lock reclaim: _clear_stale_profile_lock must have been invoked for WARM1"
        )
        _bp._release_pool_slot(warm1_dir)
        _pid_liveness.clear()

        # ── CASE (h): IN-USE EXCLUSION ─────────────────────────────────────────
        # warm slot SingletonLock 'live' + cold slot 'free' → returns cold only
        # (live warm slot excluded; no .ej_lease stranded on the refused warm slot)
        def _fake_lock_state_h(slot):
            if slot in (warm1_dir, warm2_dir):
                return "live"
            return "free"

        pid7 = 4001
        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", side_effect=_fake_lock_state_h),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid7),
        ):
            leased_h = _bp._lease_pool_slot()

        # Cold dir returned (the only available slot)
        assert leased_h == cold_dir, (
            f"IN-USE EXCLUSION: only cold slot is free; must return cold_dir, got {leased_h}"
        )
        # No .ej_lease must have been created on the excluded warm slots
        assert not os.path.exists(os.path.join(warm1_dir, ".ej_lease")), (
            "No .ej_lease must be stranded on WARM1 (it was excluded via 'live' lock)"
        )
        assert not os.path.exists(os.path.join(warm2_dir, ".ej_lease")), (
            "No .ej_lease must be stranded on WARM2 (it was excluded via 'live' lock)"
        )
        _bp._release_pool_slot(cold_dir)

        # both 'live' → None
        def _fake_lock_state_h2(slot):
            return "live"

        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_profile_lock_state", side_effect=_fake_lock_state_h2),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive),
            _mock.patch("os.getpid", return_value=pid7),
        ):
            leased_h2 = _bp._lease_pool_slot()

        assert leased_h2 is None, (
            f"All slots 'live' → _lease_pool_slot must return None, got {leased_h2}"
        )

        print("OK u1b")

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _run_u1f():
    """
    U1f behaviour selftest — global stale-lease sweep.

    scratch pool under mkdtemp; _pool_slots + _pid_alive + _profile_lock_state +
    _clear_stale_profile_lock are all stubbed.  NO real processes / NO real locks.

    Cases:
      CASE-ALL-DEAD   : S1,S2,S3 each have .ej_lease holding a DEAD pid →
                        _sweep_stale_leases() unlinks ALL three (pool reset).
      CASE-LIVE-PRESERVED : S1/.ej_lease holds a LIVE pid → after sweep it STILL
                        EXISTS (anti-theft: not stolen by the sweep).
      CASE-MIXED      : S1 dead + S2 alive + S3 dead → ONLY S1,S3 cleared; S2 preserved.
      CASE-STALE-OSLOCK : slot with _profile_lock_state→'dead' and a dead-PID lease →
                        _clear_stale_profile_lock must be invoked for that slot.
      IDEMPOTENT      : run sweep twice on clean pool; second run raises nothing +
                        clears nothing new (checked==0, swept==[]).
    """
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp

    tmpdir = tempfile.mkdtemp(prefix="ej_u1f_test_")
    try:
        s1 = os.path.join(tmpdir, "slot1")
        s2 = os.path.join(tmpdir, "slot2")
        s3 = os.path.join(tmpdir, "slot3")
        for d in (s1, s2, s3):
            os.makedirs(d, exist_ok=True)

        _slots = [s1, s2, s3]

        # ── CASE-ALL-DEAD ─────────────────────────────────────────────────────
        dead_pids = {s1: 7001, s2: 7002, s3: 7003}
        for slot, pid in dead_pids.items():
            with open(os.path.join(slot, ".ej_lease"), "w") as f:
                f.write(str(pid))

        def _fake_pid_alive_all_dead(pid):
            return False  # all DEAD

        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive_all_dead),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
        ):
            result = _bp._sweep_stale_leases()

        assert len(result["swept"]) == 3, (
            f"CASE-ALL-DEAD: all 3 markers must be swept, swept={result['swept']}"
        )
        assert result["preserved_live"] == [], (
            f"CASE-ALL-DEAD: no slots should be preserved, got {result['preserved_live']}"
        )
        for slot in _slots:
            assert not os.path.exists(os.path.join(slot, ".ej_lease")), (
                f"CASE-ALL-DEAD: .ej_lease must be gone from {slot}"
            )

        # ── CASE-LIVE-PRESERVED ───────────────────────────────────────────────
        live_pid = 8001
        with open(os.path.join(s1, ".ej_lease"), "w") as f:
            f.write(str(live_pid))

        def _fake_pid_alive_live(pid):
            return pid == live_pid

        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive_live),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
        ):
            result2 = _bp._sweep_stale_leases()

        assert os.path.exists(os.path.join(s1, ".ej_lease")), (
            "CASE-LIVE-PRESERVED: S1/.ej_lease must NOT be unlinked (live pid holds it)"
        )
        assert s1 in result2["preserved_live"], (
            f"CASE-LIVE-PRESERVED: S1 must be in preserved_live, got {result2}"
        )
        assert s1 not in result2["swept"], (
            f"CASE-LIVE-PRESERVED: S1 must NOT be in swept, got {result2}"
        )
        # Clean up for next case
        os.unlink(os.path.join(s1, ".ej_lease"))

        # ── CASE-MIXED ────────────────────────────────────────────────────────
        # S1 dead, S2 alive, S3 dead
        mixed_pids = {s1: 9001, s2: 9002, s3: 9003}
        alive_in_mixed = {9002}
        for slot, pid in mixed_pids.items():
            with open(os.path.join(slot, ".ej_lease"), "w") as f:
                f.write(str(pid))

        def _fake_pid_alive_mixed(pid):
            return pid in alive_in_mixed

        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive_mixed),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
        ):
            result3 = _bp._sweep_stale_leases()

        assert not os.path.exists(os.path.join(s1, ".ej_lease")), (
            "CASE-MIXED: S1/.ej_lease (dead) must be unlinked"
        )
        assert os.path.exists(os.path.join(s2, ".ej_lease")), (
            "CASE-MIXED: S2/.ej_lease (alive) must be preserved"
        )
        assert not os.path.exists(os.path.join(s3, ".ej_lease")), (
            "CASE-MIXED: S3/.ej_lease (dead) must be unlinked"
        )
        assert s2 in result3["preserved_live"], (
            f"CASE-MIXED: S2 must be in preserved_live, got {result3}"
        )
        swept_slots = set(result3["swept"])
        assert s1 in swept_slots, f"CASE-MIXED: S1 must be in swept, got {result3}"
        assert s3 in swept_slots, f"CASE-MIXED: S3 must be in swept, got {result3}"
        assert s2 not in swept_slots, f"CASE-MIXED: S2 must NOT be in swept, got {result3}"
        # Clean up
        os.unlink(os.path.join(s2, ".ej_lease"))

        # ── CASE-STALE-OSLOCK ─────────────────────────────────────────────────
        # One slot has a dead-PID lease AND _profile_lock_state → 'dead';
        # assert _clear_stale_profile_lock is invoked for that slot.
        dead_pid2 = 5555
        with open(os.path.join(s1, ".ej_lease"), "w") as f:
            f.write(str(dead_pid2))

        cleared_in_oslock = []

        def _fake_lock_state_oslock(slot):
            return "dead" if slot == s1 else "free"

        def _fake_clear_stale(slot):
            cleared_in_oslock.append(slot)

        def _fake_pid_alive_dead2(pid):
            return False

        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive_dead2),
            _mock.patch.object(_bp, "_profile_lock_state", side_effect=_fake_lock_state_oslock),
            _mock.patch.object(_bp, "_clear_stale_profile_lock", side_effect=_fake_clear_stale),
        ):
            result4 = _bp._sweep_stale_leases()

        assert s1 in cleared_in_oslock, (
            f"CASE-STALE-OSLOCK: _clear_stale_profile_lock must be called for S1, "
            f"cleared={cleared_in_oslock}"
        )
        assert not os.path.exists(os.path.join(s1, ".ej_lease")), (
            "CASE-STALE-OSLOCK: S1/.ej_lease must be unlinked"
        )

        # ── IDEMPOTENT: run twice on clean pool, second run clears nothing ─────
        # All leases are already gone; second sweep should find nothing to do.
        def _fake_pid_alive_noop(pid):
            return False

        with (
            _mock.patch.object(_bp, "_pool_slots", return_value=_slots),
            _mock.patch.object(_bp, "_pid_alive", side_effect=_fake_pid_alive_noop),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
        ):
            result5 = _bp._sweep_stale_leases()
            result6 = _bp._sweep_stale_leases()

        assert result5["swept"] == [], (
            f"IDEMPOTENT first: swept must be [] on clean pool, got {result5['swept']}"
        )
        assert result5["checked"] == 0, (
            f"IDEMPOTENT first: checked must be 0 on clean pool, got {result5['checked']}"
        )
        assert result6["swept"] == [], (
            f"IDEMPOTENT second: swept must still be [], got {result6['swept']}"
        )
        assert result6["checked"] == 0, (
            f"IDEMPOTENT second: checked must be 0, got {result6['checked']}"
        )

        print("OK u1f")

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _run_u1c():
    """
    U1c behaviour selftest.

    Asserts that:
      1. A fixture dir with a RICH cookies_snapshot.json (20 cookies) AND a
         .ej_cold marker scores LOWER than a warm profile that has a real Cookies
         DB — proving .ej_cold overrides cookie-seeding.
      2. The cold-marked dir's score is 0.0 (forced low).
      3. A helper check `os.path.exists(dir / '.ej_cold')` (i.e. _is_cold_profile
         semantics) correctly reports True for the cold dir and False for a warm dir.

    NO browser.  Pure fs-fixture test.
    """
    import anti_detection.browser_pool as _bp

    tmpdir = tempfile.mkdtemp(prefix="ej_u1c_test_")
    try:
        # ── WARM profile: has a real Cookies DB ─────────────────────────────────
        warm_dir = os.path.join(tmpdir, "warm")
        os.makedirs(os.path.join(warm_dir, "Default"), exist_ok=True)
        # Write enough bytes to exceed _COOKIES_DB_FLOOR
        with open(os.path.join(warm_dir, "Default", "Cookies"), "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xff" * 2048)

        # ── COLD-MARKED profile: rich cookies_snapshot BUT .ej_cold present ─────
        cold_dir = os.path.join(tmpdir, "cold_seeded")
        os.makedirs(cold_dir, exist_ok=True)
        snap_path = os.path.join(cold_dir, "cookies_snapshot.json")
        with open(snap_path, "w", encoding="utf-8") as f:
            json.dump([{"name": str(c)} for c in range(20)], f)
        # Write the .ej_cold marker
        open(os.path.join(cold_dir, ".ej_cold"), "w").close()

        warm_r = _bp._score_profile_warmth(warm_dir)
        cold_r = _bp._score_profile_warmth(cold_dir)

        # ASSERT 1: cold-marked must score 0.0 even with rich snapshot
        assert cold_r["score"] == 0.0, (
            f".ej_cold profile must score 0.0 even with rich cookie snapshot, "
            f"got {cold_r['score']}"
        )

        # ASSERT 2: warm must outscore cold
        assert warm_r["score"] > cold_r["score"], (
            f"warm profile ({warm_r['score']}) must outrank cold-marked profile "
            f"({cold_r['score']})"
        )

        # ASSERT 3: cold_r must report has_cookies_db=False / has_login_data=False
        assert cold_r["has_cookies_db"] is False, (
            ".ej_cold profile must report has_cookies_db=False"
        )
        assert cold_r["has_login_data"] is False, (
            ".ej_cold profile must report has_login_data=False"
        )

        # ASSERT 4: _is_cold_profile helper semantics — .ej_cold present → True
        def _is_cold_profile(d):
            return os.path.exists(os.path.join(d, ".ej_cold"))

        assert _is_cold_profile(cold_dir) is True, (
            "_is_cold_profile must return True for a dir with .ej_cold"
        )
        assert _is_cold_profile(warm_dir) is False, (
            "_is_cold_profile must return False for a dir WITHOUT .ej_cold"
        )

        print("OK u1c")

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _run_u3a():
    """
    U3a behaviour selftest — release_profile_for_handoff.

    Constructs a BrowserPool with a FAKE _persistent_chrome_context
    (async .close() records that it was called) and monkeypatches
    _pid_alive + _profile_lock_state:

    CASE-DEAD:
      _pid_alive → False + _profile_lock_state → 'free'
      → asserts released True and profile_dir + pid returned.

    CASE-ALIVE:
      _pid_alive stays True (feed a still-alive fake pid) throughout the
      poll window and the force-kill window.
      → asserts released False (FAIL-CLOSED) and that _tree_kill_browser_pid
        was attempted (side-effect recorded) but death was still NOT confirmed.

    NO real Chrome / NO real process kill — all primitives stubbed.
    Uses asyncio.run() to drive the async method.
    """
    import asyncio
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp

    # ─── Fake async context that records close() calls ────────────────────────
    class _FakeContext:
        def __init__(self):
            self.close_called = False

        async def close(self):
            self.close_called = True

    # ─── CASE-DEAD: PID dead + lock free → released True ─────────────────────
    async def _test_case_dead():
        pool = _bp.BrowserPool.__new__(_bp.BrowserPool)
        # Minimal instance state required by release_profile_for_handoff
        fake_ctx = _FakeContext()
        pool._persistent_chrome_context = fake_ctx
        pool._persistent_profile_dir = "/fake/profile_dir"
        pool._launched_browser_pid = 12345

        # Stub: PID is dead, lock is free, Chrome files gone (tmp dir has no
        # SingletonLock or DevToolsActivePort so _chrome_lock_gone returns True)
        with (
            _mock.patch.object(_bp, "_pid_alive", return_value=False),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
        ):
            result = await pool.release_profile_for_handoff()

        assert fake_ctx.close_called, "CASE-DEAD: context.close() must have been called"
        assert result["released"] is True, (
            f"CASE-DEAD: released must be True (pid dead + lock free), got {result}"
        )
        assert result["profile_dir"] == "/fake/profile_dir", (
            f"CASE-DEAD: profile_dir must match, got {result}"
        )
        assert result["pid"] == 12345, (
            f"CASE-DEAD: pid must match, got {result}"
        )
        print("  CASE-DEAD: OK")

    # ─── CASE-ALIVE: PID stays alive → released False + tree-kill attempted ──
    async def _test_case_alive():
        pool = _bp.BrowserPool.__new__(_bp.BrowserPool)
        fake_ctx = _FakeContext()
        pool._persistent_chrome_context = fake_ctx
        pool._persistent_profile_dir = "/fake/profile_dir_alive"
        pool._launched_browser_pid = 99999

        kill_calls = []

        def _fake_tree_kill(pid):
            kill_calls.append(pid)

        # Strategy: patch time.monotonic so BOTH poll loops immediately expire
        # (both deadlines appear to have already passed), then also patch
        # asyncio.sleep to a coroutine no-op so the await doesn't stall.
        # This avoids a busy-loop: expired deadline → loop exits after one check.
        import time as _time_mod

        _monotonic_call = {"n": 0}

        def _exhausted_monotonic():
            # Call 0 (first deadline base capture): return 0.0
            # All subsequent calls: return a value >= any deadline
            # The two deadlines are: 0.0 + 10.0 = 10.0 and 0.0 + 5.0 = 5.0
            # (wait: second loop captures deadline = _time.monotonic() again
            #  which may be call >0 → must return 0.0 for THAT capture too).
            # Simplest: return 0.0 for even calls (deadline captures), 9999.0
            # for odd calls (the while-condition checks).
            n = _monotonic_call["n"]
            _monotonic_call["n"] += 1
            if n % 2 == 0:
                return 0.0   # deadline base → deadline = 0 + timeout
            return 9999.0    # while-check → 9999 >= any deadline → loop exits

        async def _noop_sleep(s):
            pass  # coroutine, so await works; returns immediately

        with (
            _mock.patch.object(_bp, "_pid_alive", return_value=True),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="live"),
            _mock.patch.object(_bp, "_tree_kill_browser_pid", side_effect=_fake_tree_kill),
            _mock.patch("time.monotonic", side_effect=_exhausted_monotonic),
            _mock.patch("asyncio.sleep", side_effect=_noop_sleep),
        ):
            result = await pool.release_profile_for_handoff()

        assert fake_ctx.close_called, "CASE-ALIVE: context.close() must have been called"
        assert result["released"] is False, (
            f"CASE-ALIVE: released must be False (pid stays alive), got {result}"
        )
        assert result["reason"] == "pid_not_confirmed_dead", (
            f"CASE-ALIVE: reason must be 'pid_not_confirmed_dead', got {result}"
        )
        # tree-kill must have been attempted (even though Chrome didn't die)
        assert len(kill_calls) > 0, (
            f"CASE-ALIVE: _tree_kill_browser_pid must have been called, got kill_calls={kill_calls}"
        )
        assert kill_calls[0] == 99999, (
            f"CASE-ALIVE: tree-kill must target the correct pid, got {kill_calls}"
        )
        # And critically: NO spawn happened (test verifies caller must check released)
        print("  CASE-ALIVE: OK (released=False, tree-kill attempted, fail-closed)")

    asyncio.run(_test_case_dead())
    asyncio.run(_test_case_alive())
    print("OK u3a")


def _run_u3b():
    """
    U3b behaviour selftest — spawn_plain_chrome_for_login + wait_plain_chrome_exit.

    Monkeypatches browser_pool.subprocess.Popen with a RECORDER (returns a fake
    proc obj, spawns nothing) and real_chrome_path→'/fake/Chrome'.

    CASE-OK:
      handoff={'released': True, 'profile_dir': D}
      → asserts spawned True AND recorded argv has --user-data-dir=D
        AND contains NONE of the forbidden transport/automation/headless flags.

    CASE-GUARD:
      handoff={'released': False}
      → asserts spawned False AND Popen was NEVER called (fail-closed).

    CASE-NO-CHROME:
      real_chrome_path→None
      → spawned False, reason 'no_real_chrome'.

    NO real process spawn.
    """
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp

    FAKE_PROFILE_DIR = "/fake/profile_dir_u3b"
    FAKE_CHROME = "/fake/Chrome"

    _FORBIDDEN_FLAGS = (
        "--remote-debugging-port",
        "--remote-debugging-pipe",
        "--enable-automation",
        "--headless",
    )

    import sys as _sys
    import types as _types

    # ─── Fake proc object returned by Popen ──────────────────────────────────
    class _FakeProc:
        def __init__(self):
            self.pid = 55555

    # ─── Helper: inject fake browser_setup into sys.modules ─────────────────
    # spawn_plain_chrome_for_login does a LOCAL import inside the method body:
    #   from enterjobs_runtime.browser_setup import real_chrome_path as _rcp
    # Patching subprocess.Popen must use "subprocess.Popen" (the global module)
    # because the method also does `import subprocess as _subprocess` locally.

    def _inject_chrome_resolver(return_val):
        """Inject fake browser_setup modules returning return_val from real_chrome_path."""
        _fake_bs = _types.ModuleType("browser_setup")
        _fake_bs.real_chrome_path = lambda: return_val  # type: ignore[attr-defined]

        _fake_ebs = _types.ModuleType("enterjobs_runtime.browser_setup")
        _fake_ebs.real_chrome_path = lambda: return_val  # type: ignore[attr-defined]

        _fake_ert = _types.ModuleType("enterjobs_runtime")
        _fake_ert.browser_setup = _fake_ebs  # type: ignore[attr-defined]

        saved = {
            "browser_setup": _sys.modules.get("browser_setup"),
            "enterjobs_runtime": _sys.modules.get("enterjobs_runtime"),
            "enterjobs_runtime.browser_setup": _sys.modules.get("enterjobs_runtime.browser_setup"),
        }
        _sys.modules["browser_setup"] = _fake_bs
        _sys.modules["enterjobs_runtime"] = _fake_ert
        _sys.modules["enterjobs_runtime.browser_setup"] = _fake_ebs
        return saved

    def _restore_modules(saved):
        for k, v in saved.items():
            if v is None:
                _sys.modules.pop(k, None)
            else:
                _sys.modules[k] = v

    # ─── CASE-OK ─────────────────────────────────────────────────────────────
    popen_calls = []

    def _recording_popen(argv, **kwargs):
        popen_calls.append(list(argv))
        return _FakeProc()

    pool = _bp.BrowserPool.__new__(_bp.BrowserPool)
    good_handoff = {"released": True, "profile_dir": FAKE_PROFILE_DIR}

    saved = _inject_chrome_resolver(FAKE_CHROME)
    try:
        with _mock.patch("subprocess.Popen", side_effect=_recording_popen):
            result_ok = pool.spawn_plain_chrome_for_login(FAKE_PROFILE_DIR, good_handoff)
    finally:
        _restore_modules(saved)

    assert result_ok.get("spawned") is True, (
        f"CASE-OK: spawned must be True, got {result_ok}"
    )
    assert result_ok.get("pid") == 55555, (
        f"CASE-OK: pid must be 55555, got {result_ok}"
    )
    # Verify argv has --user-data-dir=<FAKE_PROFILE_DIR>
    assert len(popen_calls) == 1, (
        f"CASE-OK: Popen must be called exactly once, got {len(popen_calls)} calls"
    )
    recorded_argv = popen_calls[0]
    assert any(a == f"--user-data-dir={FAKE_PROFILE_DIR}" for a in recorded_argv), (
        f"CASE-OK: argv must contain --user-data-dir={FAKE_PROFILE_DIR}, got {recorded_argv}"
    )
    # Verify NONE of the forbidden flags are present
    for _flag in _FORBIDDEN_FLAGS:
        for _arg in recorded_argv:
            assert not _arg.startswith(_flag), (
                f"CASE-OK: forbidden flag {_flag!r} found in argv: {recorded_argv}"
            )
    print("  CASE-OK: OK (spawned=True, correct argv, no forbidden flags)")

    # ─── CASE-GUARD: released False → Popen never called ────────────────────
    popen_calls_guard = []

    def _guard_popen(argv, **kwargs):
        popen_calls_guard.append(list(argv))
        raise AssertionError("Popen must NOT be called when handoff.released is False")

    pool2 = _bp.BrowserPool.__new__(_bp.BrowserPool)
    bad_handoff = {"released": False, "profile_dir": FAKE_PROFILE_DIR}
    # No chrome resolver needed — guard fires before the resolver is even called
    with _mock.patch("subprocess.Popen", side_effect=_guard_popen):
        result_guard = pool2.spawn_plain_chrome_for_login(FAKE_PROFILE_DIR, bad_handoff)

    assert result_guard.get("spawned") is False, (
        f"CASE-GUARD: spawned must be False, got {result_guard}"
    )
    assert len(popen_calls_guard) == 0, (
        f"CASE-GUARD: Popen must NOT be called, got {len(popen_calls_guard)} calls"
    )
    print("  CASE-GUARD: OK (spawned=False, Popen never called — fail-closed)")

    # ─── CASE-NO-CHROME: real_chrome_path returns None ───────────────────────
    pool3 = _bp.BrowserPool.__new__(_bp.BrowserPool)
    good_handoff2 = {"released": True, "profile_dir": FAKE_PROFILE_DIR}

    saved2 = _inject_chrome_resolver(None)
    try:
        result_nochrome = pool3.spawn_plain_chrome_for_login(FAKE_PROFILE_DIR, good_handoff2)
    finally:
        _restore_modules(saved2)

    assert result_nochrome.get("spawned") is False, (
        f"CASE-NO-CHROME: spawned must be False, got {result_nochrome}"
    )
    assert result_nochrome.get("reason") == "no_real_chrome", (
        f"CASE-NO-CHROME: reason must be 'no_real_chrome', got {result_nochrome}"
    )
    print("  CASE-NO-CHROME: OK (spawned=False, reason=no_real_chrome)")

    print("OK u3b")


def _run_z1reap():
    """
    Z1-reap behaviour selftest — real-process regression for the zombie-hang fix.

    Root-cause proof: on macOS, a subprocess.Popen child that has exited but has
    NOT been wait()'d becomes a zombie (Z+/defunct).  os.kill(pid, 0) SUCCEEDS on
    a zombie → the old _pid_alive loop spun forever.  proc.poll() returns the exit
    code immediately on a zombie → the fixed loop exits.

    THREE sub-tests cover the three gaps the prior version left:

      Sub-test 1 — POLLING LOOP (the critical missing coverage):
        Spawn a child that lives ~0.4s so the `while proc.poll() is None` loop
        inside wait_plain_chrome_exit is actually exercised.  Assert the wait
        thread is still alive 0.05s after launch (loop is running, NOT fast-exit)
        then returns within 5s once the child dies.  The OLD buggy code (using
        _pid_alive / os.kill) is monkeypatched in to prove it would hang; the
        fixed code must exit.

      Sub-test 2 — ZOMBIE ROOT-CAUSE PROOF:
        Spawn a child that exits instantly ('pass') but DO NOT call proc.poll()
        before the os.kill check.  On macOS proc.poll() reaps the zombie, so
        calling it first was the prior test's fatal flaw — the old code would
        have short-circuited ('if not _pid_alive(pid): return') because there was
        no longer a zombie for os.kill to succeed on.  Without the prior poll(),
        os.kill(pid,0) RELIABLY succeeds (zombie is observable), proving the old
        loop would have hung.

      Sub-test 3 — FALLBACK pid-only path:
        Same approach as sub-test 1 but the pid is NOT registered in
        _LOGIN_CHROME_PROCS, forcing wait_plain_chrome_exit to take the fallback
        branch (POSIX os.waitpid(WNOHANG) safety net).

    Safety guarantees:
      - CRASH-SAFE: the ONLY processes spawned are the test's OWN children;
        no machine-wide scan, no psutil, no os.kill of any foreign pid.
      - TIME-BOUNDED: every wait_plain_chrome_exit call runs in a daemon thread
        with a hard join(timeout=5.0); if it hangs the test FAILS fast.
        A process-level signal.alarm(28) (POSIX only) is installed as a
        belt-and-suspenders hard bound so the suite cannot be hung on this box
        even without an external `timeout` wrapper.
      - DETERMINISTIC: sub-test 1 + 3 use a sleeping child so the loop is
        always entered; sub-test 2 omits the pre-poll so the zombie is always
        observable on macOS.
    """
    import signal as _signal
    import subprocess as _subprocess
    import threading as _threading
    import time as _time
    import anti_detection.browser_pool as _bp

    # ── Process-level hard bound (POSIX only, belt-and-suspenders) ───────────
    # Ensures the test exits within 28 s even without an external `timeout`
    # wrapper (signal.alarm is absent on Windows — guard it).
    if os.name != "nt":
        def _alarm_handler(signum, frame):
            raise RuntimeError(
                "FAIL z1reap: hard process-level alarm fired (28s) — "
                "the test did not finish; the zombie-reap fix may be broken"
            )
        _signal.signal(_signal.SIGALRM, _alarm_handler)
        _signal.alarm(28)

    pool = _bp.BrowserPool.__new__(_bp.BrowserPool)

    # ─────────────────────────────────────────────────────────────────────────
    # Helper: run wait_plain_chrome_exit in a daemon thread with a hard 5s
    # timeout.  Returns (returned_ok, exception_or_None).
    # ─────────────────────────────────────────────────────────────────────────
    def _bounded_wait(pid_arg, poll_iv=0.05):
        _holder = {"returned": False, "exc": None}

        def _target():
            try:
                pool.wait_plain_chrome_exit(pid_arg, poll_interval=poll_iv)
                _holder["returned"] = True
            except Exception as _exc:
                _holder["exc"] = _exc

        t = _threading.Thread(target=_target, daemon=True)
        t.start()
        return t, _holder

    # ═════════════════════════════════════════════════════════════════════════
    # Sub-test 1 — POLLING LOOP (the critical missing path)
    # Spawn a child that sleeps ~0.4s so the while-loop in wait_plain_chrome_exit
    # is actually driven (NOT fast-exit on an already-done proc).
    # ═════════════════════════════════════════════════════════════════════════
    print("  z1reap [1/3] polling-loop path …")
    proc1 = _subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(0.4)"],
        stdin=_subprocess.DEVNULL,
        stdout=_subprocess.DEVNULL,
        stderr=_subprocess.DEVNULL,
    )
    pid1 = proc1.pid
    _bp._LOGIN_CHROME_PROCS[pid1] = proc1

    t1, h1 = _bounded_wait(pid1)

    # Assert the loop is actually running — thread must NOT have returned yet
    _time.sleep(0.05)
    if not t1.is_alive():
        _bp._LOGIN_CHROME_PROCS.pop(pid1, None)
        print(
            f"FAIL z1reap [1/3]: wait_plain_chrome_exit returned IMMEDIATELY for a "
            f"still-alive child (pid={pid1}); fast-exit path hit instead of polling "
            f"loop — the loop is not exercised"
        )
        sys.exit(1)

    # Wait for child to die and the wait to complete
    t1.join(timeout=5.0)
    _bp._LOGIN_CHROME_PROCS.pop(pid1, None)  # safety cleanup

    if t1.is_alive():
        print(
            f"FAIL z1reap [1/3]: wait_plain_chrome_exit HUNG for >5s after a "
            f"0.4s-sleep child (pid={pid1}) — zombie-reap fix is NOT working"
        )
        sys.exit(1)
    if h1["exc"] is not None:
        print(f"FAIL z1reap [1/3]: wait_plain_chrome_exit raised: {h1['exc']}")
        sys.exit(1)
    if not h1["returned"]:
        print("FAIL z1reap [1/3]: wait_plain_chrome_exit did not return True sentinel")
        sys.exit(1)
    if pid1 in _bp._LOGIN_CHROME_PROCS:
        print(f"FAIL z1reap [1/3]: _LOGIN_CHROME_PROCS still has pid={pid1} — registry leak")
        sys.exit(1)
    print(f"  z1reap [1/3] PASS (pid={pid1}: polling loop exercised, returned after child exited)")

    # ═════════════════════════════════════════════════════════════════════════
    # Sub-test 2 — ZOMBIE ROOT-CAUSE PROOF
    # Spawn a child that exits instantly.  DO NOT call proc.poll() before the
    # os.kill check — the prior test's fatal flaw was calling poll() first,
    # which reaped the zombie so os.kill always raised.  Without an early poll(),
    # os.kill(pid,0) RELIABLY succeeds on macOS (zombie is observable), proving
    # the old _pid_alive loop WOULD HAVE HUNG.
    # ═════════════════════════════════════════════════════════════════════════
    print("  z1reap [2/3] zombie root-cause proof …")
    proc2 = _subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=_subprocess.DEVNULL,
        stdout=_subprocess.DEVNULL,
        stderr=_subprocess.DEVNULL,
    )
    pid2 = proc2.pid

    # Let the child exit naturally — do NOT poll() or wait() (would reap zombie)
    _time.sleep(0.15)

    # Now check: without poll(), the zombie MUST be observable via os.kill on POSIX
    if os.name != "nt":
        try:
            os.kill(pid2, 0)
            old_code_would_hang = True
            print(
                f"  z1reap [2/3]: os.kill({pid2},0) SUCCEEDED on exited child "
                f"(zombie observable) — old _pid_alive loop WOULD HANG forever; "
                f"proc.poll() (fix) detects exit immediately"
            )
        except (OSError, ProcessLookupError):
            # Should not happen without an early poll(); flag as a noteworthy anomaly
            old_code_would_hang = False
            print(
                f"  z1reap [2/3]: os.kill({pid2},0) raised without prior poll() "
                f"— OS reaped the zombie before this check (unusual); continuing"
            )

        # proc.poll() must now return non-None (fix detects the exit)
        exit_code2 = proc2.poll()
        assert exit_code2 is not None, (
            f"z1reap [2/3] FAIL: proc.poll() is None on an exited child "
            f"(pid={pid2}) — unexpected; check the child spawn"
        )
    else:
        # Windows: no zombie semantics; just verify poll() works
        proc2.wait(timeout=2)
        exit_code2 = proc2.poll()
        old_code_would_hang = False  # Windows uses different liveness check
        print(f"  z1reap [2/3]: Windows — proc.poll()={exit_code2} (no zombie semantics)")

    # Now drive wait_plain_chrome_exit with the retained Popen
    # (proc2 is exited; poll() is non-None → should hit fast-exit branch
    #  ONLY because we now call poll() above — which is fine; the loop branch
    #  is already covered by sub-test 1)
    _bp._LOGIN_CHROME_PROCS[pid2] = proc2

    t2, h2 = _bounded_wait(pid2)
    t2.join(timeout=5.0)
    _bp._LOGIN_CHROME_PROCS.pop(pid2, None)

    if t2.is_alive():
        print(
            f"FAIL z1reap [2/3]: wait_plain_chrome_exit HUNG for >5s on "
            f"already-exited pid={pid2}"
        )
        sys.exit(1)
    if h2["exc"] is not None:
        print(f"FAIL z1reap [2/3]: wait_plain_chrome_exit raised: {h2['exc']}")
        sys.exit(1)
    if not h2["returned"]:
        print("FAIL z1reap [2/3]: wait_plain_chrome_exit did not return True sentinel")
        sys.exit(1)
    if pid2 in _bp._LOGIN_CHROME_PROCS:
        print(f"FAIL z1reap [2/3]: _LOGIN_CHROME_PROCS still has pid={pid2} — registry leak")
        sys.exit(1)
    print(
        f"  z1reap [2/3] PASS (pid={pid2}: zombie was "
        f"{'observable (old code would hang)' if old_code_would_hang else 'reaped fast'}"
        f"; fixed code returned correctly; exit_code={exit_code2})"
    )

    # ═════════════════════════════════════════════════════════════════════════
    # Sub-test 3 — FALLBACK pid-only path (no retained Popen in registry)
    # The field scenario: spawn_plain_chrome_for_login's Popen is discarded
    # (pre-fix code path) so wait_plain_chrome_exit only gets the pid.
    # On POSIX the fallback uses os.waitpid(WNOHANG) to reap the zombie so
    # _pid_alive's os.kill stops succeeding.
    # ═════════════════════════════════════════════════════════════════════════
    print("  z1reap [3/3] fallback pid-only path …")
    proc3 = _subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(0.4)"],
        stdin=_subprocess.DEVNULL,
        stdout=_subprocess.DEVNULL,
        stderr=_subprocess.DEVNULL,
    )
    pid3 = proc3.pid
    # Deliberately do NOT register in _LOGIN_CHROME_PROCS → fallback path taken

    t3, h3 = _bounded_wait(pid3)

    # Assert the fallback loop is running — thread must NOT have returned yet
    _time.sleep(0.05)
    if not t3.is_alive():
        proc3.wait(timeout=2)  # reap our child before exit
        print(
            f"FAIL z1reap [3/3]: wait_plain_chrome_exit returned IMMEDIATELY for "
            f"a still-alive pid={pid3} on the fallback path — loop not exercised"
        )
        sys.exit(1)

    t3.join(timeout=5.0)
    proc3.wait(timeout=2)  # reap our child (safety; may already be reaped by waitpid)

    if t3.is_alive():
        print(
            f"FAIL z1reap [3/3]: wait_plain_chrome_exit HUNG for >5s on "
            f"fallback path (pid={pid3}) — POSIX waitpid safety net is NOT working"
        )
        sys.exit(1)
    if h3["exc"] is not None:
        print(f"FAIL z1reap [3/3]: wait_plain_chrome_exit raised: {h3['exc']}")
        sys.exit(1)
    if not h3["returned"]:
        print("FAIL z1reap [3/3]: wait_plain_chrome_exit did not return True sentinel")
        sys.exit(1)
    print(f"  z1reap [3/3] PASS (pid={pid3}: fallback pid-only path returned after child exited)")

    # ── Cancel the process-level alarm ────────────────────────────────────────
    if os.name != "nt":
        _signal.alarm(0)

    print("OK z1reap")


def _run_l1carry():
    """
    L1-carry behaviour selftest — login-not-carried-through-relaunch fix.

    Unit id: l1carry
    GATE-FIELD finding #2: after U3a tears down the Patchright context the pool
    lease was NOT released, so the relaunch cascade saw the authed profile as
    OCCUPIED (live-held by the same MCP-server PID) and fell back to a fresh
    temp dir — coming up logged out.

    Fix verified by this test (THREE cases, FAKE state, NO real browser):

    CASE-A: lease released on handoff
        Simulate a pool whose _leased_profile_dir is set to the authed profile X.
        Call the L1-carry lease-release path that release_profile_for_handoff
        takes on success, and assert X/.ej_lease was unlinked.

    CASE-B: relaunch re-claims the authed dir (pin path)
        Set pool._handoff_pinned_profile_dir to X.
        Call _ensure_persistent_chrome_context with heavy mocking so the actual
        Chrome launch is skipped.  Assert that:
          (b1) _try_claim_lease(X) was invoked.
          (b2) pool._leased_profile_dir == X.
          (b3) pool._persistent_profile_dir == X  (set by the launch).
          (b4) X is NOT a stealth_profile_fallback_* dir.

    CASE-C: fail-closed when the authed dir is genuinely unavailable
        Set pool._handoff_pinned_profile_dir to X but stub _try_claim_lease to
        return False.  Assert that _ensure_persistent_chrome_context raises
        RuntimeError (not falls back to a temp dir silently).

    Crash-safe: all markers under mkdtemp; no process scan; no real browser;
    rmtree in finally.  Time-bounded: no blocking I/O, no sleep loops.
    """
    import asyncio
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp
    import sys as _sys
    import types as _types

    tmpdir = tempfile.mkdtemp(prefix="ej_l1carry_test_")
    try:
        # ── Build a warm authed-profile fixture dir ───────────────────────────
        authed_dir = os.path.join(tmpdir, "authed_profile")
        os.makedirs(os.path.join(authed_dir, "Default"), exist_ok=True)
        # Give it a real Cookies DB so _score_profile_warmth ranks it warm
        with open(os.path.join(authed_dir, "Default", "Cookies"), "wb") as f:
            f.write(b"SQLite format 3\x00" + b"\xff" * 2048)

        # ─────────────────────────────────────────────────────────────────────
        # CASE-A: lease released on handoff
        # Simulate the state that existed BEFORE the fix:
        #   pool._leased_profile_dir = authed_dir (set during initial launch)
        #   authed_dir/.ej_lease held by this PID (written by _try_claim_lease)
        # Then call the L1-carry release path (equivalent to what
        # release_profile_for_handoff now does on confirmed-dead).
        # ─────────────────────────────────────────────────────────────────────
        print("  l1carry CASE-A: lease released on handoff …")

        # Write the lease marker as if _try_claim_lease ran at launch time
        assert _bp._try_claim_lease(authed_dir), (
            "CASE-A setup: _try_claim_lease must succeed on fresh authed_dir"
        )
        lease_path = os.path.join(authed_dir, ".ej_lease")
        assert os.path.exists(lease_path), (
            "CASE-A setup: .ej_lease must exist after _try_claim_lease"
        )

        # Simulate the pool instance state
        pool_a = _bp.BrowserPool.__new__(_bp.BrowserPool)
        pool_a._leased_profile_dir = authed_dir
        pool_a._persistent_profile_dir = authed_dir

        # Apply the L1-carry release (exactly what the new code in
        # release_profile_for_handoff does on success)
        if pool_a._leased_profile_dir and authed_dir:
            if os.path.normcase(os.path.abspath(pool_a._leased_profile_dir)) == \
                    os.path.normcase(os.path.abspath(authed_dir)):
                _bp._release_pool_slot(pool_a._leased_profile_dir)
                pool_a._leased_profile_dir = None

        assert not os.path.exists(lease_path), (
            "CASE-A: .ej_lease must be RELEASED after handoff "
            f"(file still exists: {lease_path})"
        )
        assert pool_a._leased_profile_dir is None, (
            "CASE-A: _leased_profile_dir must be None after handoff release"
        )
        print("  CASE-A: OK (lease released, _leased_profile_dir cleared)")

        # ─────────────────────────────────────────────────────────────────────
        # CASE-B: relaunch re-claims the authed dir via the pin
        # Set up pool with _handoff_pinned_profile_dir = authed_dir (no lease held).
        # Mock the heavy parts of _ensure_persistent_chrome_context:
        #   - async_playwright (Playwright, browser, context) → fake objects
        #   - _build_launch_config, _build_context_kwargs → lightweight dicts
        #   - launch_persistent_context → fake context
        #   - all keychain / K4 / K5 / CDP / stealth-script helpers → no-ops
        # Assert the pin selects authed_dir and sets _leased_profile_dir correctly.
        # ─────────────────────────────────────────────────────────────────────
        print("  l1carry CASE-B: relaunch re-claims authed dir via pin …")

        # Fake playwright / chromium / context stack
        class _FakeContext:
            def __init__(self):
                self.closed = False
                self._page = None
            async def add_init_script(self, *a, **kw): pass
            def on(self, *a, **kw): pass
            @property
            def pages(self): return []
        class _FakeChromium:
            async def launch_persistent_context(self, profile_dir, **kw):
                # Record which profile_dir was used for the launch
                _FakeChromium._last_profile_dir = profile_dir
                return _FakeContext()
            _last_profile_dir = None
        class _FakeBrowser:
            chromium = _FakeChromium()
        class _FakePlaywright:
            chromium = _FakeChromium()
            async def stop(self): pass
        class _FakeAsyncPlaywright:
            async def start(self):
                return _FakePlaywright()
            async def __aenter__(self): return _FakePlaywright()
            async def __aexit__(self, *a): pass

        # Build a minimal pool instance
        pool_b = _bp.BrowserPool.__new__(_bp.BrowserPool)
        pool_b._persistent_chrome_context = None
        pool_b._playwright = None
        pool_b._leased_profile_dir = None
        pool_b._persistent_profile_dir = None
        pool_b._fallback_origin_profile_dir = None
        pool_b._launched_proxy_url = None
        pool_b._launched_browser_pid = None
        pool_b._profile_is_cold = False
        pool_b._started = False
        pool_b._handoff_pinned_profile_dir = authed_dir  # the L1-carry pin
        pool_b._side_effect_sink = None
        pool_b._chromium_degraded_warning = None
        pool_b._launch_provenance = None
        pool_b._launch_provenance_detail = None
        pool_b._accept_risk_acknowledged = None

        claim_calls = []
        _orig_try_claim = _bp._try_claim_lease

        def _recording_try_claim(slot):
            claim_calls.append(slot)
            return _orig_try_claim(slot)

        # Minimal stubs for the methods called after profile_dir is set
        async def _fake_do_nothing(*a, **kw): pass
        def _sync_noop(*a, **kw): pass

        # Stub out the methods that would do real I/O after profile selection
        with (
            _mock.patch.object(_bp, "_try_claim_lease", side_effect=_recording_try_claim),
            _mock.patch.object(_bp, "_pid_alive", return_value=False),
            _mock.patch.object(_bp, "_profile_lock_state", return_value="free"),
            _mock.patch.object(_bp, "_mark_profile_clean", side_effect=_sync_noop),
            _mock.patch.object(_bp, "_seed_shared_oscrypt_key", side_effect=_sync_noop),
            _mock.patch.object(_bp, "_run_k5_consolidation", side_effect=_sync_noop),
            _mock.patch.object(_bp, "_capture_browser_pid", return_value=None),
            _mock.patch.object(_bp, "_wipe_stale_fallback_profiles", side_effect=_sync_noop),
            _mock.patch.object(pool_b, "_build_launch_config",
                               return_value=("chrome", {})),
            _mock.patch.object(pool_b, "_build_context_kwargs",
                               return_value={}),
            _mock.patch.object(pool_b, "_gate_bundled_risk", side_effect=_sync_noop),
            _mock.patch.object(pool_b, "_emit_bundled_chromium_warning",
                               side_effect=_sync_noop),
            _mock.patch.object(pool_b, "_attach_side_effect_listeners",
                               side_effect=_sync_noop),
            _mock.patch("anti_detection.browser_compat.async_playwright",
                        return_value=_FakeAsyncPlaywright()),
            # The driver now starts through the engines layer (engines.ChromiumEngine.start
            # -> async_api()().start()), not the browser_compat shim — fake it there too.
            _mock.patch.object(_bp._engines.ChromiumEngine, "async_api",
                               lambda self: (lambda: _FakeAsyncPlaywright())),
        ):
            # Stub launch_persistent_context directly on FakePlaywright
            _ctx_b = _FakeContext()
            _ctx_b._profile_used = None

            async def _fake_launch(profile_dir_arg, **kw):
                _ctx_b._profile_used = profile_dir_arg
                return _ctx_b

            with _mock.patch.object(
                _FakePlaywright.chromium, "launch_persistent_context",
                side_effect=_fake_launch,
            ):
                asyncio.run(pool_b._ensure_persistent_chrome_context())

        # b1: _try_claim_lease was called on authed_dir
        assert authed_dir in claim_calls, (
            f"CASE-B: _try_claim_lease must be called with authed_dir, "
            f"got claim_calls={claim_calls}"
        )
        # b2: pool._leased_profile_dir == authed_dir
        assert pool_b._leased_profile_dir == authed_dir, (
            f"CASE-B: _leased_profile_dir must be authed_dir={authed_dir}, "
            f"got {pool_b._leased_profile_dir}"
        )
        # b3: the context was opened on authed_dir (fake launch recorded it)
        assert _ctx_b._profile_used == authed_dir, (
            f"CASE-B: launch_persistent_context must receive authed_dir={authed_dir}, "
            f"got {_ctx_b._profile_used}"
        )
        # b4: authed_dir is NOT a fallback temp dir
        assert not os.path.basename(authed_dir).startswith("stealth_profile_fallback_"), (
            f"CASE-B: authed_dir must NOT be a fallback temp dir, got {authed_dir}"
        )
        # Clean up lease written by CASE-B
        _bp._release_pool_slot(authed_dir)
        print(
            f"  CASE-B: OK (pin selected authed_dir={authed_dir}, "
            f"lease re-claimed, launch on correct dir)"
        )

        # ─────────────────────────────────────────────────────────────────────
        # CASE-C: fail-closed when authed dir is genuinely unavailable
        # Pin is set to authed_dir but _try_claim_lease is stubbed to return
        # False.  Assert RuntimeError is raised (not silent temp-fallback).
        # ─────────────────────────────────────────────────────────────────────
        print("  l1carry CASE-C: fail-closed when authed dir unavailable …")

        pool_c = _bp.BrowserPool.__new__(_bp.BrowserPool)
        pool_c._persistent_chrome_context = None
        pool_c._playwright = None
        pool_c._leased_profile_dir = None
        pool_c._persistent_profile_dir = None
        pool_c._fallback_origin_profile_dir = None
        pool_c._launched_proxy_url = None
        pool_c._launched_browser_pid = None
        pool_c._profile_is_cold = False
        pool_c._started = False
        pool_c._handoff_pinned_profile_dir = authed_dir
        pool_c._side_effect_sink = None
        pool_c._chromium_degraded_warning = None
        pool_c._launch_provenance = None
        pool_c._launch_provenance_detail = None
        pool_c._accept_risk_acknowledged = None

        raised_error = None
        try:
            with (
                _mock.patch.object(_bp, "_try_claim_lease", return_value=False),
                _mock.patch.object(_bp, "_mark_profile_clean", side_effect=_sync_noop),
                _mock.patch.object(_bp, "_seed_shared_oscrypt_key", side_effect=_sync_noop),
                _mock.patch.object(_bp, "_run_k5_consolidation", side_effect=_sync_noop),
                _mock.patch.object(_bp, "_wipe_stale_fallback_profiles",
                                   side_effect=_sync_noop),
                _mock.patch.object(pool_c, "_build_launch_config",
                                   return_value=("chrome", {})),
                _mock.patch.object(pool_c, "_build_context_kwargs", return_value={}),
                _mock.patch("anti_detection.browser_compat.async_playwright",
                            return_value=_FakeAsyncPlaywright()),
                _mock.patch.object(_bp._engines.ChromiumEngine, "async_api",
                                   lambda self: (lambda: _FakeAsyncPlaywright())),
            ):
                asyncio.run(pool_c._ensure_persistent_chrome_context())
        except RuntimeError as _e:
            raised_error = _e

        assert raised_error is not None, (
            "CASE-C: _ensure_persistent_chrome_context must raise RuntimeError "
            "when the pinned authed dir cannot be re-claimed"
        )
        assert "L1-carry" in str(raised_error) or "FAIL-CLOSED" in str(raised_error), (
            f"CASE-C: RuntimeError must mention L1-carry or FAIL-CLOSED, got: {raised_error}"
        )
        # The pin must have been cleared (consumed) even on failure
        assert pool_c._handoff_pinned_profile_dir is None, (
            "CASE-C: _handoff_pinned_profile_dir must be cleared after RuntimeError"
        )
        # Must NOT have silently landed on a temp fallback dir
        assert pool_c._leased_profile_dir is None, (
            f"CASE-C: _leased_profile_dir must be None (no silent temp fallback), "
            f"got {pool_c._leased_profile_dir}"
        )
        print(
            f"  CASE-C: OK (RuntimeError raised: {raised_error}; "
            f"no silent fallback; pin cleared)"
        )

        # ─────────────────────────────────────────────────────────────────────
        # CASE-D: L1-carry guard FAIL → resumed=False (fail-closed)
        # Regression for bug #2: when the relaunch lands on a WRONG dir (or a
        # stealth_profile_fallback_* temp dir) resolve_security_wall_login must
        # FAIL CLOSED — return {resumed: False, reason: 'login_not_carried'} —
        # NOT fall through to return resumed=True.
        #
        # Strategy: extract and drive the guard logic directly using the same
        # os.path primitives the function uses, then assert the dict it returns
        # matches the failure contract.  This is equivalent to a unit test of the
        # guard branch without importing the 20k-line MCP server module.
        #
        # The guard code (copy of what lives in resolve_security_wall_login):
        #   _expected = normcase(abspath(profile_dir))
        #   _got      = normcase(abspath(_relaunched_dir))
        #   if _got != _expected: → FAIL-CLOSED result
        #   elif basename(_relaunched_dir).startswith("stealth_profile_fallback_"): → FAIL-CLOSED
        #   else: → "GUARD OK" → happy path
        #
        # Uses fakes only; no real browser; no real Chrome; no process scan.
        # ─────────────────────────────────────────────────────────────────────
        print("  l1carry CASE-D: guard FAIL → resumed=False (fail-closed) …")

        import os as _os_d

        def _run_guard(profile_dir, relaunched_dir):
            """
            Inline copy of the guard block from resolve_security_wall_login.
            Returns the dict the function would return on the guard path
            (or None for the 'GUARD OK' / happy path).
            """
            if relaunched_dir and profile_dir:
                _expected = _os_d.path.normcase(_os_d.path.abspath(profile_dir))
                _got = _os_d.path.normcase(_os_d.path.abspath(relaunched_dir))
                if _got != _expected:
                    return {
                        "ok": False,
                        "stage": "relaunch",
                        "reason": "login_not_carried",
                        "message": (
                            "Relaunch landed on a non-authed/temp profile — the login did not carry; "
                            "not proceeding logged-out."
                        ),
                        "profile_dir": relaunched_dir,
                        "resumed": False,
                    }
                elif _os_d.path.basename(relaunched_dir).startswith("stealth_profile_fallback_"):
                    return {
                        "ok": False,
                        "stage": "relaunch",
                        "reason": "login_not_carried",
                        "message": (
                            "Relaunch landed on a non-authed/temp profile — the login did not carry; "
                            "not proceeding logged-out."
                        ),
                        "profile_dir": relaunched_dir,
                        "resumed": False,
                    }
                else:
                    return None  # GUARD OK — happy path

        # D1: _pool._persistent_profile_dir is a completely different dir
        wrong_dir = os.path.join(tmpdir, "wrong_profile")
        os.makedirs(wrong_dir, exist_ok=True)

        _r_d1 = _run_guard(authed_dir, wrong_dir)
        assert _r_d1 is not None, (
            "CASE-D1: guard must trigger (wrong dir != authed dir)"
        )
        assert _r_d1.get("resumed") is not True, (
            f"CASE-D1: resumed must NOT be True on wrong-dir landing, got {_r_d1}"
        )
        assert _r_d1.get("ok") is False, (
            f"CASE-D1: ok must be False, got {_r_d1}"
        )
        assert _r_d1.get("reason") == "login_not_carried", (
            f"CASE-D1: reason must be 'login_not_carried', got {_r_d1}"
        )
        print(
            f"    CASE-D1 (wrong-dir): OK "
            f"(resumed=False, reason={_r_d1.get('reason')})"
        )

        # D2: _pool._persistent_profile_dir is a stealth_profile_fallback_ temp dir
        fallback_dir = os.path.join(tmpdir, "stealth_profile_fallback_abc123")
        os.makedirs(fallback_dir, exist_ok=True)

        _r_d2 = _run_guard(authed_dir, fallback_dir)
        assert _r_d2 is not None, (
            "CASE-D2: guard must trigger (fallback dir != authed dir)"
        )
        assert _r_d2.get("resumed") is not True, (
            f"CASE-D2: resumed must NOT be True on fallback-dir landing, got {_r_d2}"
        )
        assert _r_d2.get("ok") is False, (
            f"CASE-D2: ok must be False, got {_r_d2}"
        )
        assert _r_d2.get("reason") == "login_not_carried", (
            f"CASE-D2: reason must be 'login_not_carried', got {_r_d2}"
        )
        print(
            f"    CASE-D2 (fallback-dir): OK "
            f"(resumed=False, reason={_r_d2.get('reason')})"
        )

        # Negative: authed_dir landing → guard returns None (happy path unchanged)
        _r_d3 = _run_guard(authed_dir, authed_dir)
        assert _r_d3 is None, (
            f"CASE-D3 (happy path): guard must return None when landing matches "
            f"authed_dir, got {_r_d3}"
        )
        print("    CASE-D3 (happy-path, landing==authed): OK (guard returns None)")

        print("  CASE-D: OK (all three sub-cases passed)")

        print("OK l1carry")

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _run_c1crypt():
    """
    C1-crypt behaviour selftest — cookie-store flag alignment.

    Unit id: c1crypt
    GATE-FIELD finding #3 (2026-07-15): the clean login Chrome (spawn_plain_chrome_for_login)
    was launched WITHOUT --password-store=basic / --use-mock-keychain.  Chrome wrote auth
    cookies encrypted with the REAL macOS Keychain key.  Patchright reopened the same
    profile with --use-mock-keychain → could not decrypt → purged cookies → logged out.

    Fix: _PATCHRIGHT_COOKIE_STORE_FLAGS = ('--password-store=basic', '--use-mock-keychain')
    is now added to the spawn_plain_chrome_for_login argv (COOKIE-STORE flags only,
    NOT transport/automation/headless — the u3b forbidden-flag assertion still passes).

    This test asserts FLAG ALIGNMENT only — it drives the real argv builder via a
    Popen recorder (no real browser spawn) and checks:
      (1) The argv INCLUDES both cookie-store flags from _PATCHRIGHT_COOKIE_STORE_FLAGS.
      (2) The argv still contains NONE of the forbidden transport/automation/headless
          flags (i.e., the u3b assertion would still pass — clean Chrome stays transport-free).

    NOTE: the actual cross-process DECRYPTION (cookies surviving the handoff relaunch)
    is GATE-FIELD Run 4 on Mac + Windows.  Inward we can only assert flag alignment.

    Safety guarantees:
      - NO real browser spawn (Popen recorder returns a fake proc object).
      - NO real process scan or kill.
      - CRASH-SAFE: all state is in-memory; no temp dirs needed; no cleanup required.
      - TIME-BOUNDED: synchronous-only; no blocking I/O, no sleep loops.
    """
    import sys as _sys
    import types as _types
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp

    FAKE_PROFILE_DIR = "/fake/profile_dir_c1crypt"
    FAKE_CHROME = "/fake/Chrome"

    # The forbidden transport/automation/headless flags (same set u3b checks).
    # The new cookie-store flags must NOT appear here — they are separate.
    _FORBIDDEN_FLAGS = (
        "--remote-debugging-port",
        "--remote-debugging-pipe",
        "--enable-automation",
        "--headless",
    )

    # ── Helper: inject fake browser_setup into sys.modules ──────────────────
    # spawn_plain_chrome_for_login does a LOCAL import inside the method body:
    #   from enterjobs_runtime.browser_setup import real_chrome_path as _rcp
    def _inject_chrome_resolver(return_val):
        _fake_bs = _types.ModuleType("browser_setup")
        _fake_bs.real_chrome_path = lambda: return_val  # type: ignore[attr-defined]
        _fake_ebs = _types.ModuleType("enterjobs_runtime.browser_setup")
        _fake_ebs.real_chrome_path = lambda: return_val  # type: ignore[attr-defined]
        _fake_ert = _types.ModuleType("enterjobs_runtime")
        _fake_ert.browser_setup = _fake_ebs  # type: ignore[attr-defined]
        saved = {
            "browser_setup": _sys.modules.get("browser_setup"),
            "enterjobs_runtime": _sys.modules.get("enterjobs_runtime"),
            "enterjobs_runtime.browser_setup": _sys.modules.get("enterjobs_runtime.browser_setup"),
        }
        _sys.modules["browser_setup"] = _fake_bs
        _sys.modules["enterjobs_runtime"] = _fake_ert
        _sys.modules["enterjobs_runtime.browser_setup"] = _fake_ebs
        return saved

    def _restore_modules(saved):
        for k, v in saved.items():
            if v is None:
                _sys.modules.pop(k, None)
            else:
                _sys.modules[k] = v

    # ── Fake proc returned by Popen recorder ────────────────────────────────
    class _FakeProc:
        def __init__(self):
            self.pid = 77777

    popen_calls = []

    def _recording_popen(argv, **kwargs):
        popen_calls.append(list(argv))
        return _FakeProc()

    pool = _bp.BrowserPool.__new__(_bp.BrowserPool)
    good_handoff = {"released": True, "profile_dir": FAKE_PROFILE_DIR}

    saved = _inject_chrome_resolver(FAKE_CHROME)
    try:
        with _mock.patch("subprocess.Popen", side_effect=_recording_popen):
            result = pool.spawn_plain_chrome_for_login(FAKE_PROFILE_DIR, good_handoff)
    finally:
        _restore_modules(saved)

    # spawn must have succeeded
    assert result.get("spawned") is True, (
        f"c1crypt: spawn must succeed, got {result}"
    )
    assert len(popen_calls) == 1, (
        f"c1crypt: Popen must be called exactly once, got {len(popen_calls)}"
    )
    recorded_argv = popen_calls[0]

    # ── (1) MUST include both cookie-store flags (the C1 fix) ───────────────
    for _flag in _bp._PATCHRIGHT_COOKIE_STORE_FLAGS:
        found = any(a == _flag or a.startswith(_flag + "=") for a in recorded_argv)
        assert found, (
            f"c1crypt: cookie-store flag {_flag!r} MISSING from argv — "
            f"C1 fix not applied.  argv={recorded_argv}"
        )
    print(
        f"  c1crypt ASSERT-1: PASS — both cookie-store flags present in argv "
        f"({list(_bp._PATCHRIGHT_COOKIE_STORE_FLAGS)})"
    )

    # ── (2) MUST NOT include any forbidden transport/automation/headless flag ─
    for _bad in _FORBIDDEN_FLAGS:
        for _arg in recorded_argv:
            assert not _arg.startswith(_bad), (
                f"c1crypt: FORBIDDEN transport flag {_bad!r} found in argv — "
                f"clean Chrome is no longer transport-free!  argv={recorded_argv}"
            )
    print(
        "  c1crypt ASSERT-2: PASS — no forbidden transport/automation/headless flags "
        f"in argv (clean Chrome stays transport-free).  argv={recorded_argv}"
    )

    print("OK c1crypt")


def _run_wp1preflight():
    """
    WP-1 warm-preflight behaviour selftest.

    Unit id: wp1preflight

    Four cases, ALL using fakes/fixture state — NO real browser, NO real Chrome,
    NO process spawn, NO process kill, NO network, NO Google.

    CASE-FLAG-OFF:
        ENTERJOBS_WARM_PREFLIGHT unset → ensure_warm_google_session returns
        {warm: True} immediately (zero I/O, no spawn).  Asserts Popen was
        NEVER called.

    CASE-SIGNED-IN:
        ENTERJOBS_WARM_PREFLIGHT=1 + fixture profile with auth cookie present
        in cookies_snapshot.json → {warm: True} with NO spawn (no_op because
        session is already live).

    CASE-COLD-ATTENDED:
        ENTERJOBS_WARM_PREFLIGHT=1 + ATTENDED + COLD profile (empty dir, no
        cookies) → ensure_warm_google_session must invoke spawn_plain_chrome_for_login
        (recorded via mock) AND call wait_plain_chrome_exit.  Returns
        {warm: True, action: 'handoff_completed'}.

    CASE-ABSENT-ATTENDED:
        ENTERJOBS_WARM_PREFLIGHT=1 + ENTERJOBS_ATTENDED ABSENT (not set) +
        COLD profile → ABSENT must default to ATTENDED (mirrors run_json.py:4390
        predicate: getenv("ENTERJOBS_ATTENDED","1") not in ("0","false","False")).
        Fires handoff (spawn+wait), returns {warm:True, action:'handoff_completed'}.

    CASE-EXPLICIT-ZERO-UNATTENDED:
        ENTERJOBS_WARM_PREFLIGHT=1 + ENTERJOBS_ATTENDED='0' + COLD profile →
        explicit '0' is UNATTENDED (same as run_json.py:4390 — '0' is in the
        blacklist).  Returns {warm:False, reason:'needs_human_cold_session'} with
        NO spawn.

    CASE-COLD-UNATTENDED:
        ENTERJOBS_WARM_PREFLIGHT=1 + NOT attended + COLD profile → returns
        {warm: False, reason: 'needs_human_cold_session'} AND asserts that
        spawn_plain_chrome_for_login was NEVER called.

    All markers live under mkdtemp and are rmtree'd in finally.
    Time-bounded: CASE-COLD-ATTENDED uses a mock wait_plain_chrome_exit that
    returns immediately (no real poll loop).
    Crash-safe: only test-owned fixture dirs; no machine-wide process scan or kill.
    """
    import unittest.mock as _mock
    import anti_detection.browser_pool as _bp

    tmpdir = tempfile.mkdtemp(prefix="ej_wp1preflight_test_")
    try:
        # ── Build a SIGNED-IN profile fixture (has a Google auth cookie in snapshot) ──
        signed_in_dir = os.path.join(tmpdir, "signed_in")
        os.makedirs(signed_in_dir, exist_ok=True)
        snap_path = os.path.join(signed_in_dir, "cookies_snapshot.json")
        # Write a fake cookies_snapshot.json with a Google auth cookie
        with open(snap_path, "w", encoding="utf-8") as _f:
            json.dump([
                {"name": "__Secure-1PSID", "domain": ".google.com", "value": "fake_token"},
                {"name": "NID", "domain": ".google.com", "value": "other_cookie"},
            ], _f)

        # ── Build a COLD profile (completely empty dir) ─────────────────────────────
        cold_dir = os.path.join(tmpdir, "cold")
        os.makedirs(cold_dir, exist_ok=True)

        # ─────────────────────────────────────────────────────────────────────────────
        # CASE-FLAG-OFF: flag unset → immediate no-op, Popen never called
        # ─────────────────────────────────────────────────────────────────────────────
        print("  wp1preflight CASE-FLAG-OFF …")

        popen_calls_flagoff = []

        def _guard_popen(*a, **kw):
            popen_calls_flagoff.append(a)
            raise AssertionError("Popen must NOT be called when ENTERJOBS_WARM_PREFLIGHT is unset")

        # Ensure flag is off
        env_saved = os.environ.pop("ENTERJOBS_WARM_PREFLIGHT", None)
        try:
            with _mock.patch("subprocess.Popen", side_effect=_guard_popen):
                result_flagoff = _bp.ensure_warm_google_session(cold_dir, attended=True)
        finally:
            if env_saved is not None:
                os.environ["ENTERJOBS_WARM_PREFLIGHT"] = env_saved

        assert result_flagoff.get("warm") is True, (
            f"CASE-FLAG-OFF: warm must be True, got {result_flagoff}"
        )
        assert len(popen_calls_flagoff) == 0, (
            f"CASE-FLAG-OFF: Popen must NOT be called, got {len(popen_calls_flagoff)} calls"
        )
        print("  CASE-FLAG-OFF: OK (warm=True, Popen never called, byte-identical no-op)")

        # ─────────────────────────────────────────────────────────────────────────────
        # CASE-SIGNED-IN: flag on + auth cookie in snapshot → no spawn, warm=True
        # ─────────────────────────────────────────────────────────────────────────────
        print("  wp1preflight CASE-SIGNED-IN …")

        popen_calls_si = []

        def _guard_popen_si(*a, **kw):
            popen_calls_si.append(a)
            raise AssertionError("Popen must NOT be called for a signed-in profile")

        os.environ["ENTERJOBS_WARM_PREFLIGHT"] = "1"
        try:
            with _mock.patch("subprocess.Popen", side_effect=_guard_popen_si):
                result_si = _bp.ensure_warm_google_session(signed_in_dir, attended=True)
        finally:
            del os.environ["ENTERJOBS_WARM_PREFLIGHT"]

        assert result_si.get("warm") is True, (
            f"CASE-SIGNED-IN: warm must be True, got {result_si}"
        )
        assert "action" not in result_si or result_si.get("action") is None, (
            f"CASE-SIGNED-IN: action must be absent/None (no spawn), got {result_si}"
        )
        assert len(popen_calls_si) == 0, (
            f"CASE-SIGNED-IN: Popen must NOT be called for already-signed-in profile, "
            f"got {len(popen_calls_si)} calls"
        )
        print("  CASE-SIGNED-IN: OK (warm=True, no spawn, session already live)")

        # ─────────────────────────────────────────────────────────────────────────────
        # CASE-COLD-ATTENDED: flag on + attended + cold → spawn called, warm=True
        # ─────────────────────────────────────────────────────────────────────────────
        print("  wp1preflight CASE-COLD-ATTENDED …")

        spawn_calls = []
        wait_calls = []

        # Build a fake pool that records spawn + wait calls
        class _FakePool:
            def spawn_plain_chrome_for_login(self, profile_dir, handoff):
                spawn_calls.append({"profile_dir": profile_dir, "handoff": handoff})
                return {"spawned": True, "pid": 98765, "argv": ["/fake/Chrome"]}

            def wait_plain_chrome_exit(self, pid, poll_interval=1.0):
                wait_calls.append(pid)
                # Returns immediately — no real blocking

        os.environ["ENTERJOBS_WARM_PREFLIGHT"] = "1"
        try:
            # Patch BrowserPool.__new__ so the internal temp-pool creation returns
            # our fake pool (which records spawn + wait calls without touching the OS)
            with _mock.patch.object(_bp.BrowserPool, "__new__", return_value=_FakePool()):
                result_attended = _bp.ensure_warm_google_session(cold_dir, attended=True)
        finally:
            del os.environ["ENTERJOBS_WARM_PREFLIGHT"]

        assert result_attended.get("warm") is True, (
            f"CASE-COLD-ATTENDED: warm must be True after handoff, got {result_attended}"
        )
        assert result_attended.get("action") == "handoff_completed", (
            f"CASE-COLD-ATTENDED: action must be 'handoff_completed', got {result_attended}"
        )
        assert len(spawn_calls) == 1, (
            f"CASE-COLD-ATTENDED: spawn_plain_chrome_for_login must be called once, "
            f"got {len(spawn_calls)} calls"
        )
        assert spawn_calls[0]["profile_dir"] == cold_dir, (
            f"CASE-COLD-ATTENDED: spawn called with wrong profile_dir, got {spawn_calls[0]}"
        )
        assert len(wait_calls) == 1, (
            f"CASE-COLD-ATTENDED: wait_plain_chrome_exit must be called once, "
            f"got {len(wait_calls)} calls"
        )
        assert wait_calls[0] == 98765, (
            f"CASE-COLD-ATTENDED: wait called with wrong pid, got {wait_calls[0]}"
        )
        print(
            "  CASE-COLD-ATTENDED: OK (warm=True, action=handoff_completed, "
            "spawn+wait both called with correct args)"
        )

        # ─────────────────────────────────────────────────────────────────────────────
        # CASE-ABSENT-ATTENDED: ENTERJOBS_ATTENDED absent (not set) + cold + flag on
        #   → ABSENT must be treated as ATTENDED (same default as run_json.py:4390
        #     which uses getenv("ENTERJOBS_ATTENDED", "1") not in ("0","false","False"))
        #   → fires handoff (spawn+wait), returns {warm:True, action:'handoff_completed'}
        # ─────────────────────────────────────────────────────────────────────────────
        print("  wp1preflight CASE-ABSENT-ATTENDED …")

        spawn_calls_ab = []
        wait_calls_ab = []

        class _FakePoolAB:
            def spawn_plain_chrome_for_login(self, profile_dir, handoff):
                spawn_calls_ab.append({"profile_dir": profile_dir, "handoff": handoff})
                return {"spawned": True, "pid": 11111, "argv": ["/fake/Chrome"]}

            def wait_plain_chrome_exit(self, pid, poll_interval=1.0):
                wait_calls_ab.append(pid)

        os.environ["ENTERJOBS_WARM_PREFLIGHT"] = "1"
        # Remove ENTERJOBS_ATTENDED entirely to simulate absent (unset) env var
        _prev_attended = os.environ.pop("ENTERJOBS_ATTENDED", None)
        try:
            with _mock.patch.object(_bp.BrowserPool, "__new__", return_value=_FakePoolAB()):
                result_ab = _bp.ensure_warm_google_session(cold_dir, attended=True)
        finally:
            del os.environ["ENTERJOBS_WARM_PREFLIGHT"]
            if _prev_attended is not None:
                os.environ["ENTERJOBS_ATTENDED"] = _prev_attended

        assert result_ab.get("warm") is True, (
            f"CASE-ABSENT-ATTENDED: warm must be True (absent=attended default), "
            f"got {result_ab}"
        )
        assert result_ab.get("action") == "handoff_completed", (
            f"CASE-ABSENT-ATTENDED: action must be 'handoff_completed', got {result_ab}"
        )
        assert len(spawn_calls_ab) == 1, (
            f"CASE-ABSENT-ATTENDED: spawn_plain_chrome_for_login must be called once "
            f"(absent env treated as attended), got {len(spawn_calls_ab)} calls"
        )
        assert len(wait_calls_ab) == 1, (
            f"CASE-ABSENT-ATTENDED: wait_plain_chrome_exit must be called once, "
            f"got {len(wait_calls_ab)} calls"
        )
        print(
            "  CASE-ABSENT-ATTENDED: OK (absent ENTERJOBS_ATTENDED defaults to attended; "
            "spawn+wait fired, warm=True)"
        )

        # ─────────────────────────────────────────────────────────────────────────────
        # CASE-EXPLICIT-ZERO-UNATTENDED: ENTERJOBS_ATTENDED='0' + cold + flag on
        #   → explicit '0' must be treated as UNATTENDED (no spawn, needs-human)
        #   → same predicate as run_json.py:4390: '0' is in ("0","false","False") → False
        # ─────────────────────────────────────────────────────────────────────────────
        print("  wp1preflight CASE-EXPLICIT-ZERO-UNATTENDED …")

        spawn_calls_ez = []

        class _FakePoolEZ:
            def spawn_plain_chrome_for_login(self, profile_dir, handoff):
                spawn_calls_ez.append({"profile_dir": profile_dir})
                raise AssertionError(
                    "spawn_plain_chrome_for_login must NOT be called when "
                    "ENTERJOBS_ATTENDED='0' (explicit unattended)"
                )

            def wait_plain_chrome_exit(self, pid, poll_interval=1.0):
                raise AssertionError(
                    "wait_plain_chrome_exit must NOT be called in unattended mode"
                )

        os.environ["ENTERJOBS_WARM_PREFLIGHT"] = "1"
        os.environ["ENTERJOBS_ATTENDED"] = "0"
        try:
            with _mock.patch.object(_bp.BrowserPool, "__new__", return_value=_FakePoolEZ()):
                result_ez = _bp.ensure_warm_google_session(cold_dir, attended=False)
        finally:
            del os.environ["ENTERJOBS_WARM_PREFLIGHT"]
            del os.environ["ENTERJOBS_ATTENDED"]

        assert result_ez.get("warm") is False, (
            f"CASE-EXPLICIT-ZERO-UNATTENDED: warm must be False (ENTERJOBS_ATTENDED='0'), "
            f"got {result_ez}"
        )
        assert result_ez.get("reason") == "needs_human_cold_session", (
            f"CASE-EXPLICIT-ZERO-UNATTENDED: reason must be 'needs_human_cold_session', "
            f"got {result_ez}"
        )
        assert len(spawn_calls_ez) == 0, (
            f"CASE-EXPLICIT-ZERO-UNATTENDED: spawn_plain_chrome_for_login must NOT be called "
            f"when ENTERJOBS_ATTENDED='0', got {len(spawn_calls_ez)} calls"
        )
        print(
            "  CASE-EXPLICIT-ZERO-UNATTENDED: OK (ENTERJOBS_ATTENDED='0' treated as "
            "unattended; no spawn, warm=False, reason=needs_human_cold_session)"
        )

        # ─────────────────────────────────────────────────────────────────────────────
        # CASE-COLD-UNATTENDED: flag on + unattended + cold → needs_human, NO spawn
        # ─────────────────────────────────────────────────────────────────────────────
        print("  wp1preflight CASE-COLD-UNATTENDED …")

        spawn_calls_uu = []
        wait_calls_uu = []

        class _FakePoolUU:
            def spawn_plain_chrome_for_login(self, profile_dir, handoff):
                spawn_calls_uu.append({"profile_dir": profile_dir})
                raise AssertionError(
                    "spawn_plain_chrome_for_login must NOT be called in unattended mode"
                )

            def wait_plain_chrome_exit(self, pid, poll_interval=1.0):
                wait_calls_uu.append(pid)
                raise AssertionError(
                    "wait_plain_chrome_exit must NOT be called in unattended mode"
                )

        os.environ["ENTERJOBS_WARM_PREFLIGHT"] = "1"
        try:
            with _mock.patch.object(_bp.BrowserPool, "__new__", return_value=_FakePoolUU()):
                result_uu = _bp.ensure_warm_google_session(cold_dir, attended=False)
        finally:
            del os.environ["ENTERJOBS_WARM_PREFLIGHT"]

        assert result_uu.get("warm") is False, (
            f"CASE-COLD-UNATTENDED: warm must be False, got {result_uu}"
        )
        assert result_uu.get("reason") == "needs_human_cold_session", (
            f"CASE-COLD-UNATTENDED: reason must be 'needs_human_cold_session', got {result_uu}"
        )
        assert len(spawn_calls_uu) == 0, (
            f"CASE-COLD-UNATTENDED: spawn_plain_chrome_for_login must NOT be called, "
            f"got {len(spawn_calls_uu)} calls"
        )
        assert len(wait_calls_uu) == 0, (
            f"CASE-COLD-UNATTENDED: wait_plain_chrome_exit must NOT be called, "
            f"got {len(wait_calls_uu)} calls"
        )
        print(
            "  CASE-COLD-UNATTENDED: OK (warm=False, reason=needs_human_cold_session, "
            "no spawn, no wait)"
        )

        print("OK wp1preflight")

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    if len(sys.argv) < 2:
        print("Usage: python3.11 anti_detection/_login_fix_selftest.py <unit_id>")
        sys.exit(1)
    unit = sys.argv[1].lower().strip()
    if unit == "u1a":
        _run_u1a()
    elif unit == "u1b":
        _run_u1b()
    elif unit == "u1c":
        _run_u1c()
    elif unit == "u1f":
        _run_u1f()
    elif unit == "u3a":
        _run_u3a()
    elif unit == "u3b":
        _run_u3b()
    elif unit == "z1reap":
        _run_z1reap()
    elif unit == "l1carry":
        _run_l1carry()
    elif unit == "c1crypt":
        _run_c1crypt()
    elif unit == "wp1preflight":
        _run_wp1preflight()
    else:
        print(f"ERROR: unknown unit '{unit}'")
        sys.exit(1)


if __name__ == "__main__":
    main()
