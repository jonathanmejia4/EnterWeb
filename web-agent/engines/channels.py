"""engines.channels — WHICH BROWSER BINARY an engine drives, as a table.

A *channel* names the binary Playwright/Patchright is asked to start:

    chrome    real Google Chrome installed on this box (Playwright channel="chrome")
    chromium  a separately-installed Chromium              (channel="chromium")
    msedge    real Microsoft Edge                          (channel="msedge")
    bundled   the browser the automation package downloaded for itself (channel=None)

`bundled` is the sentinel for "pass no channel at all"; `playwright_channel()`
turns it back into `None` at the call boundary so the launch APIs see exactly the
argument they saw before this package existed.

WHY A TABLE: real Chrome (channel="chrome") is TCC-trusted on macOS (bundled
Chromium is unsigned, so macOS silently denies it camera/mic) and Patchright
recommends it for stealth; the bundled patched Chromium is the fallback when the
real binary is missing or refuses to start.  That preference order is data here,
not a chain of ifs in the pool.

NO OS BRANCHING LIVES HERE.  Whether a channel's binary exists is answered by
`hosts.Host.browser_executable(channel)` — the single per-OS search table (see
web-agent/hosts/base.py) — and that answer is REPORTING, not ordering: see
order() for why a missing binary must not reshuffle the attempt list.
"""

CHROME = "chrome"
CHROMIUM = "chromium"
MSEDGE = "msedge"
BUNDLED = "bundled"

#: every channel name this engine layer knows, in preference order.
ALL = (CHROME, CHROMIUM, MSEDGE, BUNDLED)
#: the channels backed by a SEPARATELY INSTALLED binary (host.browser_executable
#: can prove these present or absent; BUNDLED ships with the package).
REAL = (CHROME, CHROMIUM, MSEDGE)

#: the value `BROWSER_CHANNEL` defaults to — matches the historical
#: `os.getenv("BROWSER_CHANNEL", "chrome")` in browser_pool._build_launch_config.
DEFAULT = CHROME

_ALIASES = {
    "": BUNDLED,            # BROWSER_CHANNEL="" has ALWAYS meant "bundled Chromium"
    "none": BUNDLED,
    "bundled": BUNDLED,
    "chrome": CHROME,
    "google-chrome": CHROME,
    "chrome-stable": CHROME,
    "chromium": CHROMIUM,
    "msedge": MSEDGE,
    "edge": MSEDGE,
}


def normalize(raw) -> str:
    """Map a raw channel string (or None) onto one of ALL.

    `None` and `""` both mean BUNDLED — that is the historical meaning of
    `BROWSER_CHANNEL=""`, which forces the bundled-Chromium path.  An unknown
    non-empty name is passed through unchanged so a channel Playwright grows
    later still reaches it (we validate viability, we do not gatekeep names).
    """
    if raw is None:
        return BUNDLED
    key = str(raw).strip()
    lowered = key.lower()
    if lowered in _ALIASES:
        return _ALIASES[lowered]
    return key


def playwright_channel(name):
    """The value to hand Playwright's `channel=` kwarg: None for BUNDLED."""
    return None if normalize(name) == BUNDLED else normalize(name)


def order(engine, preferred, host=None) -> list:
    """The ordered channels to ATTEMPT for `engine`, most-preferred first.

    Reproduces the pool's historical behaviour exactly, and ONLY that: try the
    preferred channel, then fall back to the bundled browser.

        BROWSER_CHANNEL=chrome (or unset)  ->  ['chrome', 'bundled']
        BROWSER_CHANNEL=''                 ->  ['bundled']
        an engine with no channel concept  ->  ['bundled']

    THE ORDER NEVER DEPENDS ON `host`.  An earlier draft demoted a channel whose
    binary `host.browser_executable()` could not find behind BUNDLED.  That is
    wrong twice over: (1) Playwright/Patchright resolve channels through their
    own registry, so a Chrome our per-OS search table missed would still have
    launched, and (2) the demotion would quietly land the pool on bundled
    Chromium while `browser_pool._REAL_CHROME_LOCAL` (computed from
    BROWSER_CHANNEL alone) still says "present real Chrome's own fingerprint" —
    real-Chrome persona on a bundled binary, the exact drift only
    audit_detectability would catch.  `host` is accepted for signature symmetry
    with the rest of the layer and is DELIBERATELY unused; the missing-binary
    fact is reported as a resolve() reason line instead (see _channel_plan).
    """
    del host                            # diagnostic only — see the docstring
    if not engine.capabilities()["supports_channel"]:
        return [BUNDLED]
    pref = normalize(preferred)
    if pref == BUNDLED:
        return [BUNDLED]
    return [pref, BUNDLED]
