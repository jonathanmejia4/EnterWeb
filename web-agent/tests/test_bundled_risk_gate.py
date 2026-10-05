"""RC-6 bundled-Chromium risk gate: default ABORT, explicit/env opt-in proceeds flagged-degraded."""
import pytest

from anti_detection import browser_pool as bp


def _pool():
    p = bp.BrowserPool()
    p._launch_provenance_detail = {"channel": "chromium", "version": "test"}
    return p


def test_real_chrome_is_never_gated(monkeypatch):
    monkeypatch.delenv("STEALTH_ACCEPT_BUNDLED_CHROMIUM", raising=False)
    _pool()._gate_bundled_risk(False, False)


def test_bundled_without_opt_in_raises(monkeypatch):
    monkeypatch.delenv("STEALTH_ACCEPT_BUNDLED_CHROMIUM", raising=False)
    with pytest.raises(bp.BundledChromiumRiskError):
        _pool()._gate_bundled_risk(True, False)


def test_bundled_with_env_opt_in_proceeds(monkeypatch):
    monkeypatch.setenv("STEALTH_ACCEPT_BUNDLED_CHROMIUM", "1")
    _pool()._gate_bundled_risk(True, False)
