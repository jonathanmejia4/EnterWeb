"""Local, on-device arsenal backend (SQLite) — the OFFLINE twin of arsenal_client's
remote API.

Active whenever ARSENAL_LOCAL is truthy (set in this project's .mcp.json). Stores
learned form-fighting tactics in a real local file so the agent improves on THIS
machine, independent of any server. This is the "actual arsenal files, not just the
served API" backend.

Tables (created on first use):
  arsenal_arms(id, category, portal_type, problem, technique, attempts, successes,
               contributed, self_confidence, created_at, last_used_at, source)

The arm_key returned by query_arsenal is "local:<id>", which record_attempt parses.

Markdown seeding (added for fully-offline Pi installs, 2026-10-05): on first use, if the
table is empty and an arsenal markdown file is on disk (ARSENAL_MD env, or the project's
arsenal/CUSTOM_FORM_ARSENAL.md default), its `##`/`###` sections are parsed into rows so
query_arsenal has real content to return even before any live run has recorded an attempt.
Idempotent: seeded rows are tagged `source='md_seed:v1'`; a connection that already sees
ANY such row skips re-seeding (safe to call on every startup, never duplicates).
"""
import os
import re
import sqlite3
import time
from pathlib import Path

_SEED_TAG = "md_seed:v1"


def _db_path() -> Path:
    p = os.getenv("ARSENAL_DB")
    if p:
        return Path(os.path.expanduser(p))
    # Fallback: <project>/arsenal/arsenal.db  (sibling of web-agent/)
    return Path(__file__).resolve().parents[2] / "arsenal" / "arsenal.db"


def _md_path() -> "Path | None":
    p = os.getenv("ARSENAL_MD")
    if p:
        cand = Path(os.path.expanduser(p))
    else:
        cand = Path(__file__).resolve().parents[2] / "arsenal" / "CUSTOM_FORM_ARSENAL.md"
    return cand if cand.is_file() else None


_PORTAL_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}")


def _parse_sections(text: str):
    """Split the arsenal markdown on every `## ` / `### ` heading line. Each heading
    becomes one (problem, portal_type, body) tuple; body runs until the next heading
    of either level (so a `###` nested under a `##` gets its own focused entry, and the
    parent `##` entry keeps only its own lead-in text — simple, deterministic, cheap)."""
    lines = text.splitlines()
    heads = [i for i, ln in enumerate(lines) if re.match(r"^#{2,3}\s+\S", ln)]
    sections = []
    for idx, start in enumerate(heads):
        end = heads[idx + 1] if idx + 1 < len(heads) else len(lines)
        title = re.sub(r"^#{2,3}\s+", "", lines[start]).strip()
        body = "\n".join(lines[start + 1:end]).strip()
        if not body:
            continue
        m = _PORTAL_RE.search(title)
        portal_type = m.group(0) if m else None
        sections.append((title, portal_type, body))
    return sections


def _seed_from_markdown(c: sqlite3.Connection) -> None:
    """Best-effort, idempotent. Never raises — a seeding failure must not break
    query/append/record, it just means the DB stays empty until a real run populates it."""
    try:
        already = c.execute(
            "SELECT 1 FROM arsenal_arms WHERE source = ? LIMIT 1", (_SEED_TAG,)
        ).fetchone()
        if already:
            return
        md = _md_path()
        if md is None:
            return
        text = md.read_text(encoding="utf-8", errors="replace")
        sections = _parse_sections(text)
        if not sections:
            return
        now = time.time()
        rows = [
            ("form_ladder", portal_type, title, body, now, now, _SEED_TAG)
            for title, portal_type, body in sections
        ]
        c.executemany(
            """INSERT INTO arsenal_arms
               (category, portal_type, problem, technique, attempts, successes,
                contributed, created_at, last_used_at, source)
               VALUES (?, ?, ?, ?, 0, 0, 0, ?, ?, ?)""",
            [(cat, pt, title, body, ca, lu, src)
             for (cat, pt, title, body, ca, lu, src) in rows],
        )
        c.commit()
    except Exception:
        pass  # best-effort; absence of seed data just means an emptier arsenal


def _conn() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path), timeout=10.0)
    c.row_factory = sqlite3.Row
    c.execute(
        """CREATE TABLE IF NOT EXISTS arsenal_arms (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            category        TEXT NOT NULL,
            portal_type     TEXT,
            problem         TEXT,
            technique       TEXT NOT NULL,
            attempts        INTEGER NOT NULL DEFAULT 0,
            successes       INTEGER NOT NULL DEFAULT 0,
            contributed     INTEGER NOT NULL DEFAULT 0,
            self_confidence REAL,
            created_at      REAL,
            last_used_at    REAL
        )"""
    )
    c.execute(
        "CREATE INDEX IF NOT EXISTS idx_arms_cat ON arsenal_arms(category, portal_type)"
    )
    try:  # migration for installs created before the `source` column existed
        c.execute("ALTER TABLE arsenal_arms ADD COLUMN source TEXT")
    except sqlite3.OperationalError:
        pass
    _seed_from_markdown(c)
    return c


def query_arsenal(category: str, portal_type: str = None, limit: int = 10) -> dict:
    """Top local techniques for (category[, portal_type]), ranked by success rate
    then attempts (greedy-exploit). Never raises."""
    try:
        c = _conn()
        if portal_type:
            rows = c.execute(
                """SELECT * FROM arsenal_arms
                   WHERE category=? AND (portal_type=? OR portal_type IS NULL)
                   ORDER BY (CAST(successes AS REAL)/MAX(attempts,1)) DESC, attempts DESC
                   LIMIT ?""",
                (category, portal_type, limit),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT * FROM arsenal_arms WHERE category=?
                   ORDER BY (CAST(successes AS REAL)/MAX(attempts,1)) DESC, attempts DESC
                   LIMIT ?""",
                (category, limit),
            ).fetchall()
        c.close()
        entries = [
            {
                "arm_key": f"local:{r['id']}",
                "category": r["category"],
                "portal_type": r["portal_type"],
                "problem": r["problem"],
                "technique": r["technique"],
                "attempts": r["attempts"],
                "successes": r["successes"],
                "success_rate": round(r["successes"] / max(r["attempts"], 1), 3),
            }
            for r in rows
        ]
        return {"entries": entries, "count": len(entries), "source": "local"}
    except Exception as e:
        return {"entries": [], "count": 0, "warning": f"local arsenal read failed ({type(e).__name__})"}


def append_arsenal(category: str, problem: str, technique: str, portal_type: str = None,
                   payload_json: dict = None, self_confidence: float = None) -> dict:
    """Insert a newly-discovered technique. Seeds attempts=1, successes=1 (the
    discovering run counts as its first win). Returns the new arm_key."""
    try:
        c = _conn()
        now = time.time()
        cur = c.execute(
            """INSERT INTO arsenal_arms
               (category, portal_type, problem, technique, attempts, successes,
                self_confidence, created_at, last_used_at)
               VALUES (?,?,?,?,1,1,?,?,?)""",
            (category, portal_type, problem, technique, self_confidence, now, now),
        )
        c.commit()
        arm_id = cur.lastrowid
        c.close()
        return {"status": "saved_local", "arm_key": f"local:{arm_id}", "source": "local"}
    except Exception as e:
        return {"status": "error", "warning": f"local arsenal write failed ({type(e).__name__})"}


def record_attempt(arm_key: str, succeeded: bool, contributed_to_success: bool = False,
                   runtime_seconds: float = None, failure_reason: str = None,
                   category: str = None, portal_type: str = None) -> dict:
    """Update an arm's bandit counters. arm_key is 'local:<id>'."""
    try:
        if not str(arm_key).startswith("local:"):
            return {"status": "skipped", "warning": "not a local arm_key"}
        arm_id = int(str(arm_key).split(":", 1)[1])
        c = _conn()
        cur = c.execute(
            """UPDATE arsenal_arms
               SET attempts = attempts + 1,
                   successes = successes + ?,
                   contributed = contributed + ?,
                   last_used_at = ?
               WHERE id = ?""",
            (1 if succeeded else 0, 1 if contributed_to_success else 0, time.time(), arm_id),
        )
        matched = cur.rowcount
        c.commit()
        c.close()
        # Honesty check: an arm_key for a row that doesn't (or no longer) exist must
        # NOT be reported as recorded — rowcount==0 means the UPDATE touched nothing.
        if matched == 0:
            return {"status": "not_found", "warning": f"no local arm with id {arm_id}"}
        return {"status": "recorded_local", "source": "local"}
    except Exception as e:
        return {"status": "error", "warning": f"local arsenal update failed ({type(e).__name__})"}
