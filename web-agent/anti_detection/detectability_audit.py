"""Detectability self-audit — assert the stealth browser still presents as a
genuine human macOS Chrome and types like a person.

This module is PURE logic + JS probe strings. The MCP tool `audit_detectability`
in `mcp_server/stealth_browser.py` drives the live browser and calls the
evaluators here. Everything in this file is unit-testable without a browser.

It encodes the lessons from the 2026-06 anti-detection hardening so a future
regression (a Patchright/Chrome upgrade, a new launch flag, a reverted fix)
can never silently make us detectable before it costs an application:

- `navigator.webdriver` MUST be `false` — NOT `true` (automation) and NOT
  `undefined` (the `--disable-blink-features=AutomationControlled` over-removal,
  which also diverges from real Chrome).
- Worker-scope `webdriver` ABSENCE is CORRECT per the W3C
  `NavigatorAutomationInformation` mixin (it's on `Navigator` only, not
  `WorkerNavigator`), so a real Chrome worker also lacks it — never a failure.
- window<->worker `userAgent`/`platform`/`languages`/`hardwareConcurrency`/
  `timezone` must be identical (the consistency CreepJS actually checks).
- Typing must be key-by-key (`fill_field` -> `tier1_human_type`) with timing
  variance; an instant single-event fill on a short value is a bot tell.

Severity model: HARD failure => "detectable" => the /go gate blocks. SOFT =>
warn only. INFO => recorded context, never affects pass/fail.
"""

HARD = "hard"
SOFT = "soft"
INFO = "info"

# Short value typed key-by-key; long value (> this) is pasted (human behavior).
HUMAN_TYPE_MAX_CHARS = 150


# --------------------------------------------------------------------------- #
# JS probes (read-only; executed via Playwright _page.evaluate)
# --------------------------------------------------------------------------- #

# Consolidated fingerprint probe. Async because it round-trips a Web Worker.
# Returns a flat JSON-serializable dict. `undefined` values serialize to null.
DETECTABILITY_PROBE_JS = r"""
async () => {
  const r = {};
  // --- main-thread webdriver ---
  r.webdriver = navigator.webdriver;                         // expect false
  r.webdriver_type = typeof navigator.webdriver;             // expect 'boolean'
  r.webdriver_in_navigator = ('webdriver' in navigator);
  r.webdriver_own_on_instance = !!Object.getOwnPropertyDescriptor(navigator, 'webdriver'); // expect false (lives on prototype)
  const wdDesc = Object.getOwnPropertyDescriptor(Navigator.prototype, 'webdriver');
  r.webdriver_getter_native = wdDesc && wdDesc.get ? (''+wdDesc.get).includes('[native code]') : null;
  // --- identity / fingerprint ---
  r.ua = navigator.userAgent;
  r.ua_is_mac = /Macintosh|Mac OS X/.test(navigator.userAgent);
  r.ua_is_windows = /Windows/.test(navigator.userAgent);
  r.platform = navigator.platform;
  r.platform_is_mac = /Mac/.test(navigator.platform);
  r.ua_str_chrome_major = (navigator.userAgent.match(/Chrome\/(\d+)/) || [])[1] || null;
  try {
    const ch = await navigator.userAgentData.getHighEntropyValues(["platform","platformVersion","architecture","bitness"]);
    r.ch_platform = ch.platform; r.ch_arch = ch.architecture; r.ch_bitness = ch.bitness;
    r.ch_chrome_major = (navigator.userAgentData.brands.find(b=>/Chrome/.test(b.brand))||{}).version || null;
  } catch (e) { r.ch_platform = null; r.ch_arch = null; r.ch_chrome_major = null; }
  // --- WebGL ---
  try {
    const c = document.createElement('canvas');
    const gl = c.getContext('webgl') || c.getContext('experimental-webgl');
    if (!gl) { r.webgl_renderer = null; }
    else { const d = gl.getExtension('WEBGL_debug_renderer_info');
           r.webgl_renderer = d ? gl.getParameter(d.UNMASKED_RENDERER_WEBGL) : (gl.getParameter(gl.RENDERER) || null); }
  } catch (e) { r.webgl_renderer = null; }
  // --- automation/CDP leak globals (main) ---
  const leakRe = /cdc_|\$cdc|__webdriver|__selenium|_selenium|__nightmare|_phantom|callPhantom|domAutomation|__playwright|__puppeteer/i;
  r.cdc_main = Object.keys(window).filter(k => leakRe.test(k));
  // --- iframe scope (webdriver + leaks) ---
  try {
    const f = document.createElement('iframe'); f.style.display='none'; document.body.appendChild(f);
    r.iframe_webdriver = f.contentWindow.navigator.webdriver;
    r.iframe_platform = f.contentWindow.navigator.platform;
    r.cdc_iframe = Object.keys(f.contentWindow).filter(k => leakRe.test(k));
    f.remove();
  } catch (e) { r.iframe_webdriver = 'err'; r.cdc_iframe = []; }
  // --- worker scope round-trip (consistency is the real CreepJS check) ---
  try {
    const code = "self.onmessage=()=>postMessage({" +
      "ua:navigator.userAgent, platform:navigator.platform," +
      "langs:JSON.stringify(navigator.languages), hw:navigator.hardwareConcurrency," +
      "tz:Intl.DateTimeFormat().resolvedOptions().timeZone," +
      "webdriver:navigator.webdriver, wdIn:('webdriver' in navigator)})";
    const w = new Worker(URL.createObjectURL(new Blob([code], {type:'application/javascript'})));
    r.worker = await new Promise(res => { w.onmessage = e => res(e.data); w.postMessage(1); setTimeout(()=>res('timeout'), 2500); });
    w.terminate();
  } catch (e) { r.worker = 'err:' + e.message; }
  r.main_langs = JSON.stringify(navigator.languages);
  r.main_hw = navigator.hardwareConcurrency;
  r.main_tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  // --- display / informational ---
  r.dpr = window.devicePixelRatio;
  r.color_depth = screen.colorDepth;
  r.screen_eq_viewport = (screen.width === window.innerWidth);
  return r;
}
"""

# Inject an instrumented text input that records keystroke timing. The MCP tool
# then drives fill_field against `#__stealth_audit_input__` and reads the stream.
TYPING_RECORDER_JS = r"""
() => {
  ['__stealth_audit_input__'].forEach(id => { const e=document.getElementById(id); if(e) e.remove(); });
  const inp = document.createElement('input');
  inp.id = '__stealth_audit_input__'; inp.type = 'text';
  inp.style.position='fixed'; inp.style.top='0'; inp.style.left='0'; inp.style.zIndex='2147483647'; inp.style.opacity='0.01';
  const rec = { events: [], ts: [] };
  window.__stealthAuditRec = rec;
  const stamp = (kind) => { rec.events.push(kind); rec.ts.push(performance.now()); };
  inp.addEventListener('keydown', () => stamp('keydown'));
  inp.addEventListener('input', () => stamp('input'));
  document.body.appendChild(inp);
  return { ready: true, selector: '#__stealth_audit_input__' };
}
"""

# Read the recorded stream + compute interval stats, then clean up the node.
TYPING_READOUT_JS = r"""
() => {
  const rec = window.__stealthAuditRec || { events: [], ts: [] };
  const inputTs = rec.ts.filter((_, i) => rec.events[i] === 'input');
  const intervals = [];
  for (let i = 1; i < inputTs.length; i++) intervals.push(inputTs[i] - inputTs[i-1]);
  const mean = intervals.length ? intervals.reduce((a,b)=>a+b,0)/intervals.length : 0;
  const variance = intervals.length ? intervals.reduce((a,b)=>a+(b-mean)*(b-mean),0)/intervals.length : 0;
  const out = {
    inputEvents: inputTs.length,
    keydownEvents: rec.events.filter(e=>e==='keydown').length,
    finalValue: (document.getElementById('__stealth_audit_input__')||{}).value || '',
    intervalMean: mean,
    intervalStddev: Math.sqrt(variance),
    intervalCount: intervals.length,
  };
  const el = document.getElementById('__stealth_audit_input__'); if (el) el.remove();
  delete window.__stealthAuditRec;
  return out;
}
"""


# --------------------------------------------------------------------------- #
# Python evaluators (pure; unit-tested without a browser)
# --------------------------------------------------------------------------- #

def _check(name, ok, value, severity, note=""):
    return {"name": name, "ok": bool(ok), "value": value, "severity": severity, "note": note}


def evaluate_typing(stream: dict, via: str, value_len: int, is_long: bool = False) -> list:
    """Assert the typing was human. `stream` is TYPING_READOUT_JS output, `via`
    is fill_field's reported tier, `value_len` the chars typed.

    Long values (> HUMAN_TYPE_MAX_CHARS) are EXPECTED to paste (tier1_locator_fill)
    — a human pastes a cover letter too — so those only emit INFO.
    """
    checks = []
    stream = stream or {}
    input_events = int(stream.get("inputEvents", 0) or 0)
    stddev = float(stream.get("intervalStddev", 0) or 0)

    if is_long:
        checks.append(_check("typing_long_pastes", via in ("tier1_locator_fill", "tier1_human_type"),
                             via, INFO, "long text pastes (human); not a failure"))
        return checks

    # Short value: must use the human key-by-key path.
    checks.append(_check("typing_human_path", via == "tier1_human_type", via, HARD,
                         "fill_field must type key-by-key on short values, not instant-fill"))
    # Each character should emit its own input event — not one bulk set.
    discrete = input_events >= max(2, int(value_len * 0.5))
    checks.append(_check("typing_discrete_keystrokes", discrete,
                         f"{input_events} input events for {value_len} chars", HARD,
                         "a single bulk event = instant set = bot tell"))
    # Cadence variance (Gaussian, not robotic-uniform). Soft — low variance only warns.
    checks.append(_check("typing_timing_variance", stddev > 0.0,
                         f"interval stddev={stddev:.1f}ms", SOFT,
                         "human typing has variable inter-key timing"))
    return checks


def evaluate_audit(probe: dict, typing: list | None = None,
                   main_world: dict | None = None) -> dict:
    """Take a DETECTABILITY_PROBE_JS result (+ optional typing checks + an optional
    MAIN-world probe) and produce a verdict: {passed, hard_failures, warnings, checks,
    summary}.

    `main_world` is a dict {wd, t} read via CDP Runtime.evaluate in the MAIN world (the
    world websites see) — distinct from `probe`, which runs in Patchright's isolated world.
    They can diverge on real Chrome (see the webdriver_main_world check).
    """
    checks = []
    p = probe or {}

    # ---- webdriver: must be exactly False (not True, not None/undefined) ----
    wd = p.get("webdriver", "MISSING")
    wd_ok = (wd is False)
    if wd is True:
        wd_note = "navigator.webdriver === true (automation exposed)"
    elif wd is None:
        wd_note = "navigator.webdriver === undefined (over-removed; real Chrome reports false)"
    else:
        wd_note = "navigator.webdriver === false (matches real Chrome)"
    checks.append(_check("webdriver_is_false", wd_ok, wd, HARD, wd_note))

    # webdriver must live natively on the prototype, not as an instance own-prop
    own = p.get("webdriver_own_on_instance")
    native_getter = p.get("webdriver_getter_native")
    loc_ok = (own is False) and (native_getter in (True, None))
    checks.append(_check("webdriver_native_location", loc_ok,
                         {"own_on_instance": own, "getter_native": native_getter}, HARD,
                         "webdriver should be a native prototype getter, not an instance patch"))

    # ---- MAIN-WORLD webdriver (authoritative — what websites actually read) ----
    # `probe` above runs in Patchright's ISOLATED world; `main_world` is read via CDP
    # Runtime.evaluate in the MAIN world. On real Chrome these diverge: the
    # --disable-blink-features=AutomationControlled flag makes the main world report
    # `undefined` while the isolated patch shows `false`. Sites see the MAIN world, so the
    # gate must enforce it here. (Fixed by MAIN_WORLD_STEALTH_JS, injected via CDP — see
    # browser_pool.py / _enable_main_world_stealth in stealth_browser.py.) As of Chrome 154
    # the main world already reads a native `false`, so STEALTH_MAIN_WORLD=auto skips the patch
    # — the patch itself trips Google sign-in ("This browser or app may not be secure").
    if main_world is not None:
        mw_wd = main_world.get("wd", "MISSING")
        mw_t = main_world.get("t")
        mw_ok = (mw_wd is False) and (mw_t == "boolean")
        if mw_t == "undefined" or mw_wd is None:
            mw_note = ("MAIN-world navigator.webdriver === undefined — websites see this; "
                       "real Chrome reports false (main-world patch not applied)")
        elif mw_wd is True:
            mw_note = "MAIN-world navigator.webdriver === true (automation exposed to websites)"
        else:
            mw_note = "MAIN-world navigator.webdriver === false (matches real Chrome — what sites see)"
        checks.append(_check("webdriver_main_world", mw_ok,
                             {"webdriver": mw_wd, "typeof": mw_t}, HARD, mw_note))

    # ---- UA <-> platform agreement ----
    ua_mac = p.get("ua_is_mac"); plat_mac = p.get("platform_is_mac")
    ua_win = p.get("ua_is_windows")
    if ua_mac is not None and plat_mac is not None:
        agree = (bool(ua_mac) == bool(plat_mac)) and not (ua_win and plat_mac)
        checks.append(_check("ua_platform_agree", agree,
                             {"ua_is_mac": ua_mac, "platform": p.get("platform")}, HARD,
                             "User-Agent OS must match navigator.platform"))

    # ---- UA string Chrome version <-> Client-Hints version ----
    ua_v = p.get("ua_str_chrome_major"); ch_v = p.get("ch_chrome_major")
    if ua_v and ch_v:
        checks.append(_check("ua_ch_version_agree", str(ua_v) == str(ch_v),
                             {"ua": ua_v, "client_hints": ch_v}, HARD,
                             "UA-string Chrome major must equal Client-Hints brand version"))

    # ---- WebGL present + arch agreement ----
    rend = p.get("webgl_renderer")
    checks.append(_check("webgl_present", bool(rend), rend, HARD,
                         "real Chrome always exposes a WebGL renderer (null = --disable-gpu / headless tell)"))
    arch = p.get("ch_arch")
    if rend and arch:
        apple = "Apple" in str(rend)
        if ua_mac is False:
            # Non-mac UA: arm + a non-Apple GPU is genuine (e.g. Raspberry Pi = arm + Broadcom V3D,
            # Windows-on-ARM = arm + Qualcomm Adreno). Only an Apple GPU off-mac is a contradiction.
            arch_ok = not apple
        else:
            arch_ok = (apple == (arch == "arm"))
        checks.append(_check("webgl_arch_agree", arch_ok, {"renderer": rend, "arch": arch}, HARD,
                             "GPU vendor must match CPU architecture (mac: Apple GPU <-> arm64; "
                             "elsewhere: no Apple GPU)"))

    # ---- CDP / automation leak globals ----
    checks.append(_check("no_cdc_main", len(p.get("cdc_main", []) or []) == 0, p.get("cdc_main"), HARD,
                         "no Selenium/Puppeteer/Playwright/cdc_ globals on window"))
    if isinstance(p.get("cdc_iframe"), list):
        checks.append(_check("no_cdc_iframe", len(p.get("cdc_iframe")) == 0, p.get("cdc_iframe"), HARD,
                             "no automation globals leak into iframe scope"))

    # ---- window <-> worker consistency (the real CreepJS worker check) ----
    wk = p.get("worker")
    if isinstance(wk, dict):
        # Compare each dimension; surface EXACTLY which one(s) mismatch (was opaque before).
        _pairs = {
            "ua": (wk.get("ua"), p.get("ua")),
            "platform": (wk.get("platform"), p.get("platform")),
            "langs": (wk.get("langs"), p.get("main_langs")),
            "hw": (wk.get("hw"), p.get("main_hw")),
            "tz": (wk.get("tz"), p.get("main_tz")),
        }
        mismatched = {k: {"worker": v[0], "main": v[1]} for k, v in _pairs.items() if v[0] != v[1]}
        same = not mismatched
        checks.append(_check("worker_consistency", same,
                             ({"mismatched": mismatched} if mismatched
                              else {"worker_ua": wk.get("ua"), "main_ua": p.get("ua")}), HARD,
                             "Web Worker UA/platform/langs/hw/timezone must match the main thread"))
        # Worker webdriver ABSENCE is correct per spec — recorded as a passing INFO, never a fail.
        wk_wd_absent = (wk.get("wdIn") is False) or (wk.get("webdriver") is None)
        checks.append(_check("worker_webdriver_absent_ok", True, wk_wd_absent, INFO,
                             "worker webdriver absent = correct (NavigatorAutomationInformation is Navigator-only)"))
    else:
        checks.append(_check("worker_consistency", False, wk, SOFT,
                             "worker probe failed/timed out; could not verify consistency"))

    # ---- informational display signals ----
    checks.append(_check("display_dpr", True, p.get("dpr"), INFO, "Retina=2 / external monitor=1 (both human)"))
    checks.append(_check("display_color_depth", True, p.get("color_depth"), INFO, "30=wide-gamut Mac / 24=external"))

    # ---- fold in typing checks ----
    if typing:
        checks.extend(typing)

    hard_failures = [c for c in checks if c["severity"] == HARD and not c["ok"]]
    warnings = [c for c in checks if c["severity"] == SOFT and not c["ok"]]
    passed = len(hard_failures) == 0
    green = sum(1 for c in checks if c["ok"])
    summary = (f"{'PASS' if passed else 'DETECTABLE'} — {green}/{len(checks)} checks green, "
               f"{len(hard_failures)} hard failure(s), {len(warnings)} warning(s)")
    return {
        "passed": passed,
        "hard_failures": hard_failures,
        "warnings": warnings,
        "checks": checks,
        "summary": summary,
    }
