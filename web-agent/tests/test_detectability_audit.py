"""Unit tests for the detectability self-audit assertion engine.

Pure logic — no browser. These prove the /go stealth gate would catch a real
regression in BOTH dimensions (fingerprint + typing) before it costs an
application, and that the known-OK states (worker webdriver absence, long-text
paste, external-monitor DPR) never false-fail.
"""
import copy
import pytest

from anti_detection.detectability_audit import (
    evaluate_audit, evaluate_typing, HARD, SOFT, INFO,
)

_MAC_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"

GOOD_PROBE = {
    "webdriver": False, "webdriver_type": "boolean", "webdriver_in_navigator": True,
    "webdriver_own_on_instance": False, "webdriver_getter_native": True,
    "ua": _MAC_UA, "ua_is_mac": True, "ua_is_windows": False,
    "platform": "MacIntel", "platform_is_mac": True,
    "ua_str_chrome_major": "149", "ch_chrome_major": "149", "ch_arch": "arm", "ch_platform": "macOS",
    "webgl_renderer": "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)",
    "cdc_main": [], "cdc_iframe": [], "iframe_webdriver": False,
    "worker": {"ua": _MAC_UA, "platform": "MacIntel", "langs": '["en-US"]', "hw": 8,
               "tz": "America/Chicago", "webdriver": None, "wdIn": False},
    "main_langs": '["en-US"]', "main_hw": 8, "main_tz": "America/Chicago",
    "dpr": 2, "color_depth": 30, "screen_eq_viewport": False,
}


def _failed_names(verdict):
    return {c["name"] for c in verdict["hard_failures"]}


def test_good_probe_passes():
    v = evaluate_audit(copy.deepcopy(GOOD_PROBE))
    assert v["passed"] is True
    assert v["hard_failures"] == []


def test_webdriver_true_fails():
    p = copy.deepcopy(GOOD_PROBE); p["webdriver"] = True
    v = evaluate_audit(p)
    assert v["passed"] is False
    assert "webdriver_is_false" in _failed_names(v)


def test_webdriver_undefined_fails():
    # undefined serializes to None; real Chrome reports false, so None is a tell.
    p = copy.deepcopy(GOOD_PROBE); p["webdriver"] = None
    v = evaluate_audit(p)
    assert v["passed"] is False
    assert "webdriver_is_false" in _failed_names(v)


def test_webdriver_instance_patch_fails():
    p = copy.deepcopy(GOOD_PROBE); p["webdriver_own_on_instance"] = True
    v = evaluate_audit(p)
    assert "webdriver_native_location" in _failed_names(v)


def test_worker_webdriver_absence_not_flagged():
    # The whole point: worker webdriver absent == correct, must never hard-fail.
    v = evaluate_audit(copy.deepcopy(GOOD_PROBE))
    assert v["passed"] is True
    info = {c["name"]: c for c in v["checks"]}
    assert info["worker_webdriver_absent_ok"]["severity"] == INFO
    assert info["worker_webdriver_absent_ok"]["ok"] is True


def test_worker_ua_mismatch_fails():
    p = copy.deepcopy(GOOD_PROBE)
    p["worker"]["ua"] = "Mozilla/5.0 (Windows NT 10.0) Chrome/145.0.0.0"
    v = evaluate_audit(p)
    assert v["passed"] is False
    assert "worker_consistency" in _failed_names(v)


def test_cdc_leak_fails():
    p = copy.deepcopy(GOOD_PROBE); p["cdc_main"] = ["cdc_adoQpoasnfa76pfcZLmcfl_Array"]
    v = evaluate_audit(p)
    assert "no_cdc_main" in _failed_names(v)


def test_webgl_null_fails():
    p = copy.deepcopy(GOOD_PROBE); p["webgl_renderer"] = None
    v = evaluate_audit(p)
    assert "webgl_present" in _failed_names(v)


def test_windows_ua_on_mac_fails():
    # The exact contradiction the fingerprint fix removed.
    p = copy.deepcopy(GOOD_PROBE)
    p["ua_is_mac"] = False; p["ua_is_windows"] = True  # platform stays MacIntel
    v = evaluate_audit(p)
    assert "ua_platform_agree" in _failed_names(v)


def test_ua_ch_version_mismatch_fails():
    p = copy.deepcopy(GOOD_PROBE); p["ua_str_chrome_major"] = "145"  # CH still 149
    v = evaluate_audit(p)
    assert "ua_ch_version_agree" in _failed_names(v)


def test_webgl_arch_mismatch_fails():
    p = copy.deepcopy(GOOD_PROBE); p["ch_arch"] = "x86"  # Apple GPU but x86 arch
    v = evaluate_audit(p)
    assert "webgl_arch_agree" in _failed_names(v)


# ---- typing ----

def test_typing_human_path_passes():
    stream = {"inputEvents": 18, "keydownEvents": 18, "intervalStddev": 24.0, "intervalCount": 17}
    checks = evaluate_typing(stream, via="tier1_human_type", value_len=18)
    hard_fail = [c for c in checks if c["severity"] == HARD and not c["ok"]]
    assert hard_fail == []


def test_typing_instant_fill_regression_fails():
    # If someone reverts Tier 1 to instant locator.fill on a short value -> tell.
    stream = {"inputEvents": 1, "keydownEvents": 0, "intervalStddev": 0.0, "intervalCount": 0}
    checks = evaluate_typing(stream, via="tier1_locator_fill", value_len=18)
    hard_fail = {c["name"] for c in checks if c["severity"] == HARD and not c["ok"]}
    assert "typing_human_path" in hard_fail
    assert "typing_discrete_keystrokes" in hard_fail


def test_typing_single_bulk_event_fails():
    stream = {"inputEvents": 1, "intervalStddev": 0.0, "intervalCount": 0}
    checks = evaluate_typing(stream, via="tier1_human_type", value_len=20)
    hard_fail = {c["name"] for c in checks if c["severity"] == HARD and not c["ok"]}
    assert "typing_discrete_keystrokes" in hard_fail


def test_typing_zero_variance_warns_not_fails():
    stream = {"inputEvents": 18, "intervalStddev": 0.0, "intervalCount": 17}
    checks = evaluate_typing(stream, via="tier1_human_type", value_len=18)
    var = next(c for c in checks if c["name"] == "typing_timing_variance")
    assert var["severity"] == SOFT and var["ok"] is False
    hard_fail = [c for c in checks if c["severity"] == HARD and not c["ok"]]
    assert hard_fail == []  # variance is only a warning


def test_typing_long_value_pastes_is_info():
    # Long text pasting is human behavior -> INFO only, never a failure.
    checks = evaluate_typing({"inputEvents": 1}, via="tier1_locator_fill", value_len=400, is_long=True)
    assert all(c["severity"] == INFO for c in checks)
    hard_fail = [c for c in checks if c["severity"] == HARD and not c["ok"]]
    assert hard_fail == []


def test_audit_folds_in_typing_failures():
    typing = evaluate_typing({"inputEvents": 1}, via="tier1_locator_fill", value_len=18)
    v = evaluate_audit(copy.deepcopy(GOOD_PROBE), typing=typing)
    assert v["passed"] is False  # clean fingerprint but typing regressed -> overall DETECTABLE
    assert "typing_human_path" in _failed_names(v)


# ---- arm64 Linux (Raspberry Pi / Chromium) — the arch rule must not assume "arm => Apple GPU" ----
_PI_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"


def _linux_arm_probe(renderer):
    p = copy.deepcopy(GOOD_PROBE)
    p.update({"ua": _PI_UA, "ua_is_mac": False, "ua_is_windows": False,
              "platform": "Linux aarch64", "platform_is_mac": False,
              "ch_arch": "arm", "ch_platform": "Linux", "webgl_renderer": renderer})
    p["worker"] = dict(p["worker"], ua=_PI_UA, platform="Linux aarch64")
    return p


def test_arm_linux_broadcom_gpu_is_not_an_arch_mismatch():
    v = evaluate_audit(_linux_arm_probe("ANGLE (Broadcom, V3D 7.1.10.2, OpenGL ES 3.1 Mesa 25.0.7)"))
    assert "webgl_arch_agree" not in _failed_names(v)


def test_apple_gpu_on_linux_still_fails():
    v = evaluate_audit(_linux_arm_probe("ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"))
    assert "webgl_arch_agree" in _failed_names(v)
