r"""engines — the engine x channel MATRIX, resolved once, observable.

    from engines import resolve, matrix
    res = resolve(need="ephemeral")      # what to launch, and what to fall back to
    res.engine.name, res.channel         # 'patchright', 'chrome'
    res.fallbacks                        # [('patchright', 'bundled')]
    res.reasons                          # why, in order — logged once at start
    matrix()                             # every (engine, channel) row, for `doctor`

WHY A TABLE INSTEAD OF A CHAIN OF IFS
-------------------------------------
Two independent axes decide what actually starts:

    ENGINE  = the automation PACKAGE   camoufox | patchright | playwright
    CHANNEL = the BROWSER BINARY       chrome | chromium | msedge | bundled

Before this package those axes were an inline cascade in BrowserPool.start(),
duplicated (chromium-only) in _ensure_persistent_chrome_context() and again in
attach_over_cdp().  Adding an engine meant editing three functions; asking "what
would run here?" meant reading them.  Now it is data: matrix() enumerates the
grid, resolve() walks it, and the pool executes the plan it hands back.

THE `need` ARGUMENT IS REQUIRED, AND IT IS THE SAFETY PROPERTY
--------------------------------------------------------------
    need='ephemeral'   browser.launch()                    — any engine
    need='persistent'  launch_persistent_context(profile)  — Chromium only
    need='cdp'         connect_over_cdp(url)               — Chromium only

Camoufox is Firefox: it has neither of the last two APIs.  The persistent and
attach paths were ALWAYS chromium-only (they called .chromium.<verb> directly and
never looked at BROWSER_ENGINE), so a single shared resolution would be a
regression, not a refactor — on any box with camoufox installed it would hand a
Firefox driver to a Chromium-only call.  Filtering on
capabilities()['supports_persistent_context'] / ['supports_cdp_attach']
reproduces the old behaviour exactly, which is why `need` has no default.

ENGINE SELECTION IS browser_compat's RULE, GENERALISED
-------------------------------------------------------
    order   = [BROWSER_ENGINE, when it names an engine] + CHROMIUM_ORDER
    chosen  = the first entry that is installed AND supports `need`

A NON-CHROMIUM ENGINE IS OPT-IN ONLY.  It enters `order` exactly when the
preference NAMES IT EXACTLY, and never through the fall-through.  That is the old
chain restated (ee5f068 anti_detection/browser_compat.py:44-63):

    if PREFERRED_ENGINE == "camoufox" and CAMOUFOX_AVAILABLE:  camoufox
    elif PATCHRIGHT_AVAILABLE:                                 patchright
    elif PLAYWRIGHT_AVAILABLE:                                 playwright

Camoufox was reachable ONLY through that first exact-match arm; the availability
fall-through underneath it was patchright -> playwright with no camoufox in it.
So a preference that is unset, empty, misspelled or wrongly cased ("",
" camoufox", "Camoufox", "nonsense") lands on the CHROMIUM cascade.  Putting
camoufox in the fall-through would, on any box with camoufox installed, start
FIREFOX where the old chain started Chromium — a different browser family and a
different persona, flowing straight into browser_compat.BROWSER_ENGINE and
BrowserPool.start().  CHROMIUM_ORDER is what keeps that from happening.

ONE BEHAVIOR CHANGE VS MAIN — RULED AND ACCEPTED (ruling R-A)
-------------------------------------------------------------
BROWSER_ENGINE=playwright now actually selects Playwright.  Main's chain put
`elif PATCHRIGHT_AVAILABLE:` in front of any playwright check, so an explicit
playwright preference was silently overridden by patchright wherever patchright
was installed — contradicting main's own browser_compat docstring ("playwright"
-> use standard Playwright).  Main's code and main's documentation disagreed;
this package follows the documentation.

This is a BEHAVIOR CHANGE VS MAIN, on the Mac path as well as the Windows one,
accepted deliberately by the owner rather than slipped in.  Its blast radius is
exactly the one env value: for every OTHER preference — unset, "", "patchright",
"camoufox" (installed or not), a bogus name, a wrong case, a leading space —
resolve() returns what main returned, and engines_test section f2 asserts that
8-value table against a transcription of main's own rule
(ee5f068 anti_detection/browser_compat.py:44-71), so a second divergence cannot
appear unnoticed.  No config in this repo sets BROWSER_ENGINE=playwright
(.mcp.json.example, install.py and install.sh all set patchright), so nothing
ships pointed at the changed row.

Availability NEVER depends on a browser BINARY.  A missing chrome.exe changes the
CHANNEL, never the ENGINE — and it does not even REORDER the channels: see
channels.order(), which always attempts the preferred channel first and keeps
'bundled' behind it.  Demoting an unfindable channel would silently land the pool
on bundled Chromium while browser_pool._REAL_CHROME_LOCAL still says "present
real Chrome's own fingerprint" — a stealth drift only audit_detectability
catches.  The host's search table informs a REASON line, never the order.

THE LAUNCH PLAN IS DELIBERATELY SHORT
--------------------------------------
`plan` is [(engine, [channel, ...]), ...] in attempt order, and it holds AT MOST
two engines: the chosen one, plus — only when the chosen engine is Camoufox — the
Chromium engine it falls back to.  That is exactly the historical behaviour: a
Camoufox launch failure fell through to "patchright if available else playwright",
while a Chromium launch failure fell back to the bundled binary and then RAISED.
Two Chromium engines never chained, and they must not start chaining here.

NO OS BRANCHING IN THIS PACKAGE.  "Where is the chrome binary" is
hosts.Host.browser_executable(channel) — the single per-OS search table.
"""

import logging
import os
import sys as _sys

# `hosts` lives at web-agent/hosts, a sibling of this package. This module is
# imported both as `engines` with web-agent on sys.path and from a temp test
# copy, so put web-agent on the path defensively (same guard browser_pool uses).
_WEB_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WEB_AGENT_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_AGENT_DIR)

import hosts as _hosts  # noqa: E402

from . import channels  # noqa: E402
from .base import Engine, ChromiumEngine, module_available  # noqa: E402
from .camoufox import CamoufoxEngine  # noqa: E402
from .patchright import PatchrightEngine  # noqa: E402
from .playwright import PlaywrightEngine  # noqa: E402

logger = logging.getLogger(__name__)

__all__ = [
    "Engine", "ChromiumEngine", "CamoufoxEngine", "PatchrightEngine", "PlaywrightEngine",
    "Resolution", "NoEngineAvailable", "channels", "module_available",
    "ENGINE_ORDER", "CHROMIUM_ORDER", "NEEDS", "ENGINES",
    "get", "all_engines", "matrix", "resolve",
    "preferred_engine_name", "preferred_channel_name", "playwright_channel",
    "log_resolution",
]

#: the cascade, strongest stealth first. Also the tie-break order when the
#: preferred engine is unavailable.
ENGINE_ORDER = ("camoufox", "patchright", "playwright")

#: the three things a caller can need a browser FOR. Each maps to the capability
#: flag that decides whether an engine can serve it.
NEEDS = ("ephemeral", "persistent", "cdp")
_NEED_CAPABILITY = {
    "ephemeral": None,                             # every engine can launch()
    "persistent": "supports_persistent_context",
    "cdp": "supports_cdp_attach",
}

#: the engine name BROWSER_ENGINE defaults to — matches browser_compat's
#: historical os.getenv("BROWSER_ENGINE", "patchright").
DEFAULT_ENGINE = "patchright"

ENGINES = {
    "camoufox": CamoufoxEngine(),
    "patchright": PatchrightEngine(),
    "playwright": PlaywrightEngine(),
}

#: THE FALL-THROUGH — the engines an unnamed/unknown preference may land on.
#: Chromium only, in cascade order: ("patchright", "playwright").  The old chain
#: (ee5f068 browser_compat.py:44-63) reached camoufox ONLY on an exact
#: `PREFERRED_ENGINE == "camoufox"` match and fell through patchright ->
#: playwright, so a non-Chromium engine must stay opt-in — see the module
#: docstring.  Derived from capabilities(), never hand-listed.
CHROMIUM_ORDER = tuple(n for n in ENGINE_ORDER
                       if ENGINES[n].capabilities()["browser_family"] == "chromium")


class NoEngineAvailable(ImportError):
    """No installed engine can serve this need.

    Subclasses ImportError ON PURPOSE: BrowserPool.start() has always caught
    ImportError to log "No browser package installed. Ensure camoufox,
    patchright, or playwright>=1.40.0 is in requirements.txt", and that path must
    keep firing unchanged.
    """


def get(name) -> Engine:
    """The Engine object for `name` (KeyError for an unknown name)."""
    return ENGINES[str(name).strip().lower()]


def all_engines() -> list:
    """Every engine, in cascade order (camoufox, patchright, playwright)."""
    return [ENGINES[n] for n in ENGINE_ORDER]


def preferred_engine_name() -> str:
    """BROWSER_ENGINE, or the historical default 'patchright'.

    Returned RAW — no strip(), no lower() — because that is exactly what
    browser_compat has always compared (``os.getenv("BROWSER_ENGINE",
    "patchright") == "camoufox"``).  A value that is not an exact engine name
    (" camoufox", "Camoufox", "", "nonsense") falls into resolve()'s
    unknown-name branch and lands on CHROMIUM_ORDER — patchright then playwright,
    with camoufox NOT in it.  That is the same answer the old chain gave for every
    one of those four: its camoufox arm required ``== "camoufox"`` exactly, so
    none of them could reach Firefox even on a box where camoufox is installed.
    """
    return os.getenv("BROWSER_ENGINE", DEFAULT_ENGINE)


def preferred_channel_name() -> str:
    """BROWSER_CHANNEL as an engines channel name.

    Reproduces browser_pool's historical
    ``os.getenv("BROWSER_CHANNEL", "chrome").strip() or None`` exactly: unset ->
    'chrome'; set to the empty string -> 'bundled' (which playwright_channel()
    turns back into None at the launch boundary).
    """
    return channels.normalize(os.getenv("BROWSER_CHANNEL", channels.DEFAULT))


def playwright_channel(name):
    """The value to hand Playwright's channel= kwarg: None for 'bundled'."""
    return channels.playwright_channel(name)


def _needs_served(engine) -> list:
    """Which of NEEDS this engine can serve."""
    caps = engine.capabilities()
    return [n for n in NEEDS
            if _NEED_CAPABILITY[n] is None or caps[_NEED_CAPABILITY[n]]]


class Resolution:
    """What resolve() decided, and why — plain data, safe to log or JSON-ify."""

    __slots__ = ("need", "engine", "channel", "plan", "fallbacks", "reasons", "host")

    def __init__(self, need, engine, channel, plan, reasons, host):
        self.need = need
        self.engine = engine          #: the Engine to try FIRST
        self.channel = channel        #: the channel to try FIRST ('bundled' = no channel)
        self.plan = plan              #: [(Engine, [channel, ...]), ...] in attempt order
        self.reasons = reasons        #: ordered strings — logged once at start
        self.host = host
        self.fallbacks = [(e.name, c)
                          for e, chans in plan for c in chans][1:]

    def next_after(self, engine, channel):
        """The (engine_name, channel) attempted after this pair, or None."""
        flat = [(e.name, c) for e, chans in self.plan for c in chans]
        try:
            return flat[flat.index((engine.name, channel)) + 1]
        except (ValueError, IndexError):
            return None

    def describe(self) -> dict:
        """Flat and JSON-safe — what doctor prints and what start() logs."""
        return {
            "need": self.need,
            "engine": self.engine.name,
            "channel": self.channel,
            "executable": self.engine.executable_for(self.channel, self.host),
            "host": self.host.name,
            "fallbacks": [f"{e}/{c}" for e, c in self.fallbacks],
            "reasons": list(self.reasons),
        }

    def summary(self) -> str:
        """One line: engine/channel plus the fallback chain."""
        chain = " -> ".join([f"{self.engine.name}/{self.channel}"]
                            + [f"{e}/{c}" for e, c in self.fallbacks])
        return f"need={self.need} {chain}"

    def __repr__(self) -> str:
        return f"<Resolution {self.summary()}>"


def resolve(need, preferred_engine=None, preferred_channel=None, host=None) -> Resolution:
    """Walk the matrix and return the Resolution for `need`.

    need              REQUIRED, one of NEEDS — see the module docstring; this is
                      what keeps Camoufox out of the persistent/CDP paths.
    preferred_engine  defaults to BROWSER_ENGINE (else 'patchright').
    preferred_channel defaults to BROWSER_CHANNEL (else 'chrome'); pass "" for
                      the bundled browser.
    host              defaults to hosts.resolve() — the per-OS binary search
                      table, and the ONLY OS knowledge in this package.

    Raises NoEngineAvailable (an ImportError) when nothing installed can serve
    `need`; the message carries every engine's install hint.

    BEHAVIOR CHANGE VS MAIN (ruling R-A), and the only one in this package:
    preferred_engine="playwright" selects Playwright here, where main's
    browser_compat chain (`elif PATCHRIGHT_AVAILABLE:` ahead of any playwright
    check) silently returned patchright on any box with patchright installed.
    Main's docstring documented the value as "use standard Playwright"; this
    honours it.  Every other preference value resolves exactly as main did —
    see "ONE BEHAVIOR CHANGE VS MAIN" in the module docstring.
    """
    if need not in NEEDS:
        raise ValueError(f"unknown need {need!r} (expected one of {', '.join(NEEDS)})")
    host = host if host is not None else _hosts.resolve()
    pref_engine = (preferred_engine if preferred_engine is not None
                   else preferred_engine_name())
    pref_channel = channels.normalize(preferred_channel if preferred_channel is not None
                                      else preferred_channel_name())

    reasons = []
    # The preference (only when it names an engine EXACTLY), then the Chromium
    # fall-through. A non-Chromium engine never enters via the fall-through —
    # that is the old chain's `PREFERRED_ENGINE == "camoufox"` exact-match arm,
    # and skipping it would start Firefox where the old code started Chromium.
    if pref_engine in ENGINES:
        order = [pref_engine] + [n for n in CHROMIUM_ORDER if n != pref_engine]
    else:
        reasons.append(f"BROWSER_ENGINE={pref_engine!r} is not a known engine "
                       f"({', '.join(ENGINE_ORDER)}); using the chromium cascade order "
                       f"({', '.join(CHROMIUM_ORDER)}) — a non-chromium engine is opt-in "
                       f"only and needs an exact name")
        order = list(CHROMIUM_ORDER)

    # Audit pass FIRST, in cascade order: every engine that is not installed is
    # named with its install hint even when it sits behind the preferred one, so
    # the single logged resolution answers "why not camoufox?" without a rerun.
    for name in ENGINE_ORDER:
        eng = ENGINES[name]
        if not eng.available():
            reasons.append(f"{name}: not installed — {eng.install_hint()}")

    chosen = None
    for name in order:
        eng = ENGINES[name]
        if not eng.available():
            continue
        if need not in _needs_served(eng):
            reasons.append(f"{name}: installed but cannot serve need={need} "
                           f"({eng.capabilities()['browser_family']} engine)")
            continue
        chosen = eng
        break

    if chosen is None:
        raise NoEngineAvailable(
            f"no installed browser engine can serve need={need!r}. " + " | ".join(reasons))

    reasons.append(f"{chosen.name}: selected (stealth_tier="
                   f"{chosen.capabilities()['stealth_tier']}, "
                   f"preference={pref_engine!r})")

    # The attempt plan. At most two engines — see the module docstring: only a
    # Camoufox choice carries a second (Chromium) tier, exactly as the pool's
    # inline cascade did. Two Chromium engines never chained and must not start.
    plan = [(chosen, _channel_plan(chosen, pref_channel, host, reasons))]
    if chosen.capabilities()["browser_family"] != "chromium":
        for name in ENGINE_ORDER:
            eng = ENGINES[name]
            if (eng is not chosen and eng.available()
                    and eng.capabilities()["browser_family"] == "chromium"
                    and need in _needs_served(eng)):
                reasons.append(f"{eng.name}: chromium fallback if {chosen.name} fails to launch")
                plan.append((eng, _channel_plan(eng, pref_channel, host, reasons)))
                break

    return Resolution(need, plan[0][0], plan[0][1][0], plan, reasons, host)


def _channel_plan(engine, pref_channel, host, reasons) -> list:
    """channels.order(), plus a REASON line when the host cannot find the binary.

    The host's search table is DIAGNOSTIC here, never an input to the order: a
    channel it cannot find is still attempted first (Playwright keeps its own
    channel registry and may find what our table missed), and demoting it would
    silently run bundled Chromium while _REAL_CHROME_LOCAL still promises real
    Chrome's fingerprint.
    """
    order = channels.order(engine, pref_channel, host)
    if (engine.capabilities()["supports_channel"]
            and pref_channel in channels.REAL
            and host is not None and not engine.executable_for(pref_channel, host)):
        reasons.append(
            f"{engine.name}: host.browser_executable found no {pref_channel!r} binary on this "
            f"{host.name} box — attempting it anyway (playwright resolves channels itself), "
            f"then {channels.BUNDLED!r}")
    return order


def matrix(host=None) -> list:
    """Every (engine, channel) row in the grid — what `doctor` tabulates.

    Each row: {engine, channel, viable, reason, needs, executable, available,
    install_hint, stealth_tier, browser_family}.  `reason` is a stable slug and
    is "" exactly when viable is True.  Rows are enumerated, never remembered:
    3 engines x their channels.
    """
    host = host if host is not None else _hosts.resolve()
    rows = []
    for engine in all_engines():
        available = engine.available()
        served = _needs_served(engine)
        for channel in engine.channels():
            executable = engine.executable_for(channel, host) if available else None
            if not available:
                viable, reason = False, "engine_not_installed"
            elif channel != channels.BUNDLED and not executable:
                viable, reason = False, "browser_binary_not_found"
            else:
                viable, reason = True, ""
            rows.append({
                "engine": engine.name,
                "channel": channel,
                "viable": viable,
                "reason": reason,
                "needs": list(served),
                "executable": executable,
                "available": available,
                "install_hint": engine.install_hint(),
                "stealth_tier": engine.capabilities()["stealth_tier"],
                "browser_family": engine.capabilities()["browser_family"],
            })
    return rows


_LOGGED = set()


def log_resolution(resolution, log=None) -> None:
    """Log a Resolution ONCE per (need, summary) — its choice and every reason.

    BrowserPool calls this from start(), the persistent launch and the CDP
    attach; the dedupe keeps a restart loop from repeating the same six lines
    while still logging a resolution that actually CHANGED.
    """
    log = log or logger
    key = (resolution.need, resolution.summary())
    if key in _LOGGED:
        return
    _LOGGED.add(key)
    log.info("engines: resolved %s (host=%s)", resolution.summary(), resolution.host.name)
    for reason in resolution.reasons:
        log.info("engines:   %s", reason)
