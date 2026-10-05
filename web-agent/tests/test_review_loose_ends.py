# Regression tests for the two loose ends from the 2026-10-04 sync review:
#   (1) a named profile now takes the cross-process .ej_lease (not just SingletonLock);
#   (2) the legacy <data_dir>/cookies_snapshot.json is consumed once (renamed .migrated),
#       not re-imported into every profile that has no snapshot yet.
# Neither test launches Chrome or touches the network.
import asyncio
import json
import os
import subprocess
import sys
import types

import pytest

_MCP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mcp_server")
if _MCP not in sys.path:
    sys.path.insert(0, _MCP)


class _StopBeforeLaunch(Exception):
    pass


def _pool_for_named(monkeypatch, named_dir):
    from anti_detection import browser_pool as bp
    fake_proxy = types.ModuleType("anti_detection.mysterium_proxy")
    fake_proxy.get_dynamic_proxy_url = lambda: None
    monkeypatch.setitem(sys.modules, "anti_detection.mysterium_proxy", fake_proxy)
    pool = bp.BrowserPool()
    pool._playwright = object()  # skip starting a real Playwright driver
    pool._requested_profile_dir = str(named_dir)
    pool._requested_profile_name = "t-lease"

    def _no_launch(*_a, **_k):
        raise _StopBeforeLaunch()
    monkeypatch.setattr(pool, "_build_launch_config", _no_launch)
    return pool


def test_named_profile_refuses_dir_leased_by_live_sibling(tmp_path, monkeypatch):
    named = tmp_path / "t-lease"
    named.mkdir()
    sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (named / ".ej_lease").write_text(str(sibling.pid))
        pool = _pool_for_named(monkeypatch, named)
        with pytest.raises(RuntimeError, match=r"\.ej_lease"):
            asyncio.run(pool._ensure_persistent_chrome_context())
        assert (named / ".ej_lease").read_text().strip() == str(sibling.pid)  # not seized
    finally:
        sibling.kill()
        sibling.wait()


def test_named_profile_claims_lease_and_records_it(tmp_path, monkeypatch):
    named = tmp_path / "t-lease"
    named.mkdir()
    pool = _pool_for_named(monkeypatch, named)
    with pytest.raises(_StopBeforeLaunch):
        asyncio.run(pool._ensure_persistent_chrome_context())
    assert (named / ".ej_lease").read_text().strip() == str(os.getpid())
    assert pool._leased_profile_dir == os.path.realpath(str(named))


def test_legacy_cookie_snapshot_consumed_once(tmp_path, monkeypatch):
    import stealth_browser as sb

    legacy = tmp_path / "cookies_snapshot.json"
    legacy.write_text(json.dumps([{"name": "c", "value": "v", "domain": ".example.com", "path": "/"}]))
    added = []

    class _Ctx:
        async def add_cookies(self, cookies):
            added.append(len(cookies))

    monkeypatch.setattr(sb, "_SESSION_CACHE_DIR", tmp_path)
    monkeypatch.setattr(sb, "_context", _Ctx())
    # Profile A has no per-profile snapshot -> imports the legacy one, which is consumed.
    monkeypatch.setattr(sb, "_COOKIE_SNAPSHOT_PATH", tmp_path / "profA" / "cookies_snapshot.json")
    assert asyncio.run(sb._restore_cookies_from_disk()) == 1
    assert not legacy.exists()
    assert (tmp_path / "cookies_snapshot.json.migrated").exists()
    # Profile B (also no snapshot) must NOT get the same legacy identity.
    monkeypatch.setattr(sb, "_COOKIE_SNAPSHOT_PATH", tmp_path / "profB" / "cookies_snapshot.json")
    assert asyncio.run(sb._restore_cookies_from_disk()) == 0
    assert added == [1]
