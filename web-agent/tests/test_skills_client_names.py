"""skills_client: `name` must be rejected BEFORE any filesystem access.

Regression coverage for the 2026-10-05 Round-2 hardening fix: `fetch_skill_cached("../../../../tmp/x")`
previously served `/tmp/x.md` and wrote `/tmp/x.json` on the Pi, because `name` was used verbatim
to build paths in `_md_path`/`_meta_path`/`_try_local` with no validation at all. The fix adds an
anchored whitelist (`^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$`) checked at the very top of
`fetch_skill_cached` (and in `wipe_ephemeral`) — before the cache, local, or network branches run.

Every "reject" case here monkeypatches Path.exists/read_text to raise, so a test only passes if
the guard truly short-circuits before any file access — a regression that removed the early
return would fail loudly (AssertionError from the patched method), not silently.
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


def _poison_filesystem(mod, monkeypatch):
    """Make any Path.exists/read_text/write_text/unlink call fail loudly, so a test only
    passes if the invalid-name guard returns before touching the filesystem at all."""
    from pathlib import Path

    def _boom(*_a, **_k):
        raise AssertionError("filesystem touched despite an invalid skill name")

    monkeypatch.setattr(Path, "exists", _boom)
    monkeypatch.setattr(Path, "read_text", _boom)
    monkeypatch.setattr(Path, "write_text", _boom)
    monkeypatch.setattr(Path, "unlink", _boom)
    monkeypatch.setattr(Path, "mkdir", _boom)


@pytest.mark.parametrize("bad_name", [
    "../x",
    "../../../../tmp/x",
    "a/../b",
    "/etc/passwd",
    "x.md", "do\n",
    "",
    "a" * 200,
    "..",
    "a/b",
    "a\\b",
])
def test_fetch_skill_cached_rejects_bad_names_with_no_file_access(sc, monkeypatch, bad_name):
    _poison_filesystem(sc, monkeypatch)
    r = sc.fetch_skill_cached(bad_name)
    assert r == {"name": bad_name, "error": "invalid skill name"}


@pytest.mark.parametrize("bad_name", [
    "../x",
    "/etc/passwd",
    "",
    "a" * 200,
])
def test_wipe_ephemeral_rejects_bad_names_with_no_file_access(sc, monkeypatch, bad_name):
    monkeypatch.setenv("ENTERJOBS_EPHEMERAL_SKILLS", "1")
    _poison_filesystem(sc, monkeypatch)
    # Must not raise (the poisoned Path methods would raise AssertionError if touched).
    sc.wipe_ephemeral(bad_name)


def test_valid_name_still_resolves_locally(sc):
    """A legitimate name must still work end-to-end after the guard is added."""
    (sc._local_skills_dir() / "do.md").write_text("the real skill body", encoding="utf-8")
    r = sc.fetch_skill_cached("do")
    assert r["source"] == "local"
    assert r["preview"] == "the real skill body"
    assert "error" not in r


@pytest.mark.parametrize("good_name", [
    "do", "a", "A1", "my-skill_2", "x" * 64,
])
def test_name_regex_accepts_valid_identifiers(sc, good_name):
    assert sc._valid_skill_name(good_name) is True


@pytest.mark.parametrize("bad_name", [
    "../x", "a/../b", "/etc/passwd", "x.md", "do\n", "", "a" * 65, "..", "a/b", "a\\b", None, 123,
])
def test_name_regex_rejects_invalid_identifiers(sc, bad_name):
    assert sc._valid_skill_name(bad_name) is False
