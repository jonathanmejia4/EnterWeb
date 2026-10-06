"""_local_arsenal: markdown seeding — idempotent, offline, source-tagged.

Covers the Pi fully-local story: an empty on-device arsenal.db gets populated from the
on-disk arsenal markdown (no network, no server), repeated calls never duplicate rows,
and the normal query/append/record_attempt flow still works against seeded + organic rows.
"""
import importlib
import sqlite3

import pytest

MD = """# Custom Form Arsenal

## Section One — a generic ladder
Some technique text for section one.

### Section One sub-rung
A nested rung with its own technique text.

## SAP SuccessFactors (career5.successfactors.eu — many enterprises)
Portal-specific technique text mentioning the host.
"""


@pytest.fixture
def la(tmp_path, monkeypatch):
    md_path = tmp_path / "ARSENAL.md"
    md_path.write_text(MD, encoding="utf-8")
    monkeypatch.setenv("ARSENAL_DB", str(tmp_path / "arsenal.db"))
    monkeypatch.setenv("ARSENAL_MD", str(md_path))
    import mcp_server._local_arsenal as mod
    importlib.reload(mod)
    return mod


def _row_count(la):
    c = sqlite3.connect(str(la._db_path()))
    try:
        return c.execute("SELECT COUNT(*) FROM arsenal_arms").fetchone()[0]
    finally:
        c.close()


def test_seeds_from_markdown_on_first_use(la):
    r = la.query_arsenal("form_ladder")
    assert r["count"] == 3  # the two top-level sections + the one nested sub-rung
    problems = {e["problem"] for e in r["entries"]}
    assert "Section One — a generic ladder" in problems
    assert any("SuccessFactors" in p for p in problems)


def test_portal_type_extracted_from_heading(la):
    r = la.query_arsenal("form_ladder", portal_type="career5.successfactors.eu")
    assert r["count"] >= 1
    assert any(e["portal_type"] == "career5.successfactors.eu" for e in r["entries"])


def test_reseeding_is_idempotent(la):
    la.query_arsenal("form_ladder")
    first = _row_count(la)
    la.query_arsenal("form_ladder")
    la.query_arsenal("form_ladder")
    assert _row_count(la) == first


def test_missing_markdown_file_seeds_nothing_and_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("ARSENAL_DB", str(tmp_path / "arsenal.db"))
    monkeypatch.setenv("ARSENAL_MD", str(tmp_path / "does-not-exist.md"))
    import mcp_server._local_arsenal as mod
    importlib.reload(mod)
    r = mod.query_arsenal("form_ladder")
    assert r["count"] == 0
    assert r.get("entries") == []


def test_append_and_record_attempt_roundtrip_alongside_seed(la):
    la.query_arsenal("form_ladder")  # triggers seeding
    seeded_count = _row_count(la)
    saved = la.append_arsenal("form_ladder", "my new problem", "my new technique",
                              portal_type="example.com", self_confidence=0.9)
    assert saved["status"] == "saved_local"
    arm_key = saved["arm_key"]
    assert _row_count(la) == seeded_count + 1

    rec = la.record_attempt(arm_key, succeeded=True, contributed_to_success=True)
    assert rec["status"] == "recorded_local"

    r = la.query_arsenal("form_ladder", portal_type="example.com")
    mine = [e for e in r["entries"] if e["arm_key"] == arm_key]
    assert len(mine) == 1
    assert mine[0]["attempts"] == 2  # append() seeds attempts=1, record_attempt adds 1
    assert mine[0]["successes"] == 2


def test_record_attempt_on_a_nonexistent_id_is_honest_not_recorded(la):
    """Regression: record_attempt('local:999999') must NOT report 'recorded_local' when
    the UPDATE matched zero rows -- that would silently lie about having saved feedback
    for a technique that was never touched."""
    rec = la.record_attempt("local:999999", succeeded=True)
    assert rec["status"] == "not_found"
    assert rec["status"] != "recorded_local"
