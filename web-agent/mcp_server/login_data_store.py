"""login_data_store.py — Pure shared Chrome Login Data store (UNIT K1).

Provides the merge/backup/gate primitives for the cross-profile password-sharing
epic (PLAN-KEYCHAIN-SHARED-STORE-2026-07-06.md).

DESIGN CONSTRAINTS (do not violate):
  - stdlib-only at module top (sqlite3, os, shutil, time).  No Playwright, MCP,
    psutil, or any heavy dep at import time — the selftest must be importable
    without starting the MCP server.
  - os_crypt BLOBs are OPAQUE.  We copy password_value bytes verbatim; we NEVER
    decrypt on macOS or any platform in this layer.
  - All file operations are wrapped so a locked/missing DB never raises to the
    caller — callers get a graceful no-op + logged message instead.
  - Parameterised SQL only; never format-string SQL.
  - Merge key: (origin_url, username_value).  Conflict resolution: newest
    date_last_used wins.  The shared store ONLY grows / freshens — never shrinks.

Public API
----------
  union_merge(source_db_path, shared_db_path)
  import_into_profile(shared_db_path, target_login_data_path)
  backup_login_data(path) -> str | None
  provenance_ok(provenance: str) -> bool
  source_lock_ok(lock_state: str) -> bool
  consolidate_profiles(profile_dirs: list, shared_db_path)
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time

# ── Schema ─────────────────────────────────────────────────────────────────────
# Minimal ``logins``-compatible schema: the full Chrome schema has ~30 columns;
# we carry only the columns needed for the merge key, conflict-resolution, and
# opaque blob copy.  Extra columns from a real Login Data are silently ignored
# on INSERT (ATTACH + INSERT OR IGNORE / OR REPLACE path).
_CREATE_LOGINS_SQL = """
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

_SHARED_DB_SCHEMA_VERSION = 1  # bump if the shared schema changes


# ── Helpers ────────────────────────────────────────────────────────────────────

def _open_db(path: str, *, read_only: bool = False) -> sqlite3.Connection | None:
    """Open a SQLite DB at *path*.  Returns None if the file is locked/absent/
    not-a-sqlite-file rather than raising."""
    if not os.path.isfile(path):
        return None
    try:
        uri = f"file:{path}?mode=ro" if read_only else f"file:{path}?mode=rwc"
        con = sqlite3.connect(uri, uri=True, timeout=2.0,
                              isolation_level=None,  # autocommit; we use explicit BEGIN
                              check_same_thread=False)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.OperationalError:
        return None


def _ensure_shared_schema(con: sqlite3.Connection) -> None:
    """Create the logins table + a meta table in *con* if absent."""
    con.execute(_CREATE_LOGINS_SQL)
    con.execute("""
        CREATE TABLE IF NOT EXISTS _shared_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    con.execute(
        "INSERT OR IGNORE INTO _shared_meta (key, value) VALUES (?, ?)",
        ("schema_version", str(_SHARED_DB_SCHEMA_VERSION)),
    )
    con.commit()


def _fetch_login_rows(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return all rows from *con*'s logins table; empty list on any error."""
    try:
        cur = con.execute("""
            SELECT origin_url, action_url, username_element, username_value,
                   password_element, password_value, submit_element,
                   signon_realm, date_created, blacklisted_by_user, scheme,
                   password_type, times_used, form_data, date_synced,
                   display_name, icon_url, federation_url, skip_zero_click,
                   generation_upload_status, possible_username_pairs, date_last_used
            FROM logins
        """)
        return cur.fetchall()
    except sqlite3.OperationalError:
        return []


# ── Public API ─────────────────────────────────────────────────────────────────

def provenance_ok(provenance: str) -> bool:
    """Return True only when provenance is exactly ``'real'`` (real Chrome).

    Bundled Patchright "Chrome for Testing" uses a different keychain entry /
    os_crypt key.  Merging across a real↔bundled boundary corrupts Login Data.
    Any provenance other than 'real' must skip the sync.
    """
    return provenance == "real"


def source_lock_ok(lock_state: str) -> bool:
    """Return True when lock_state is ``'free'`` or ``'dead'``.

    A ``'live'`` or ``'unknown'`` profile holds Chrome's exclusive SQLite lock;
    reading from it yields a corrupt snapshot or raises.  Skip such profiles.
    """
    return lock_state in {"free", "dead"}


def backup_login_data(path: str) -> str | None:
    """Write a timestamped backup ``<path>.bak-<epoch>`` before any overwrite.

    Returns the backup path on success, or None if *path* does not exist (no-op
    is correct — nothing to back up before the first write).
    """
    if not os.path.isfile(path):
        return None
    bak = f"{path}.bak-{int(time.time())}"
    try:
        shutil.copy2(path, bak)
        return bak
    except OSError:
        return None


def union_merge(source_db_path: str, shared_db_path: str) -> None:
    """Read password rows from *source_db_path* and UNION-merge into *shared_db_path*.

    Merge key: (origin_url, username_value).
    Conflict resolution: newest date_last_used wins.
    Non-destructive: the shared store only grows / freshens, never shrinks.
    os_crypt BLOBs are copied verbatim — never decrypted.

    Silently skips (no raise) when:
      - source DB is absent or locked
      - source has no logins table
      - individual rows conflict (INSERT OR IGNORE for older / equal rows)
    """
    # Open source read-only to avoid touching it.
    src = _open_db(source_db_path, read_only=True)
    if src is None:
        return
    try:
        rows = _fetch_login_rows(src)
    finally:
        try:
            src.close()
        except Exception:
            pass

    if not rows:
        return

    # Open (create if absent) the shared store.
    try:
        dst_dir = os.path.dirname(shared_db_path)
        if dst_dir:
            os.makedirs(dst_dir, exist_ok=True)
        dst = sqlite3.connect(shared_db_path, timeout=5.0,
                              isolation_level=None,
                              check_same_thread=False)
        dst.row_factory = sqlite3.Row
    except (sqlite3.OperationalError, OSError):
        return

    try:
        _ensure_shared_schema(dst)

        dst.execute("BEGIN")
        for row in rows:
            origin_url = row["origin_url"]
            username_value = row["username_value"]
            date_last_used = row["date_last_used"] or 0

            # Check if a row with this key already exists.
            existing = dst.execute(
                "SELECT date_last_used FROM logins WHERE origin_url=? AND username_value=?",
                (origin_url, username_value),
            ).fetchone()

            if existing is None:
                # New row — insert unconditionally.
                dst.execute(
                    """
                    INSERT INTO logins (
                        origin_url, action_url, username_element, username_value,
                        password_element, password_value, submit_element,
                        signon_realm, date_created, blacklisted_by_user, scheme,
                        password_type, times_used, form_data, date_synced,
                        display_name, icon_url, federation_url, skip_zero_click,
                        generation_upload_status, possible_username_pairs, date_last_used
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        row["origin_url"], row["action_url"], row["username_element"],
                        row["username_value"], row["password_element"], row["password_value"],
                        row["submit_element"], row["signon_realm"], row["date_created"],
                        row["blacklisted_by_user"], row["scheme"], row["password_type"],
                        row["times_used"], row["form_data"], row["date_synced"],
                        row["display_name"], row["icon_url"], row["federation_url"],
                        row["skip_zero_click"], row["generation_upload_status"],
                        row["possible_username_pairs"], row["date_last_used"],
                    ),
                )
            else:
                existing_date = existing["date_last_used"] or 0
                if date_last_used > existing_date:
                    # Fresher row — replace.
                    dst.execute(
                        """
                        UPDATE logins SET
                            action_url=?, username_element=?,
                            password_element=?, password_value=?, submit_element=?,
                            signon_realm=?, date_created=?, blacklisted_by_user=?,
                            scheme=?, password_type=?, times_used=?, form_data=?,
                            date_synced=?, display_name=?, icon_url=?,
                            federation_url=?, skip_zero_click=?,
                            generation_upload_status=?, possible_username_pairs=?,
                            date_last_used=?
                        WHERE origin_url=? AND username_value=?
                        """,
                        (
                            row["action_url"], row["username_element"],
                            row["password_element"], row["password_value"],
                            row["submit_element"], row["signon_realm"],
                            row["date_created"], row["blacklisted_by_user"],
                            row["scheme"], row["password_type"], row["times_used"],
                            row["form_data"], row["date_synced"], row["display_name"],
                            row["icon_url"], row["federation_url"], row["skip_zero_click"],
                            row["generation_upload_status"], row["possible_username_pairs"],
                            row["date_last_used"],
                            origin_url, username_value,
                        ),
                    )
                # else: existing row is newer or equal — leave it alone (no-op).
        dst.execute("COMMIT")
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        try:
            dst.execute("ROLLBACK")
        except Exception:
            pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


def import_into_profile(shared_db_path: str, target_login_data_path: str) -> None:
    """Merge shared store rows INTO *target_login_data_path* (a profile's Login Data).

    Backup-first: a timestamped copy is always written before any modification.
    Only touches missing/staler rows — never clobbers a fresher live store row.
    os_crypt BLOBs are copied verbatim — never decrypted.

    Silently skips (no raise) when:
      - shared DB is absent
      - target path is not writable
      - backup cannot be written (fails closed — skip rather than corrupt)
    """
    if not os.path.isfile(shared_db_path):
        return

    # Always back up the target before modifying it.
    if os.path.isfile(target_login_data_path):
        bak = backup_login_data(target_login_data_path)
        if bak is None:
            # Backup failed — fail closed (do not touch the target).
            return

    # Read all rows from the shared store.
    src = _open_db(shared_db_path, read_only=True)
    if src is None:
        return
    try:
        rows = _fetch_login_rows(src)
    finally:
        try:
            src.close()
        except Exception:
            pass

    if not rows:
        return

    # Open (create if absent) the target.
    try:
        target_dir = os.path.dirname(target_login_data_path)
        if target_dir:
            os.makedirs(target_dir, exist_ok=True)
        dst = sqlite3.connect(target_login_data_path, timeout=5.0,
                              isolation_level=None,
                              check_same_thread=False)
        dst.row_factory = sqlite3.Row
    except (sqlite3.OperationalError, OSError):
        return

    try:
        # Ensure the logins table exists (a brand-new profile has no Login Data yet).
        # With isolation_level=None (autocommit), DDL is committed automatically —
        # do NOT issue an explicit COMMIT here (that raises OperationalError when
        # no transaction is open and would abort the whole try/except block).
        dst.execute(_CREATE_LOGINS_SQL)

        dst.execute("BEGIN")
        for row in rows:
            origin_url = row["origin_url"]
            username_value = row["username_value"]
            date_last_used = row["date_last_used"] or 0

            existing = dst.execute(
                "SELECT date_last_used FROM logins WHERE origin_url=? AND username_value=?",
                (origin_url, username_value),
            ).fetchone()

            if existing is None:
                dst.execute(
                    """
                    INSERT INTO logins (
                        origin_url, action_url, username_element, username_value,
                        password_element, password_value, submit_element,
                        signon_realm, date_created, blacklisted_by_user, scheme,
                        password_type, times_used, form_data, date_synced,
                        display_name, icon_url, federation_url, skip_zero_click,
                        generation_upload_status, possible_username_pairs, date_last_used
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        row["origin_url"], row["action_url"], row["username_element"],
                        row["username_value"], row["password_element"], row["password_value"],
                        row["submit_element"], row["signon_realm"], row["date_created"],
                        row["blacklisted_by_user"], row["scheme"], row["password_type"],
                        row["times_used"], row["form_data"], row["date_synced"],
                        row["display_name"], row["icon_url"], row["federation_url"],
                        row["skip_zero_click"], row["generation_upload_status"],
                        row["possible_username_pairs"], row["date_last_used"],
                    ),
                )
            else:
                existing_date = existing["date_last_used"] or 0
                if date_last_used > existing_date:
                    dst.execute(
                        """
                        UPDATE logins SET
                            action_url=?, username_element=?,
                            password_element=?, password_value=?, submit_element=?,
                            signon_realm=?, date_created=?, blacklisted_by_user=?,
                            scheme=?, password_type=?, times_used=?, form_data=?,
                            date_synced=?, display_name=?, icon_url=?,
                            federation_url=?, skip_zero_click=?,
                            generation_upload_status=?, possible_username_pairs=?,
                            date_last_used=?
                        WHERE origin_url=? AND username_value=?
                        """,
                        (
                            row["action_url"], row["username_element"],
                            row["password_element"], row["password_value"],
                            row["submit_element"], row["signon_realm"],
                            row["date_created"], row["blacklisted_by_user"],
                            row["scheme"], row["password_type"], row["times_used"],
                            row["form_data"], row["date_synced"], row["display_name"],
                            row["icon_url"], row["federation_url"], row["skip_zero_click"],
                            row["generation_upload_status"], row["possible_username_pairs"],
                            row["date_last_used"],
                            origin_url, username_value,
                        ),
                    )
        dst.execute("COMMIT")
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        try:
            dst.execute("ROLLBACK")
        except Exception:
            pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


def consolidate_profiles(profile_dirs: list, shared_db_path: str) -> None:
    """Idempotent one-time union of all profile Login Data files into *shared_db_path*.

    For each dir in *profile_dirs*, looks for ``<dir>/Default/Login Data``
    and calls union_merge() on it.  Missing paths are silently skipped.
    Running consolidate_profiles twice with the same inputs is idempotent
    (union_merge's newest-date-last-used logic ensures no double-work).

    Note: the one-time marker file guard (so this runs only once at launch)
    lives in the K5 brick (browser_pool.py).  This function is the pure merge
    primitive; the guard is the caller's responsibility.
    """
    for profile_dir in profile_dirs:
        login_data_path = os.path.join(profile_dir, "Default", "Login Data")
        if os.path.isfile(login_data_path):
            union_merge(login_data_path, shared_db_path)
