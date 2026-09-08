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
web-agent/hosts/base.py).  This module only orders and validates.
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


def valid_for(engine, name) -> bool:
    """True if `engine` can drive channel `name`."""
    return normalize(name) in engine.channels()


def order(engine, preferred, host) -> list:
    """The ordered channels to ATTEMPT for `engine`, most-preferred first.

    Reproduces the pool's historical behaviour exactly: try the preferred
    channel, then fall back to the bundled browser.  Nothing is ever REMOVED
    from the list — a channel whose binary `host` can prove absent is DEMOTED
    behind BUNDLED rather than dropped, so a Chrome installed somewhere the host
    search table does not know about is still attempted (Playwright has its own
    channel registry, which may find what our table missed).

    Returns [BUNDLED] for an engine that has no channel concept (Camoufox).
    """
    if not engine.capabilities()["supports_channel"]:
        return [BUNDLED]
    pref = normalize(preferred)
    if pref == BUNDLED:
        return [BUNDLED]
    if not valid_for(engine, pref):
        return [BUNDLED, pref]
    if pref in REAL and host is not None and not engine.executable_for(pref, host):
        return [BUNDLED, pref]          # demoted: no such binary found on this box
    return [pref, BUNDLED]
