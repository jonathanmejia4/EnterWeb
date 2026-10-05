#!/usr/bin/env python3.11
"""Headless self-test for UNIT K1 + K2 — login_data_store.py + stealth_browser._snapshot_login_data.

Uses in-memory / tmpfile sqlite fixtures only; no real Chrome profiles are
touched; no Playwright/MCP/psutil imports required.

Cases (all must PASS; exits non-zero on any FAIL):
  a  union_merge deduplicates by (origin_url, username_value) and newest
     date_last_used wins on conflict
  b  a second identical union_merge is a no-op (idempotent — row count and
     content unchanged)
  c  backup_login_data creates a timestamped .bak file before an
     import_into_profile overwrite; the bak file exists with the right content
  d  provenance_ok('real') == True  AND  provenance_ok('bundled') == False
  e  source_lock_ok('dead') == True, source_lock_ok('live') == False,
     source_lock_ok('unknown') == False
  f  consolidate_profiles over 3 fixture profiles yields the full union and a
     second run is a no-op (idempotent)
  g  (K2) _snapshot_login_data is defined in stealth_browser.py AND is invoked
     adjacent to _snapshot_cookies_to_disk in the close_browser / restart_browser
     seams AND the provenance gate ('real') + source_lock_ok are present in the
     source text.  Also: fixture-source union into fixture shared db succeeds and
     the shared db contains the expected row.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile

# Make ``mcp_server`` importable whether run from job-search/ or from repo root.
_HERE = os.path.dirname(os.path.abspath(__file__))
_JOBSEARCH = os.path.dirname(_HERE)
for _p in (_JOBSEARCH, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import mcp_server.login_data_store as lds  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def _record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── Fixture helpers ────────────────────────────────────────────────────────────

_CREATE_LOGINS = """
CREATE TABLE IF NOT EXISTS logins (
    origin_url          TEXT NOT NULL,
    action_url          TEXT,
    username_element    TEXT,
    username_value      TEXT NOT NULL,
    password_element    TEXT,
    password_value      BLOB,
    submit_element      TEXT,
    signon_realm        TEXT,
    date_created        INTEGER,
    blacklisted_by_user INTEGER,
    scheme              INTEGER,
    password_type       INTEGER,
    times_used          INTEGER DEFAULT 0,
    form_data           BLOB,
    date_synced         INTEGER,
    display_name        TEXT,
    icon_url            TEXT,
    federation_url      TEXT,
    skip_zero_click     INTEGER DEFAULT 0,
    generation_upload_status INTEGER DEFAULT 0,
    possible_username_pairs BLOB,
    date_last_used      INTEGER DEFAULT 0,
    PRIMARY KEY (origin_url, username_value)
)
"""


def _make_login_db(path: str, rows: list[dict]) -> None:
    """Create a Chrome-compatible Login Data file at *path* with *rows*."""
    os.makedirs(os.path.dirname(path) if os.path.dirname(path) else ".", exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(_CREATE_LOGINS)
    for row in rows:
        con.execute(
            """
            INSERT INTO logins (origin_url, username_value, password_value, date_last_used)
            VALUES (:origin_url, :username_value, :password_value, :date_last_used)
            """,
            row,
        )
    con.commit()
    con.close()


def _row_count(db_path: str) -> int:
    if not os.path.isfile(db_path):
        return -1
    con = sqlite3.connect(db_path)
    try:
        n = con.execute("SELECT COUNT(*) FROM logins").fetchone()[0]
    except sqlite3.OperationalError:
        n = -1
    finally:
        con.close()
    return n


def _fetch_rows(db_path: str) -> list[dict]:
    if not os.path.isfile(db_path):
        return []
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT origin_url, username_value, password_value, date_last_used FROM logins"
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


# ── Base tmpdir for all cases ──────────────────────────────────────────────────
_base = tempfile.mkdtemp(prefix="keychain_selftest_")


# ── Case a: union_merge deduplicates; newest date_last_used wins ───────────────
#
# Source A has row (example.com, user1, blob_A_old, date=100).
# Source B has row (example.com, user1, blob_B_new, date=200) — newer.
# After merging A then B into shared, the shared row for (example.com, user1)
# must carry blob_B_new (date=200 won).  Row count must be 1 (dedup).
_case_a_dir = os.path.join(_base, "case_a")
os.makedirs(_case_a_dir, exist_ok=True)

_src_a = os.path.join(_case_a_dir, "source_a.db")
_src_b = os.path.join(_case_a_dir, "source_b.db")
_shared_a = os.path.join(_case_a_dir, "shared.db")

_make_login_db(_src_a, [
    {"origin_url": "https://example.com", "username_value": "user1",
     "password_value": b"blob_A_old", "date_last_used": 100},
])
_make_login_db(_src_b, [
    {"origin_url": "https://example.com", "username_value": "user1",
     "password_value": b"blob_B_new", "date_last_used": 200},
])

try:
    lds.union_merge(_src_a, _shared_a)
    lds.union_merge(_src_b, _shared_a)

    rows_a = _fetch_rows(_shared_a)
    count_ok = len(rows_a) == 1
    if count_ok:
        # The winning row must have the newer blob.
        winner = rows_a[0]
        blob_ok = winner["password_value"] == b"blob_B_new"
        date_ok = winner["date_last_used"] == 200
        ok_a = blob_ok and date_ok
        detail_a = (f"rows={len(rows_a)} blob={winner['password_value']!r} "
                    f"date={winner['date_last_used']}")
    else:
        ok_a = False
        detail_a = f"expected 1 row, got {len(rows_a)}"
except Exception as _e_a:
    ok_a = False
    detail_a = f"exception: {_e_a}"

_record("a union_merge dedup + newest date_last_used wins", ok_a, detail_a)


# ── Case b: second identical union_merge is a no-op (idempotent) ──────────────
#
# Call union_merge(_src_b, _shared_a) a second time (src_b and shared already
# have the same row at date=200).  Row count must still be 1 and content unchanged.
try:
    lds.union_merge(_src_b, _shared_a)

    rows_b = _fetch_rows(_shared_a)
    count_ok_b = len(rows_b) == 1
    if count_ok_b:
        winner_b = rows_b[0]
        ok_b = (winner_b["password_value"] == b"blob_B_new" and
                winner_b["date_last_used"] == 200)
        detail_b = (f"rows={len(rows_b)} blob={winner_b['password_value']!r} "
                    f"date={winner_b['date_last_used']}")
    else:
        ok_b = False
        detail_b = f"expected 1 row after 2nd merge, got {len(rows_b)}"
except Exception as _e_b:
    ok_b = False
    detail_b = f"exception: {_e_b}"

_record("b second identical union_merge is a no-op (idempotent)", ok_b, detail_b)


# ── Case c: backup_login_data creates .bak file before import_into_profile ────
#
# We have a populated target Login Data.  We call backup_login_data() explicitly
# (which import_into_profile calls internally), then verify the .bak exists with
# the original content.  We also verify that calling import_into_profile leaves
# a .bak behind (the function calls backup_login_data internally).
_case_c_dir = os.path.join(_base, "case_c")
os.makedirs(_case_c_dir, exist_ok=True)

_target_c = os.path.join(_case_c_dir, "Login Data")
_shared_c = os.path.join(_case_c_dir, "shared_c.db")

# Seed the target with an existing row.
_make_login_db(_target_c, [
    {"origin_url": "https://original.com", "username_value": "orig_user",
     "password_value": b"original_blob", "date_last_used": 50},
])
# Seed the shared store with a different row.
_make_login_db(_shared_c, [
    {"origin_url": "https://newsite.com", "username_value": "new_user",
     "password_value": b"new_blob", "date_last_used": 999},
])

try:
    # Test backup_login_data directly.
    bak_path = lds.backup_login_data(_target_c)
    bak_exists = bak_path is not None and os.path.isfile(bak_path)

    # Verify the .bak has the original content.
    bak_rows = _fetch_rows(bak_path) if bak_exists else []
    bak_content_ok = (len(bak_rows) == 1 and
                      bak_rows[0]["origin_url"] == "https://original.com")

    ok_c = bak_exists and bak_content_ok
    detail_c = (f"bak_exists={bak_exists} bak_path={bak_path!r} "
                f"bak_rows={len(bak_rows)} content_ok={bak_content_ok}")
except Exception as _e_c:
    ok_c = False
    detail_c = f"exception: {_e_c}"

_record("c backup_login_data creates .bak before import overwrite", ok_c, detail_c)


# ── Additional check: import_into_profile leaves a .bak when target exists ───
try:
    # Remove the .bak from the previous check so we start clean for import test.
    if bak_path and os.path.isfile(bak_path):
        os.unlink(bak_path)

    lds.import_into_profile(_shared_c, _target_c)

    # A .bak file with epoch suffix must exist beside the target.
    target_dir = os.path.dirname(_target_c)
    baks_after_import = [
        f for f in os.listdir(target_dir)
        if f.startswith("Login Data.bak-")
    ]
    import_bak_ok = len(baks_after_import) >= 1

    # The target must now contain both the original row AND the new row.
    target_rows_after = _fetch_rows(_target_c)
    origins_after = {r["origin_url"] for r in target_rows_after}
    merge_ok = ("https://original.com" in origins_after and
                "https://newsite.com" in origins_after)

    ok_c2 = import_bak_ok and merge_ok
    detail_c2 = (f"bak_files={baks_after_import!r} "
                 f"target_rows={len(target_rows_after)} origins={origins_after!r}")
    _record("c2 import_into_profile leaves .bak + merges rows", ok_c2, detail_c2)
except Exception as _e_c2:
    _record("c2 import_into_profile leaves .bak + merges rows", False,
            f"exception: {_e_c2}")


# ── Case d: provenance_ok gate ────────────────────────────────────────────────
try:
    ok_d_real = lds.provenance_ok("real") is True
    ok_d_bundled = lds.provenance_ok("bundled") is False
    ok_d_empty = lds.provenance_ok("") is False
    ok_d_none = lds.provenance_ok("none") is False
    ok_d = ok_d_real and ok_d_bundled and ok_d_empty and ok_d_none
    detail_d = (f"real={ok_d_real} bundled={ok_d_bundled} "
                f"empty={ok_d_empty} none_str={ok_d_none}")
except Exception as _e_d:
    ok_d = False
    detail_d = f"exception: {_e_d}"

_record("d provenance_ok('real')==True and provenance_ok('bundled')==False", ok_d, detail_d)


# ── Case e: source_lock_ok gate ───────────────────────────────────────────────
try:
    ok_e_dead = lds.source_lock_ok("dead") is True
    ok_e_free = lds.source_lock_ok("free") is True
    ok_e_live = lds.source_lock_ok("live") is False
    ok_e_unknown = lds.source_lock_ok("unknown") is False
    ok_e_empty = lds.source_lock_ok("") is False
    ok_e = ok_e_dead and ok_e_free and ok_e_live and ok_e_unknown and ok_e_empty
    detail_e = (f"dead={ok_e_dead} free={ok_e_free} live={ok_e_live} "
                f"unknown={ok_e_unknown} empty={ok_e_empty}")
except Exception as _e_e:
    ok_e = False
    detail_e = f"exception: {_e_e}"

_record(
    "e source_lock_ok('dead')==True, ('live')==False, ('unknown')==False",
    ok_e, detail_e,
)


# ── Case f: consolidate_profiles over 3 fixture profiles → union + idempotent ──
#
# Profile A: (site1.com, user1, blob1, date=10)
# Profile B: (site1.com, user1, blob2, date=20) — newer, should win
#            (site2.com, user2, blob3, date=30)
# Profile C: (site3.com, user3, blob4, date=40)
#            (also has a missing "Login Data" subdir to test graceful skip)
#
# After consolidate_profiles([A,B,C], shared):
#   (site1.com, user1) → blob2 (date=20 won)
#   (site2.com, user2) → blob3
#   (site3.com, user3) → blob4
#   Total: 3 rows
#
# Second run must leave row count at 3 and content unchanged.
_case_f_dir = os.path.join(_base, "case_f")
_prof_a = os.path.join(_case_f_dir, "profile_a")
_prof_b = os.path.join(_case_f_dir, "profile_b")
_prof_c = os.path.join(_case_f_dir, "profile_c")
_prof_d = os.path.join(_case_f_dir, "profile_d_missing")  # no Login Data file

for _pdir in [_prof_a, _prof_b, _prof_c, _prof_d]:
    os.makedirs(os.path.join(_pdir, "Default"), exist_ok=True)

_make_login_db(os.path.join(_prof_a, "Default", "Login Data"), [
    {"origin_url": "https://site1.com", "username_value": "user1",
     "password_value": b"blob1", "date_last_used": 10},
])
_make_login_db(os.path.join(_prof_b, "Default", "Login Data"), [
    {"origin_url": "https://site1.com", "username_value": "user1",
     "password_value": b"blob2", "date_last_used": 20},
    {"origin_url": "https://site2.com", "username_value": "user2",
     "password_value": b"blob3", "date_last_used": 30},
])
_make_login_db(os.path.join(_prof_c, "Default", "Login Data"), [
    {"origin_url": "https://site3.com", "username_value": "user3",
     "password_value": b"blob4", "date_last_used": 40},
])
# _prof_d intentionally has NO "Login Data" file → should be skipped gracefully.

_shared_f = os.path.join(_case_f_dir, "shared_f.db")

try:
    lds.consolidate_profiles([_prof_a, _prof_b, _prof_c, _prof_d], _shared_f)

    rows_f = _fetch_rows(_shared_f)
    count_f = len(rows_f)
    by_key = {(r["origin_url"], r["username_value"]): r for r in rows_f}

    count_ok_f = count_f == 3
    site1_ok = (by_key.get(("https://site1.com", "user1"), {})
                .get("password_value") == b"blob2")  # newer blob2 must win
    site2_ok = (by_key.get(("https://site2.com", "user2"), {})
                .get("password_value") == b"blob3")
    site3_ok = (by_key.get(("https://site3.com", "user3"), {})
                .get("password_value") == b"blob4")

    ok_f1 = count_ok_f and site1_ok and site2_ok and site3_ok
    detail_f1 = (f"rows={count_f} site1_winner={ok_f1} "
                 f"site1_blob={by_key.get(('https://site1.com','user1'),{}).get('password_value')!r}")

    # Second run — must be a no-op.
    lds.consolidate_profiles([_prof_a, _prof_b, _prof_c, _prof_d], _shared_f)
    rows_f2 = _fetch_rows(_shared_f)
    count_f2 = len(rows_f2)
    by_key2 = {(r["origin_url"], r["username_value"]): r for r in rows_f2}
    idempotent_ok = (count_f2 == 3 and
                     by_key2.get(("https://site1.com", "user1"), {})
                     .get("password_value") == b"blob2")

    ok_f = ok_f1 and idempotent_ok
    detail_f = (f"first_rows={count_f} second_rows={count_f2} "
                f"idempotent={idempotent_ok} site1_blob_ok={site1_ok}")
except Exception as _e_f:
    ok_f = False
    detail_f = f"exception: {_e_f}"

_record(
    "f consolidate_profiles 3 profiles → union + 2nd run is no-op (idempotent)",
    ok_f, detail_f,
)


# ── Case g: K2 — _snapshot_login_data structural + fixture-merge checks ────────
#
# g1: fixture Login Data source + provenance_ok('real') + source_lock_ok('free')
#     → union_merge succeeds → shared db contains the row.
# g2: _snapshot_login_data is defined in stealth_browser.py (grep).
# g3: _snapshot_login_data is invoked adjacent to _snapshot_cookies_to_disk in
#     the close_browser seam (grep).
# g4: provenance gate ('real') + source_lock_ok references are present in
#     stealth_browser.py (grep).
_case_g_dir = os.path.join(_base, "case_g")
os.makedirs(_case_g_dir, exist_ok=True)

# g1: fixture union_merge via the public API (same path _snapshot_login_data uses)
_src_g = os.path.join(_case_g_dir, "Login Data")
_shared_g = os.path.join(_case_g_dir, "login_data_shared.db")
_make_login_db(_src_g, [
    {"origin_url": "https://fixture-g.example.com", "username_value": "g_user",
     "password_value": b"g_blob", "date_last_used": 500},
])

try:
    # Verify provenance/lock gate predicates are correct before merge.
    prov_ok = lds.provenance_ok("real") and not lds.provenance_ok("bundled")
    lock_ok = lds.source_lock_ok("free") and not lds.source_lock_ok("live")
    lds.union_merge(_src_g, _shared_g)
    rows_g = _fetch_rows(_shared_g)
    merge_ok = (len(rows_g) == 1 and
                rows_g[0]["origin_url"] == "https://fixture-g.example.com" and
                rows_g[0]["password_value"] == b"g_blob")
    ok_g1 = prov_ok and lock_ok and merge_ok
    detail_g1 = (f"prov_ok={prov_ok} lock_ok={lock_ok} "
                 f"merge_rows={len(rows_g)} merge_ok={merge_ok}")
except Exception as _e_g1:
    ok_g1 = False
    detail_g1 = f"exception: {_e_g1}"
_record("g1 K2 fixture union_merge with provenance+lock gate predicates passes", ok_g1, detail_g1)

# g2-g4: source-text grep checks — verify structural wiring without importing stealth_browser
try:
    _sb_path = os.path.join(_HERE, "stealth_browser.py")
    _sb_src = open(_sb_path, encoding="utf-8").read()

    # g2: _snapshot_login_data is defined.
    g2_defined = "async def _snapshot_login_data(" in _sb_src
    _record("g2 _snapshot_login_data is defined in stealth_browser.py",
            g2_defined, f"found={g2_defined}")

    # g3: _snapshot_login_data is called in close_browser AND restart_browser seams.
    # We verify by checking that it appears in the close_browser block
    # (between the Fix-23 try/except and _cleanup()) and in restart_browser.
    import re as _re
    _cb_match = _re.search(
        r"close_browser.*?_snapshot_cookies_to_disk.*?_snapshot_login_data",
        _sb_src, _re.DOTALL,
    )
    _rb_match = _re.search(
        r"restart_browser.*?_snapshot_cookies_to_disk.*?_snapshot_login_data",
        _sb_src, _re.DOTALL,
    )
    g3_close = _cb_match is not None
    g3_restart = _rb_match is not None
    g3_ok = g3_close and g3_restart
    _record(
        "g3 _snapshot_login_data called adjacent to _snapshot_cookies_to_disk in close+restart",
        g3_ok,
        f"close_seam={g3_close} restart_seam={g3_restart}",
    )

    # g4: provenance gate ('real') + source_lock_ok are present in _snapshot_login_data body.
    _func_match = _re.search(
        r"async def _snapshot_login_data\(.*?(?=\nasync def |\n@mcp\.tool|\nclass |\Z)",
        _sb_src, _re.DOTALL,
    )
    if _func_match:
        _func_body = _func_match.group(0)
        g4_prov = "'real'" in _func_body or "provenance_ok" in _func_body
        g4_lock = "source_lock_ok" in _func_body
        g4_ok = g4_prov and g4_lock
        _record(
            "g4 provenance gate ('real') + source_lock_ok present in _snapshot_login_data",
            g4_ok,
            f"provenance_gate={g4_prov} source_lock_ok={g4_lock}",
        )
    else:
        _record("g4 provenance gate ('real') + source_lock_ok present in _snapshot_login_data",
                False, "could not find _snapshot_login_data body in source")

except Exception as _e_g:
    _record("g2 _snapshot_login_data is defined in stealth_browser.py", False,
            f"exception: {_e_g}")
    _record("g3 _snapshot_login_data called adjacent to _snapshot_cookies_to_disk in close+restart",
            False, f"exception: {_e_g}")
    _record("g4 provenance gate ('real') + source_lock_ok present in _snapshot_login_data",
            False, f"exception: {_e_g}")


# ── Cases h (K3): launch-path Login-Data import ────────────────────────────────
#
# h1: import_into_profile into a fixture target (which already exists) creates a
#     .bak backup file BEFORE modifying the target, and the merged target contains
#     both the original row and the rows from the shared store (newest-wins).
#
# h2: import_into_profile is called when the target does NOT yet exist (brand-new
#     profile) — no .bak is expected (nothing to back up), and the target is
#     created with the shared rows.
#
# h3: grep-verify that import_into_profile is wired at the launch/BS-3 seam in
#     stealth_browser.py, gated on provenance == 'real'.
#
# h4: grep-verify that the K3 block appears in the restart_browser _PERSIST branch
#     (i.e. after the BS-3 block there too).

_case_h_dir = os.path.join(_base, "case_h")
os.makedirs(_case_h_dir, exist_ok=True)

# h1: existing target — backup first, then merge.
_h1_target = os.path.join(_case_h_dir, "h1_Login_Data")
_h1_shared = os.path.join(_case_h_dir, "h1_shared.db")

_make_login_db(_h1_target, [
    {"origin_url": "https://h1-existing.example.com", "username_value": "h1_user",
     "password_value": b"h1_existing", "date_last_used": 10},
])
_make_login_db(_h1_shared, [
    # Newer row for the same key — should win (overwrite existing).
    {"origin_url": "https://h1-existing.example.com", "username_value": "h1_user",
     "password_value": b"h1_newer", "date_last_used": 999},
    # Brand-new row — should be added.
    {"origin_url": "https://h1-new.example.com", "username_value": "h1_new",
     "password_value": b"h1_new_blob", "date_last_used": 500},
])

try:
    lds.import_into_profile(_h1_shared, _h1_target)

    # Backup: a .bak-<epoch> file must exist beside _h1_target.
    h1_dir = os.path.dirname(_h1_target)
    h1_baks = [
        f for f in os.listdir(h1_dir)
        if os.path.basename(_h1_target) + ".bak-" in f
    ]
    h1_bak_ok = len(h1_baks) >= 1

    # Backup must contain the ORIGINAL content (before import).
    if h1_bak_ok:
        h1_bak_rows = _fetch_rows(os.path.join(h1_dir, h1_baks[0]))
        h1_bak_content_ok = (
            len(h1_bak_rows) == 1 and
            h1_bak_rows[0]["origin_url"] == "https://h1-existing.example.com" and
            h1_bak_rows[0]["password_value"] == b"h1_existing"
        )
    else:
        h1_bak_content_ok = False

    # Target must contain BOTH rows; the shared's newer date_last_used must win.
    h1_rows = _fetch_rows(_h1_target)
    h1_by_key = {r["origin_url"]: r for r in h1_rows}
    h1_count_ok = len(h1_rows) == 2
    h1_winner_ok = (
        h1_by_key.get("https://h1-existing.example.com", {}).get("password_value")
        == b"h1_newer"
    )
    h1_new_ok = (
        "https://h1-new.example.com" in h1_by_key
    )
    ok_h1 = h1_bak_ok and h1_bak_content_ok and h1_count_ok and h1_winner_ok and h1_new_ok
    detail_h1 = (
        f"bak_ok={h1_bak_ok} bak_content_ok={h1_bak_content_ok} "
        f"count={len(h1_rows)} winner_ok={h1_winner_ok} new_ok={h1_new_ok}"
    )
except Exception as _e_h1:
    ok_h1 = False
    detail_h1 = f"exception: {_e_h1}"

_record(
    "h1 K3 import_into_profile: backup-first + newest-wins merge into existing target",
    ok_h1, detail_h1,
)

# h2: non-existent target — no .bak expected; target is created with shared rows.
_h2_target = os.path.join(_case_h_dir, "h2_Login_Data_new")
_h2_shared = os.path.join(_case_h_dir, "h2_shared.db")
_make_login_db(_h2_shared, [
    {"origin_url": "https://h2-site.example.com", "username_value": "h2_user",
     "password_value": b"h2_blob", "date_last_used": 777},
])

try:
    # Target must NOT exist before the call.
    assert not os.path.exists(_h2_target), "h2 target already exists — test setup error"
    lds.import_into_profile(_h2_shared, _h2_target)

    # No .bak expected (there was nothing to back up).
    h2_dir = os.path.dirname(_h2_target)
    h2_baks = [
        f for f in os.listdir(h2_dir)
        if os.path.basename(_h2_target) + ".bak-" in f
    ]
    h2_no_bak_ok = len(h2_baks) == 0

    # Target must now contain the shared row.
    h2_rows = _fetch_rows(_h2_target)
    h2_row_ok = (
        len(h2_rows) == 1 and
        h2_rows[0]["origin_url"] == "https://h2-site.example.com" and
        h2_rows[0]["password_value"] == b"h2_blob"
    )
    ok_h2 = h2_no_bak_ok and h2_row_ok
    detail_h2 = (
        f"no_bak={h2_no_bak_ok} row_ok={h2_row_ok} "
        f"baks={h2_baks!r} rows={len(h2_rows)}"
    )
except Exception as _e_h2:
    ok_h2 = False
    detail_h2 = f"exception: {_e_h2}"

_record(
    "h2 K3 import_into_profile: no-bak on brand-new target, target created with shared rows",
    ok_h2, detail_h2,
)

# h3 + h4: source-text grep checks on stealth_browser.py
try:
    _sb_path = os.path.join(_HERE, "stealth_browser.py")
    _sb_src = open(_sb_path, encoding="utf-8").read()

    import re as _re2

    # h3: import_into_profile appears in the _do_init_session / BS-3 launch seam,
    # gated on provenance_ok (i.e. within the K3 block that follows the BS-3 block).
    # We verify by checking (a) import_into_profile is called in stealth_browser.py
    # and (b) the K3 block references provenance_ok / provenance == 'real'.
    h3_import_call = "import_into_profile" in _sb_src
    h3_prov_gate = (
        "provenance_ok(_k3_provenance)" in _sb_src or
        "_k3_lds.provenance_ok" in _sb_src
    )
    h3_ok = h3_import_call and h3_prov_gate
    _record(
        "h3 K3 import_into_profile wired at launch seam, gated on provenance_ok",
        h3_ok,
        f"import_call={h3_import_call} prov_gate={h3_prov_gate}",
    )

    # h4: the K3 block is also present in the restart_browser _PERSIST branch.
    # Verify by finding "K3 restart" log message and import_into_profile near it.
    h4_restart_marker = "K3 restart" in _sb_src
    h4_restart_import = bool(_re2.search(
        r"K3 restart.*?import_into_profile|import_into_profile.*?K3 restart",
        _sb_src, _re2.DOTALL,
    ))
    h4_ok = h4_restart_marker and h4_restart_import
    _record(
        "h4 K3 import_into_profile also wired in restart_browser _PERSIST branch",
        h4_ok,
        f"restart_marker={h4_restart_marker} restart_import={h4_restart_import}",
    )

except Exception as _e_h:
    _record(
        "h3 K3 import_into_profile wired at launch seam, gated on provenance_ok",
        False, f"exception: {_e_h}",
    )
    _record(
        "h4 K3 import_into_profile also wired in restart_browser _PERSIST branch",
        False, f"exception: {_e_h}",
    )


# ── Cases i (K4): Windows os_crypt key-seed — PURE branch tests ────────────────
#
# _seed_shared_oscrypt_key lives in anti_detection/browser_pool.py. It seeds a
# NEW profile's Local State with a SHARED DPAPI-wrapped os_crypt key so saved
# passwords become cross-decryptable across our Windows profiles. It is
# Windows-only + provenance-gated + never-overwrite. Real DPAPI + a real Windows
# first-run CANNOT be exercised on this Mac (GATE-FIELD), so these are PURE branch
# tests of the three no-op gates via monkeypatching sys.platform:
#
#   i1: sys.platform != 'win32'          → no-op (returns False), no Local State written
#   i2: provenance != 'real'  (win32)    → no-op (returns False), no Local State written
#   i3: Local State already exists (win32, provenance='real') → no-op (returns False),
#       and the EXISTING Local State is left byte-for-byte UNCHANGED (never overwrite — K5's job)
#   i4: the Windows/DPAPI imports (win32crypt / ctypes) are FUNCTION-LOCAL, never at module top
#       (grep-verify browser_pool.py has no top-level win32crypt/ctypes import)

_HERE_ANTI = os.path.dirname(_JOBSEARCH)  # repo-ish root; ensure anti_detection importable
for _p in (_JOBSEARCH,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import anti_detection.browser_pool as _bp
    _bp_import_ok = True
    _bp_import_err = ""
except Exception as _e_bp_imp:
    _bp = None  # type: ignore[assignment]
    _bp_import_ok = False
    _bp_import_err = f"{type(_e_bp_imp).__name__}: {_e_bp_imp}"

_case_i_dir = os.path.join(_base, "case_i")
os.makedirs(_case_i_dir, exist_ok=True)


def _saved_platform_call(profile_dir: str, provenance: str, fake_platform: str):
    """Call _seed_shared_oscrypt_key with sys.platform monkeypatched, restoring
    it afterwards. Returns the function's boolean result."""
    _orig = _bp.sys.platform
    try:
        _bp.sys.platform = fake_platform
        return _bp._seed_shared_oscrypt_key(profile_dir, provenance)
    finally:
        _bp.sys.platform = _orig


# i1: non-Windows → no-op. Also assert no Local State was created.
try:
    if not _bp_import_ok:
        raise RuntimeError(f"browser_pool import failed: {_bp_import_err}")
    _i1_profile = os.path.join(_case_i_dir, "i1_profile")
    os.makedirs(_i1_profile, exist_ok=True)
    _i1_ls = os.path.join(_i1_profile, "Local State")
    _i1_result = _saved_platform_call(_i1_profile, "real", "darwin")
    _i1_no_ls = not os.path.exists(_i1_ls)
    ok_i1 = (_i1_result is False) and _i1_no_ls
    detail_i1 = f"result={_i1_result} local_state_absent={_i1_no_ls}"
except Exception as _e_i1:
    ok_i1 = False
    detail_i1 = f"exception: {_e_i1}"
_record("i1 K4 seed is a no-op when sys.platform != 'win32'", ok_i1, detail_i1)


# i2: win32 but provenance != 'real' → no-op (bails at Gate 2 before any DPAPI).
try:
    if not _bp_import_ok:
        raise RuntimeError(f"browser_pool import failed: {_bp_import_err}")
    _i2_profile = os.path.join(_case_i_dir, "i2_profile")
    os.makedirs(_i2_profile, exist_ok=True)
    _i2_ls = os.path.join(_i2_profile, "Local State")
    _i2_bundled = _saved_platform_call(_i2_profile, "bundled", "win32")
    _i2_empty = _saved_platform_call(_i2_profile, "", "win32")
    _i2_no_ls = not os.path.exists(_i2_ls)
    ok_i2 = (_i2_bundled is False) and (_i2_empty is False) and _i2_no_ls
    detail_i2 = (f"bundled={_i2_bundled} empty={_i2_empty} "
                 f"local_state_absent={_i2_no_ls}")
except Exception as _e_i2:
    ok_i2 = False
    detail_i2 = f"exception: {_e_i2}"
_record("i2 K4 seed is a no-op when provenance != 'real' (win32)", ok_i2, detail_i2)


# i3: win32 + provenance='real' but Local State already exists → no-op AND the
# existing Local State must be left byte-for-byte unchanged (never overwrite).
try:
    if not _bp_import_ok:
        raise RuntimeError(f"browser_pool import failed: {_bp_import_err}")
    _i3_profile = os.path.join(_case_i_dir, "i3_profile")
    os.makedirs(_i3_profile, exist_ok=True)
    _i3_ls = os.path.join(_i3_profile, "Local State")
    _i3_original = b'{"os_crypt":{"encrypted_key":"PRE_EXISTING_DO_NOT_TOUCH"},"other":1}'
    with open(_i3_ls, "wb") as _f:
        _f.write(_i3_original)
    _i3_result = _saved_platform_call(_i3_profile, "real", "win32")
    with open(_i3_ls, "rb") as _f:
        _i3_after = _f.read()
    _i3_unchanged = _i3_after == _i3_original
    ok_i3 = (_i3_result is False) and _i3_unchanged
    detail_i3 = f"result={_i3_result} local_state_unchanged={_i3_unchanged}"
except Exception as _e_i3:
    ok_i3 = False
    detail_i3 = f"exception: {_e_i3}"
_record(
    "i3 K4 seed is a no-op + never overwrites when Local State already exists (win32/real)",
    ok_i3, detail_i3,
)


# i4: Windows/DPAPI imports must be FUNCTION-LOCAL — never at module top.
try:
    _bp_path = os.path.join(os.path.dirname(_JOBSEARCH), "job-search",
                            "anti_detection", "browser_pool.py")
    if not os.path.isfile(_bp_path):
        # Fallback: resolve via the imported module's __file__ when the path guess misses.
        _bp_path = _bp.__file__ if _bp_import_ok else _bp_path
    _bp_src = open(_bp_path, encoding="utf-8").read()
    import re as _re_i4
    # No module-top-level (column-0) "import win32crypt" or "import ctypes".
    _top_win32 = _re_i4.search(r"(?m)^import\s+win32crypt", _bp_src)
    _top_ctypes = _re_i4.search(r"(?m)^import\s+ctypes", _bp_src)
    _top_from_ctypes = _re_i4.search(r"(?m)^from\s+ctypes\s+import", _bp_src)
    # The function-local imports MUST exist inside the seed helper (indented).
    _local_ctypes = "import ctypes as _ctypes" in _bp_src
    _local_win32 = "import win32crypt as _wc" in _bp_src
    ok_i4 = (_top_win32 is None and _top_ctypes is None and
             _top_from_ctypes is None and _local_ctypes and _local_win32)
    detail_i4 = (f"top_win32={_top_win32 is not None} top_ctypes={_top_ctypes is not None} "
                 f"top_from_ctypes={_top_from_ctypes is not None} "
                 f"local_ctypes={_local_ctypes} local_win32={_local_win32}")
except Exception as _e_i4:
    ok_i4 = False
    detail_i4 = f"exception: {_e_i4}"
_record(
    "i4 K4 win32crypt/ctypes DPAPI imports are function-local, not module-top",
    ok_i4, detail_i4,
)


# ── Cases j (K5): one-time consolidation + marker gate ───────────────────────
#
# j1: _run_k5_consolidation over 3 fixture macOS profiles (provenance='real')
#     yields the UNION in the shared DB.  Fixture layout:
#       Profile A: (site-k5a.com, usera, blobA, date=10)
#       Profile B: (site-k5a.com, usera, blobB, date=20) — newer, must win
#                  (site-k5b.com, userb, blobB2, date=30)
#       Profile C: (site-k5c.com, userc, blobC, date=40)
#     After consolidation: 3 rows — site-k5a winner=blobB, site-k5b, site-k5c.
#
# j2: Second call to _run_k5_consolidation is a NO-OP because the marker
#     file exists — the row count must remain 3 and content unchanged.
#     (Verify by writing an extra row into one profile's Login Data AFTER
#     the first consolidation, then calling again — the extra row must NOT
#     appear in the shared store.)
#
# j3: provenance != 'real' → _run_k5_consolidation is a no-op (no marker
#     written, no DB created).
#
# j4: grep-verify that _run_k5_consolidation is called in browser_pool.py
#     adjacent to _seed_shared_oscrypt_key (the K4 call), and that the marker
#     path helper _k5_marker_path is defined.

_case_j_dir = os.path.join(_base, "case_j")
_j_prof_a = os.path.join(_case_j_dir, "j_profile_a")
_j_prof_b = os.path.join(_case_j_dir, "j_profile_b")
_j_prof_c = os.path.join(_case_j_dir, "j_profile_c")
_j_prof_d = os.path.join(_case_j_dir, "j_profile_d_empty")  # no Login Data

for _pdir in [_j_prof_a, _j_prof_b, _j_prof_c, _j_prof_d]:
    os.makedirs(os.path.join(_pdir, "Default"), exist_ok=True)

_make_login_db(os.path.join(_j_prof_a, "Default", "Login Data"), [
    {"origin_url": "https://site-k5a.com", "username_value": "usera",
     "password_value": b"blobA", "date_last_used": 10},
])
_make_login_db(os.path.join(_j_prof_b, "Default", "Login Data"), [
    {"origin_url": "https://site-k5a.com", "username_value": "usera",
     "password_value": b"blobB", "date_last_used": 20},
    {"origin_url": "https://site-k5b.com", "username_value": "userb",
     "password_value": b"blobB2", "date_last_used": 30},
])
_make_login_db(os.path.join(_j_prof_c, "Default", "Login Data"), [
    {"origin_url": "https://site-k5c.com", "username_value": "userc",
     "password_value": b"blobC", "date_last_used": 40},
])
# _j_prof_d: no Login Data — must be skipped gracefully.

_j_shared_db = os.path.join(_case_j_dir, "j_shared.db")
_j_marker = os.path.join(_case_j_dir, "j_consolidated.marker")
_j_profile_dirs = [_j_prof_a, _j_prof_b, _j_prof_c, _j_prof_d]

# Set env overrides so _run_k5_consolidation and _k5_marker_path use our fixture paths.
import os as _os_j
_os_j.environ["ENTERJOBS_K5_MARKER_FILE"] = _j_marker
_os_j.environ["ENTERJOBS_LOGIN_SHARED_DB"] = _j_shared_db

# j1: first run — consolidate 3 profiles → union.
try:
    if not _bp_import_ok:
        raise RuntimeError(f"browser_pool import failed: {_bp_import_err}")

    _bp._run_k5_consolidation("real", _profile_dirs_override=_j_profile_dirs)

    rows_j1 = _fetch_rows(_j_shared_db)
    count_j1 = len(rows_j1)
    by_key_j1 = {(r["origin_url"], r["username_value"]): r for r in rows_j1}

    count_ok_j1 = count_j1 == 3
    # site-k5a: blobB (date=20) must have won over blobA (date=10).
    site_a_ok = (by_key_j1.get(("https://site-k5a.com", "usera"), {})
                 .get("password_value") == b"blobB")
    site_b_ok = (by_key_j1.get(("https://site-k5b.com", "userb"), {})
                 .get("password_value") == b"blobB2")
    site_c_ok = (by_key_j1.get(("https://site-k5c.com", "userc"), {})
                 .get("password_value") == b"blobC")
    marker_written = os.path.isfile(_j_marker)

    ok_j1 = count_ok_j1 and site_a_ok and site_b_ok and site_c_ok and marker_written
    detail_j1 = (
        f"rows={count_j1} site_a_winner={site_a_ok} "
        f"site_b={site_b_ok} site_c={site_c_ok} marker={marker_written}"
    )
except Exception as _e_j1:
    ok_j1 = False
    detail_j1 = f"exception: {_e_j1}"

_record(
    "j1 K5 _run_k5_consolidation 3 profiles → union in shared DB + marker written",
    ok_j1, detail_j1,
)


# j2: second call is a NO-OP (marker gate).
# Add a new row to profile_a's Login Data AFTER the first consolidation.
# After the second call the new row must NOT appear in the shared store.
try:
    if not _bp_import_ok:
        raise RuntimeError(f"browser_pool import failed: {_bp_import_err}")

    # Add an extra row to profile_a — should NOT be merged on second call (marker gate).
    _j_login_data_a = os.path.join(_j_prof_a, "Default", "Login Data")
    _j_extra_con = sqlite3.connect(_j_login_data_a)
    _j_extra_con.execute(
        "INSERT OR REPLACE INTO logins (origin_url, username_value, password_value, date_last_used)"
        " VALUES (?, ?, ?, ?)",
        ("https://site-k5-extra.com", "extra_user", b"extra_blob", 9999),
    )
    _j_extra_con.commit()
    _j_extra_con.close()

    # Second call — must short-circuit on the marker.
    _bp._run_k5_consolidation("real", _profile_dirs_override=_j_profile_dirs)

    rows_j2 = _fetch_rows(_j_shared_db)
    count_j2 = len(rows_j2)
    # The extra row must NOT be in the shared store (marker blocked the second run).
    extra_absent = not any(r["origin_url"] == "https://site-k5-extra.com" for r in rows_j2)
    idempotent_ok = count_j2 == 3 and extra_absent

    ok_j2 = idempotent_ok
    detail_j2 = (f"rows_after_second={count_j2} extra_absent={extra_absent} "
                 f"idempotent={idempotent_ok}")
except Exception as _e_j2:
    ok_j2 = False
    detail_j2 = f"exception: {_e_j2}"

_record(
    "j2 K5 second _run_k5_consolidation is a no-op (marker gate short-circuits)",
    ok_j2, detail_j2,
)


# j3: provenance != 'real' → no-op (no marker written, no DB).
# Use a fresh dir so nothing from j1/j2 bleaks in.
_j3_dir = os.path.join(_case_j_dir, "j3")
os.makedirs(_j3_dir, exist_ok=True)
_j3_marker = os.path.join(_j3_dir, "j3.marker")
_j3_shared_db = os.path.join(_j3_dir, "j3_shared.db")
_os_j.environ["ENTERJOBS_K5_MARKER_FILE"] = _j3_marker
_os_j.environ["ENTERJOBS_LOGIN_SHARED_DB"] = _j3_shared_db

try:
    if not _bp_import_ok:
        raise RuntimeError(f"browser_pool import failed: {_bp_import_err}")

    _bp._run_k5_consolidation("bundled")
    _bp._run_k5_consolidation("")

    j3_no_marker = not os.path.isfile(_j3_marker)
    j3_no_db = not os.path.isfile(_j3_shared_db)
    ok_j3 = j3_no_marker and j3_no_db
    detail_j3 = f"marker_absent={j3_no_marker} db_absent={j3_no_db}"
except Exception as _e_j3:
    ok_j3 = False
    detail_j3 = f"exception: {_e_j3}"

_record(
    "j3 K5 _run_k5_consolidation is a no-op when provenance != 'real'",
    ok_j3, detail_j3,
)

# Restore env for remaining tests (clean up overrides).
for _env_key in ("ENTERJOBS_K5_MARKER_FILE", "ENTERJOBS_LOGIN_SHARED_DB"):
    try:
        del _os_j.environ[_env_key]
    except KeyError:
        pass


# j4: structural grep checks on browser_pool.py.
try:
    _bp_path_j4 = os.path.join(os.path.dirname(_JOBSEARCH), "job-search",
                               "anti_detection", "browser_pool.py")
    if not os.path.isfile(_bp_path_j4):
        _bp_path_j4 = _bp.__file__ if _bp_import_ok else _bp_path_j4
    _bp_src_j4 = open(_bp_path_j4, encoding="utf-8").read()
    import re as _re_j4

    # _k5_marker_path is defined.
    j4_marker_func = "def _k5_marker_path(" in _bp_src_j4
    # _run_k5_consolidation is defined.
    j4_consolidate_func = "def _run_k5_consolidation(" in _bp_src_j4
    # _run_k5_consolidation is called adjacent to _seed_shared_oscrypt_key.
    j4_wired = bool(_re_j4.search(
        r"_seed_shared_oscrypt_key\(.*?\).*?_run_k5_consolidation\("
        r"|_run_k5_consolidation\(.*?_seed_shared_oscrypt_key\(",
        _bp_src_j4, _re_j4.DOTALL,
    ))
    # Windows DPAPI re-encrypt helper exists.
    j4_win_helper = "def _k5_win_reencrypt_profile(" in _bp_src_j4
    # No module-top-level ctypes import (K5's DPAPI block must be function-local).
    j4_no_top_ctypes = not bool(_re_j4.search(r"(?m)^import\s+ctypes(?!\s+as\s+_ctypes)", _bp_src_j4))

    ok_j4 = (j4_marker_func and j4_consolidate_func and j4_wired and
             j4_win_helper and j4_no_top_ctypes)
    detail_j4 = (
        f"marker_func={j4_marker_func} consolidate_func={j4_consolidate_func} "
        f"wired={j4_wired} win_helper={j4_win_helper} no_top_ctypes={j4_no_top_ctypes}"
    )
except Exception as _e_j4:
    ok_j4 = False
    detail_j4 = f"exception: {_e_j4}"

_record(
    "j4 K5 structural: _k5_marker_path+_run_k5_consolidation defined, wired after K4, "
    "Windows helper present, no module-top ctypes",
    ok_j4, detail_j4,
)


# ── Verdict ────────────────────────────────────────────────────────────────────
_failed = [n for (n, ok, _d) in _results if not ok]
print()
if _failed:
    print(f"SELFTEST FAIL — {len(_failed)}/{len(_results)} case(s) failed: {_failed}")
    sys.exit(1)
print(f"SELFTEST PASS — all {len(_results)} cases passed")
sys.exit(0)
