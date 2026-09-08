"""Unit checks (no browser) for the engine layer: web-agent/engines.

Nothing here launches a browser. It exercises the MATRIX — which automation
package (engine) can drive which binary (channel), for which need — plus the
browser_compat shim that reads the same resolution, and the two invariants that
would silently change the stealth fingerprint if they drifted:

  * `_REAL_CHROME_LOCAL` still comes from BROWSER_CHANNEL alone (never from the
    engine layer's runtime chrome -> bundled fallback), and
  * browser_pool.py has no inline cascade left — every executable reference to
    camoufox / patchright / BROWSER_ENGINE / BROWSER_CHANNEL is either a call
    into `engines` or one of two documented, byte-preserved blocks.
"""
import io, os, subprocess, sys
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache10")
sys.path.insert(0, os.path.abspath("wa_test"))

import engines
import engines.base, engines.camoufox, engines.channels, engines.patchright, engines.playwright
import hosts

R = []
def ok(n, c, x=""): R.append(bool(c)); print(("PASS " if c else "FAIL ") + n, x)

CH = engines.channels
HOST = hosts.resolve()
NATIVE = hosts.native_name()

# ── a. import hygiene: engines never drags a browser package in ──────────────
ok("every engine module imports on this OS",
   all(hasattr(m, "__file__") for m in (engines.base, engines.channels,
                                        engines.camoufox, engines.patchright, engines.playwright)))
ok("importing engines imports NO browser package (available() is a probe, not an import)",
   not any(m in sys.modules for m in ("camoufox", "patchright", "playwright")),
   [m for m in ("camoufox", "patchright", "playwright") if m in sys.modules])
ok("the engine registry is the documented cascade order",
   engines.ENGINE_ORDER == ("camoufox", "patchright", "playwright")
   and sorted(engines.ENGINES) == sorted(engines.ENGINE_ORDER))

# ── b. capabilities are the five documented flags ────────────────────────────
_CAPS = {"stealth_tier", "browser_family", "supports_channel",
         "supports_persistent_context", "supports_cdp_attach"}
for e in engines.all_engines():
    ok(f"{e.name}: capabilities() is exactly the five documented flags",
       set(e.capabilities()) == _CAPS, sorted(set(e.capabilities()) ^ _CAPS) or "")
    ok(f"{e.name}: install_hint() is a real command", bool(e.install_hint().strip()),
       e.install_hint())
ok("camoufox is firefox and serves ONLY the ephemeral need",
   engines.get("camoufox").capabilities()["browser_family"] == "firefox"
   and not engines.get("camoufox").capabilities()["supports_persistent_context"]
   and not engines.get("camoufox").capabilities()["supports_cdp_attach"])
ok("camoufox has no channel concept (bundled only)",
   engines.get("camoufox").channels() == (CH.BUNDLED,))
ok("both chromium engines accept every channel",
   engines.get("patchright").channels() == CH.ALL == engines.get("playwright").channels())

# ── c. channels: '' means bundled, and nothing is ever dropped ───────────────
ok("BROWSER_CHANNEL='' normalizes to 'bundled' and back to None for playwright",
   CH.normalize("") == CH.BUNDLED and CH.playwright_channel("") is None
   and CH.playwright_channel("chrome") == "chrome")
ok("an unset BROWSER_CHANNEL still means 'chrome'", CH.DEFAULT == "chrome")

class _NoBrowsersHost:
    """A host whose per-OS search table finds nothing."""
    name = "nobrowsers"
    def browser_executable(self, channel="chrome"): return None

_pr = engines.get("patchright")
ok("the preferred channel is tried FIRST, bundled second",
   CH.order(_pr, "chrome", HOST) == ["chrome", CH.BUNDLED], CH.order(_pr, "chrome", HOST))
# A demotion behind 'bundled' would land the pool on bundled Chromium while
# _REAL_CHROME_LOCAL (BROWSER_CHANNEL alone) still promises real Chrome's own
# fingerprint — real-Chrome persona on a bundled binary. The host's search table
# is diagnostic only, so the order must not move when it finds nothing.
ok("the channel order NEVER depends on the host (a missing binary must not demote)",
   CH.order(_pr, "chrome", _NoBrowsersHost()) == CH.order(_pr, "chrome", HOST)
   == CH.order(_pr, "chrome") == ["chrome", CH.BUNDLED],
   CH.order(_pr, "chrome", _NoBrowsersHost()))
ok("BROWSER_CHANNEL='' orders the bundled browser only",
   CH.order(_pr, "", HOST) == [CH.BUNDLED])
ok("camoufox's channel order is always ['bundled']", CH.order(engines.get("camoufox"), "chrome", HOST) == [CH.BUNDLED])

# ── d. matrix(): 3 engines x their channels, every row explained ─────────────
rows = engines.matrix()
_expected = sum(len(e.channels()) for e in engines.all_engines())
ok("matrix() enumerates 3 engines x their channels",
   len(rows) == _expected and {r["engine"] for r in rows} == set(engines.ENGINE_ORDER),
   f"{len(rows)} rows over {len({r['engine'] for r in rows})} engines")
_KEYS = {"engine", "channel", "viable", "reason", "needs", "executable",
         "available", "install_hint", "stealth_tier", "browser_family"}
ok("every matrix row carries the full row shape",
   all(set(r) == _KEYS for r in rows))
ok("a row's reason is empty exactly when it is viable",
   all(bool(r["reason"]) != bool(r["viable"]) for r in rows))
ok("every row says which needs it satisfies",
   all(r["needs"] and set(r["needs"]) <= set(engines.NEEDS) for r in rows))
_cam = [r for r in rows if r["engine"] == "camoufox"]
ok("camoufox rows: unavailable on this box, with its install hint",
   all(not r["viable"] and r["reason"] == "engine_not_installed"
       and "camoufox" in r["install_hint"] for r in _cam), _cam[0]["install_hint"])
ok("camoufox rows serve ephemeral only", all(r["needs"] == ["ephemeral"] for r in _cam))
_chrome = [r for r in rows if r["engine"] == "patchright" and r["channel"] == "chrome"]
ok("patchright/chrome is viable on this box with a real executable",
   len(_chrome) == 1 and _chrome[0]["viable"] and bool(_chrome[0]["executable"]),
   _chrome[0]["executable"])
ok("executable_for() delegates to the host's browser table (the H/E/D seam)",
   _pr.executable_for("chrome", HOST) == HOST.browser_executable("chrome")
   and _pr.executable_for(CH.BUNDLED, HOST) is None)

# ── e. resolve() on this box ─────────────────────────────────────────────────
_ENV_SAVE = {k: os.environ.get(k) for k in ("BROWSER_ENGINE", "BROWSER_CHANNEL")}
def _set_env(**kw):
    for k, v in kw.items():
        if v is None: os.environ.pop(k, None)
        else: os.environ[k] = v
def _restore_env():
    _set_env(**_ENV_SAVE)

_set_env(BROWSER_ENGINE=None, BROWSER_CHANNEL=None)
_res = {n: engines.resolve(need=n) for n in engines.NEEDS}
for need, r in _res.items():
    ok(f"resolve(need={need!r}) -> patchright/chrome on this box",
       r.engine.name == "patchright" and r.channel == "chrome", r.summary())
ok("resolve() records camoufox as not installed, with its install hint",
   any("camoufox: not installed" in x and "camoufox fetch" in x for x in _res["ephemeral"].reasons),
   _res["ephemeral"].reasons[0])
ok("the plan falls back chrome -> bundled and nothing further",
   _res["ephemeral"].plan[0][1] == ["chrome", CH.BUNDLED]
   and _res["ephemeral"].fallbacks == [("patchright", CH.BUNDLED)],
   _res["ephemeral"].fallbacks)
ok("next_after() walks the flattened plan",
   _res["ephemeral"].next_after(_res["ephemeral"].engine, "chrome") == ("patchright", CH.BUNDLED)
   and _res["ephemeral"].next_after(_res["ephemeral"].engine, CH.BUNDLED) is None)
ok("describe() is flat and JSON-safe",
   set(_res["cdp"].describe()) == {"need", "engine", "channel", "executable", "host",
                                   "fallbacks", "reasons"})
try:
    engines.resolve(need="whatever"); _bad_need = False
except ValueError:
    _bad_need = True
ok("resolve() rejects an unknown need (need has no default)", _bad_need)

# ── f. env overrides resolve as documented ───────────────────────────────────
_set_env(BROWSER_ENGINE="playwright", BROWSER_CHANNEL="")
_r = engines.resolve(need="ephemeral")
ok("BROWSER_ENGINE=playwright + BROWSER_CHANNEL='' -> playwright/bundled",
   _r.engine.name == "playwright" and _r.channel == CH.BUNDLED and _r.plan[0][1] == [CH.BUNDLED],
   _r.summary())
_set_env(BROWSER_ENGINE="camoufox", BROWSER_CHANNEL=None)
_r = engines.resolve(need="ephemeral")
ok("an UNAVAILABLE preferred engine falls back in cascade order, reason recorded",
   _r.engine.name == "patchright"
   and any("camoufox: not installed" in x for x in _r.reasons)
   and any("preference='camoufox'" in x for x in _r.reasons), _r.summary())
_set_env(BROWSER_ENGINE="nonsense", BROWSER_CHANNEL=None)
_r = engines.resolve(need="ephemeral")
ok("a bogus BROWSER_ENGINE falls back to the cascade, not a crash",
   _r.engine.name == "patchright" and any("not a known engine" in x for x in _r.reasons))
_restore_env()

_r = engines.resolve(need="ephemeral", preferred_engine="patchright",
                     preferred_channel="chrome", host=_NoBrowsersHost())
ok("a channel with no binary on this box is REPORTED as a reason and reorders nothing",
   _r.channel == "chrome" and _r.plan[0][1] == ["chrome", CH.BUNDLED]
   and any("found no 'chrome' binary" in x for x in _r.reasons), _r.reasons[-1])

# ── g. camoufox can NEVER reach the persistent or CDP path ───────────────────
_real_probe = engines.base.module_available
engines.base.module_available = lambda name: True if name == "camoufox" else _real_probe(name)
try:
    _e = engines.resolve(need="ephemeral", preferred_engine="camoufox")
    _p = engines.resolve(need="persistent", preferred_engine="camoufox")
    _c = engines.resolve(need="cdp", preferred_engine="camoufox")
    ok("camoufox forced available: resolve(ephemeral) picks camoufox",
       _e.engine.name == "camoufox" and _e.channel == CH.BUNDLED, _e.summary())
    ok("camoufox forced available: resolve(persistent) picks patchright",
       _p.engine.name == "patchright", _p.summary())
    ok("camoufox forced available: resolve(cdp) picks patchright",
       _c.engine.name == "patchright", _c.summary())
    ok("the persistent/cdp refusal names the capability, not the OS",
       all(any("cannot serve need=" in x for x in r.reasons) for r in (_p, _c)),
       _p.reasons[0])
    ok("a camoufox ephemeral plan carries the chromium tier as its fallback",
       [e.name for e, _ in _e.plan] == ["camoufox", "patchright"]
       and _e.fallbacks == [("patchright", "chrome"), ("patchright", CH.BUNDLED)],
       _e.fallbacks)
    _cam = engines.get("camoufox")
    ok("camoufox rebuilds the exact two-key AsyncCamoufox kwargs",
       _cam.normalize_launch_kwargs({"args": ["--x"], "downloads_path": "/d"},
                                    headless=True, proxy_url=None)
       == {"headless": True, "proxy": None}
       and _cam.normalize_launch_kwargs({}, headless=False, proxy_url="http://p:1")
       == {"headless": False, "proxy": {"server": "http://p:1"}})
    ok("chromium engines pass the launch kwargs through untouched",
       _pr.normalize_launch_kwargs({"args": ["--x"]}, headless=True, proxy_url=None)
       == {"args": ["--x"]})
    # The old chain (ee5f068 browser_compat.py:44-63) reached camoufox ONLY on an
    # exact `PREFERRED_ENGINE == "camoufox"` match; these four values all fell
    # through to patchright. If camoufox sat in the fall-through, each would start
    # FIREFOX instead — a different browser family and persona.
    for _pref in ("", " camoufox", "Camoufox", "nonsense"):
        _r = engines.resolve(need="ephemeral", preferred_engine=_pref)
        ok(f"camoufox INSTALLED but BROWSER_ENGINE={_pref!r} -> patchright, never firefox",
           _r.engine.name == "patchright", _r.summary())
finally:
    engines.base.module_available = _real_probe

# ── g2. a non-chromium engine is OPT-IN, never in the fall-through ───────────
# The case that would actually launch the wrong browser family: camoufox present,
# patchright ABSENT. The old chain answered "playwright" for every preference
# below; camoufox in the fall-through would answer "camoufox" (Firefox).
engines.base.module_available = (
    lambda name: {"camoufox": True, "patchright": False}.get(name, _real_probe(name)))
try:
    ok("CHROMIUM_ORDER is the chromium engines only, in cascade order",
       engines.CHROMIUM_ORDER == ("patchright", "playwright"), engines.CHROMIUM_ORDER)
    for _pref in (None, "", " camoufox", "Camoufox", "nonsense", "playwright"):
        _r = engines.resolve(need="ephemeral",
                             **({} if _pref is None else {"preferred_engine": _pref}))
        ok(f"camoufox present + patchright absent, BROWSER_ENGINE={_pref!r} -> playwright",
           _r.engine.name == "playwright", _r.summary())
    _r = engines.resolve(need="ephemeral", preferred_engine="camoufox")
    ok("...while the EXACT name 'camoufox' still opts in, with playwright behind it",
       _r.engine.name == "camoufox" and [e.name for e, _ in _r.plan] == ["camoufox", "playwright"],
       _r.summary())
    _r = engines.resolve(need="persistent", preferred_engine="camoufox")
    ok("and need='persistent' still refuses it even when it is the only stealth tier",
       _r.engine.name == "playwright", _r.summary())
finally:
    engines.base.module_available = _real_probe

# ── h. no engine installed: an ImportError, raised by resolve() not by import ─
engines.base.module_available = lambda name: False
try:
    _raised = None
    try:
        engines.resolve(need="ephemeral")
    except engines.NoEngineAvailable as e:
        _raised = e
    ok("with nothing installed, resolve() raises NoEngineAvailable",
       _raised is not None and isinstance(_raised, ImportError))
    ok("the refusal carries every install hint",
       _raised is not None and all(h in str(_raised)
                                   for h in ("camoufox fetch", "patchright install chrome",
                                             "playwright install chromium")))
    ok("matrix() still enumerates every row with nothing installed",
       len(engines.matrix()) == _expected
       and all(r["reason"] == "engine_not_installed" for r in engines.matrix()))
finally:
    engines.base.module_available = _real_probe

# ── i. log_resolution logs once per distinct resolution ──────────────────────
class _Log:
    def __init__(self): self.lines = []
    def info(self, fmt, *a): self.lines.append(fmt % a)
_log = _Log()
_r = engines.resolve(need="ephemeral")
engines.log_resolution(_r, _log); _n1 = len(_log.lines)
engines.log_resolution(_r, _log)
ok("the resolution is logged ONCE, with its reasons",
   _n1 == 1 + len(_r.reasons) and len(_log.lines) == _n1, f"{_n1} lines")

# ── j. browser_compat is a thin, agreeing shim ──────────────────────────────
from anti_detection import browser_compat as bc
ok("browser_compat still exports every public name",
   all(hasattr(bc, n) for n in ("BROWSER_ENGINE", "PREFERRED_ENGINE", "CAMOUFOX_AVAILABLE",
                                "PATCHRIGHT_AVAILABLE", "PLAYWRIGHT_AVAILABLE",
                                "async_playwright", "sync_playwright")))
ok("browser_compat.BROWSER_ENGINE == the resolved ephemeral engine",
   bc.BROWSER_ENGINE == engines.resolve(need="ephemeral").engine.name, bc.BROWSER_ENGINE)
ok("availability flags come from a REAL import, never from a browser executable",
   bc.PATCHRIGHT_AVAILABLE is engines.get("patchright").available()
   and bc.CAMOUFOX_AVAILABLE is engines.get("camoufox").available()
   and bc.PLAYWRIGHT_AVAILABLE is engines.get("playwright").available(),
   f"cam={bc.CAMOUFOX_AVAILABLE} pr={bc.PATCHRIGHT_AVAILABLE} pw={bc.PLAYWRIGHT_AVAILABLE}")
ok("the driver callables come from the selected engine's package",
   bc.async_playwright.__module__.split(".")[0] == bc.BROWSER_ENGINE
   and bc.sync_playwright.__module__.split(".")[0] == bc.BROWSER_ENGINE,
   bc.async_playwright.__module__)

# ── k. the fingerprint invariant: _REAL_CHROME_LOCAL reads BROWSER_CHANNEL ───
# It decides whether the pool presents real Chrome's own fingerprint or a
# BrowserForge spoof, so engines' RUNTIME chrome->bundled fallback must never
# feed it. Two subprocesses, because it is computed at import.
def _real_chrome_local(channel):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.abspath("wa_test")
    env["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache10")
    env.pop("BROWSER_CHANNEL", None)
    if channel is not None:
        env["BROWSER_CHANNEL"] = channel
    out = subprocess.run(
        [sys.executable, "-c",
         "import anti_detection.browser_pool as bp; print(bp._REAL_CHROME_LOCAL)"],
        capture_output=True, text=True, env=env, timeout=180)
    return out.stdout.strip(), out.stderr.strip()

_unset, _err1 = _real_chrome_local(None)
_empty, _err2 = _real_chrome_local("")
ok("_REAL_CHROME_LOCAL is True with BROWSER_CHANNEL unset", _unset == "True", _unset or _err1[-160:])
ok("_REAL_CHROME_LOCAL is False with BROWSER_CHANNEL=''", _empty == "False", _empty or _err2[-160:])

# ── l. browser_pool has no inline cascade left ──────────────────────────────
import anti_detection.browser_pool as bp
_src = io.open(bp.__file__, encoding="utf-8").read().splitlines()
_hits = [(i + 1, l) for i, l in enumerate(_src)
         if any(t in l for t in ("camoufox", "patchright", "BROWSER_ENGINE", "BROWSER_CHANNEL"))
         and not l.lstrip().startswith("#")]
# The documented allowlist: the _REAL_CHROME_LOCAL computation (byte-preserved —
# a channel fallback must never flip the stealth fingerprint), the ImportError
# message naming the three packages, and _build_launch_config's docstring.
_allowed = [l for _, l in _hits
            if 'os.getenv("BROWSER_CHANNEL", "chrome").strip()' in l
            or "Ensure camoufox, patchright, or playwright" in l
            or "BROWSER_CHANNEL prefers" in l
            or 'os.getenv("BROWSER_CHANNEL", "chrome") this used to read inline' in l]
ok("browser_pool has no inline engine cascade left (only the documented allowlist)",
   len(_hits) == len(_allowed) == 4, [h[0] for h in _hits])
ok("browser_pool resolves all three needs through engines",
   all(f'_engines.resolve(need="{n}"' in "\n".join(_src) for n in engines.NEEDS))
ok("browser_pool no longer imports BROWSER_ENGINE/CAMOUFOX_AVAILABLE from the shim",
   "CAMOUFOX_AVAILABLE" not in "\n".join(_src) and "PATCHRIGHT_AVAILABLE" not in "\n".join(_src))

# ── m. the pool's launch config now takes an engines channel name ───────────
_pool = bp.BrowserPool()
ok("_build_launch_config() defaults to the BROWSER_CHANNEL preference",
   _pool._build_launch_config(None)[0] == engines.preferred_channel_name() == "chrome")
ok("_build_launch_config('bundled') keeps the bundled path reachable",
   _pool._build_launch_config(None, CH.BUNDLED)[0] == CH.BUNDLED
   and engines.playwright_channel(_pool._build_launch_config(None, CH.BUNDLED)[0]) is None)
_kw = _pool._build_launch_config(None, "chrome")[1]
ok("the launch kwargs still carry the load-bearing stealth args",
   "--accept-lang=en-US,en" in _kw["args"] and "--font-render-hinting=none" in _kw["args"]
   and "chromium_sandbox" in _kw and "downloads_path" in _kw)
ok("the camoufox tier keeps its 'C++ stealth active' marker in the success log",
   engines.get("camoufox").launch_note() == "C++ stealth active"
   and engines.get("patchright").launch_note() == "",
   engines.get("camoufox").launch_note())

print("RESULT:", sum(R), "/", len(R))
sys.exit(0 if all(R) else 1)
