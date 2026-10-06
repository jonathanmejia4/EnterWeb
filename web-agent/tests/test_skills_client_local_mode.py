"""skills_client: local-only mode (ENTERJOBS_DEV_LOCAL_SKILLS=1) must win over the cache and
must never fall through to the network branch.

Regression coverage for the Pi fully-local story (2026-10-05 LOCAL-SKILLS repair): a fresh OR
stale cache entry must not shadow a live edit to the on-disk skill file, a foreign-owned (e.g.
root) cache file must not crash the fetch, and a key happening to be configured must not cause
local mode to attempt a network call.
"""
import importlib

import pytest


@pytest.fixture
def sc(tmp_path, monkeypatch):
    """Fresh skills_client module, isolated cache dir + local skills dir per test."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    monkeypatch.setenv("ENTERJOBS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ENTERJOBS_DEV_LOCAL_SKILLS", "1")
    monkeypatch.setenv("ENTERJOBS_SKILLS_LOCAL_DIR", str(skills_dir))
    monkeypatch.delenv("ENTERJOBS_API_URL", raising=False)
    monkeypatch.delenv("ENTERJOBS_SKILLS_API_URL", raising=False)
    monkeypatch.delenv("ENTERJOBS_API_KEY", raising=False)
    import mcp_server.skills_client as mod
    importlib.reload(mod)
    return mod


def _write_skill(sc, name: str, text: str):
    (sc._local_skills_dir() / f"{name}.md").write_text(text, encoding="utf-8")


def test_local_wins_even_with_a_fresh_cache(sc):
    """A fresh (unexpired) cache entry must not shadow the on-disk file in local mode."""
    _write_skill(sc, "do", "version one")
    r1 = sc.fetch_skill_cached("do")
    assert r1["source"] == "local"

    # Cache now holds "version one" and is fresh (not stale) -- edit the on-disk skill
    # and confirm the NEXT fetch still reflects the edit instead of returning the cache.
    _write_skill(sc, "do", "version two, edited")
    r2 = sc.fetch_skill_cached("do")
    assert r2["source"] == "local"
    assert r2["preview"] == "version two, edited"


def test_local_wins_over_a_foreign_owned_unwritable_cache(sc, monkeypatch):
    """A cache file this process cannot rewrite (simulating a root-owned leftover) must
    not crash fetch_skill_cached and must not prevent source=='local'."""
    _write_skill(sc, "do", "the real content")
    sc.fetch_skill_cached("do")  # populate the cache once

    def _boom(*a, **k):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(sc, "_write_cache", _boom)
    r = sc.fetch_skill_cached("do")
    assert r["source"] == "local"
    assert r["preview"] == "the real content"


def test_missing_skill_in_local_mode_is_a_clean_error_no_network_attempted(sc, monkeypatch):
    """A key being present must NOT cause local mode to fall through to httpx.get."""
    monkeypatch.setenv("ENTERJOBS_API_KEY", "zk_dummy_should_be_ignored")

    def _boom(*a, **k):
        raise AssertionError("local mode must never call the network")

    import httpx
    monkeypatch.setattr(httpx, "get", _boom)

    r = sc.fetch_skill_cached("nonexistent")
    assert "error" in r
    assert "local-only mode" in r["error"]


def test_stale_cache_served_when_no_local_file_exists(sc):
    """No on-disk file for this name, but a prior (now-stale) cache entry exists: serve it
    instead of erroring outright."""
    _write_skill(sc, "temp", "will be removed")
    r = sc.fetch_skill_cached("temp")
    assert r["source"] == "local"

    (sc._local_skills_dir() / "temp.md").unlink()
    r2 = sc.fetch_skill_cached("temp")
    assert r2["source"] == "cache_stale"
