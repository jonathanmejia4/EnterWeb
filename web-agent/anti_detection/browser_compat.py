"""
Browser automation compatibility shim — now a thin read of `engines`.

Three-tier browser engine cascade:
  Tier 1: Camoufox (Firefox, C++ fingerprint spoofing, 0% detection)
  Tier 2: Patchright (Chromium, AST patches, ~67% detection reduction)
  Tier 3: Playwright (Chromium, no anti-detection, last resort)

The active engine is selected via BROWSER_ENGINE env var:
  "camoufox"  → use Camoufox (falls back to Patchright if unavailable)
  "patchright" → use Patchright (default)
  "playwright" → use standard Playwright

WHAT THIS FILE IS NOW
---------------------
The cascade itself moved to `web-agent/engines/` (see engines/__init__.py). This
module stays because other modules import names FROM IT. Enumerate them, never
remember a count:

    grep -rn "browser_compat import" web-agent --include=*.py

(today: anti_detection/browser_pool.py, anti_detection/cloudflare_fetcher.py, and
the two profile_upgrade patch tools, each taking async_playwright/sync_playwright.)
It also owns two contracts the engines layer deliberately does NOT:

 1. IMPORT-TIME AVAILABILITY. CAMOUFOX_AVAILABLE / PATCHRIGHT_AVAILABLE /
    PLAYWRIGHT_AVAILABLE are decided by an ACTUAL import inside try/except
    ImportError, and by nothing else. In particular a missing chrome.exe must
    change the CHANNEL, never the ENGINE — `engines.resolve()` keeps those axes
    apart and this file never consults a browser executable.
 2. IMPORT-TIME FAILURE. This module RAISES ImportError at import when no engine
    is available, and when Camoufox is selected with no patchright/playwright
    fallback for non-pool code. Callers rely on that; `engines` must never raise
    at import (its `available()` is a probe), so the raise lives here.

BEHAVIOR CHANGE VS MAIN — ruled and accepted (ruling R-A), not slipped in:
`BROWSER_ENGINE=playwright` now actually selects Playwright. Main's chain
honoured only the "camoufox" preference — `elif PATCHRIGHT_AVAILABLE:` came
before any playwright check — so an explicit playwright preference was silently
overridden by patchright wherever patchright was installed, contradicting the
docstring at the top of THIS file, which has always said "playwright" -> use
standard Playwright. Selection now comes from `engines.resolve(need="ephemeral")`,
which honours the documented preference, so the shim and the pool can never
disagree about which engine is running.

This changes the Mac path as well as the Windows one, on that ONE env value
only. Every other value of BROWSER_ENGINE — unset, "", "patchright", "camoufox"
(installed or not), a bogus name, a wrong case, " camoufox" — still resolves to
exactly what main resolved to; engines_test section f2 asserts that 8-value
table against a transcription of main's own rule (ee5f068
anti_detection/browser_compat.py:44-71). See "ONE BEHAVIOR CHANGE VS MAIN" in
engines/__init__.py.

NOT a deviation, and the thing this shim must NOT do: camoufox is reachable only
by an EXACT `BROWSER_ENGINE=camoufox`, never through the availability
fall-through, which is patchright -> playwright. `engines.CHROMIUM_ORDER` holds
that line; the `_chromium_name` cascade below is its counterpart here.
"""
import os
import sys as _sys

# `engines` lives at web-agent/engines. This file is imported as
# anti_detection.browser_compat with web-agent on sys.path, but also from a temp
# test copy, so put web-agent on the path defensively (same guard browser_pool
# uses for `hosts`).
_WEB_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WEB_AGENT_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_AGENT_DIR)
import engines as _engines  # noqa: E402

PREFERRED_ENGINE = os.getenv("BROWSER_ENGINE", "patchright")

# Check what's available — a REAL import per engine, exactly as before. The
# engines layer's cheap find_spec probe decides the matrix; these three flags
# decide whether the driver callables below can actually be bound.
CAMOUFOX_AVAILABLE = False
PATCHRIGHT_AVAILABLE = False
PLAYWRIGHT_AVAILABLE = False

try:
    AsyncCamoufox = _engines.get("camoufox").browser_class()
    Camoufox = _engines.get("camoufox").sync_browser_class()
    CAMOUFOX_AVAILABLE = True
except ImportError:
    pass

try:
    _pr_async = _engines.get("patchright").async_api()
    _pr_sync = _engines.get("patchright").sync_api()
    PATCHRIGHT_AVAILABLE = True
except ImportError:
    pass

try:
    _pw_async = _engines.get("playwright").async_api()
    _pw_sync = _engines.get("playwright").sync_api()
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    pass

# Select the engine based on preference + availability — one resolution, shared
# with BrowserPool. `need="ephemeral"` is the widest need (every engine can
# launch()); the persistent + CDP paths resolve their own, narrower need.
try:
    BROWSER_ENGINE = _engines.resolve(need="ephemeral").engine.name
except _engines.NoEngineAvailable:
    BROWSER_ENGINE = None

# The Playwright-shaped driver for NON-POOL code (cloudflare_fetcher, the CDP
# dialog reader, patch tooling). Camoufox has no such factory, so a camoufox
# selection still needs a chromium package underneath — that is the second
# ImportError this module has always raised.
_chromium_name = None
_chromium_api = None
if BROWSER_ENGINE == "playwright" and PLAYWRIGHT_AVAILABLE:
    _chromium_name, _chromium_api = "playwright", (_pw_async, _pw_sync)
elif PATCHRIGHT_AVAILABLE:
    _chromium_name, _chromium_api = "patchright", (_pr_async, _pr_sync)
elif PLAYWRIGHT_AVAILABLE:
    _chromium_name, _chromium_api = "playwright", (_pw_async, _pw_sync)

if BROWSER_ENGINE == "camoufox" and not CAMOUFOX_AVAILABLE:
    # find_spec found camoufox but importing it failed — believe the import.
    BROWSER_ENGINE = _chromium_name

if BROWSER_ENGINE == "camoufox":
    # For camoufox, async_playwright/sync_playwright still needed for non-browser-pool code
    if _chromium_api is None:
        raise ImportError(
            "Camoufox selected but no fallback playwright/patchright available "
            "for non-pool browser code"
        )
    async_playwright, sync_playwright = _chromium_api
elif _chromium_api is not None:
    BROWSER_ENGINE = _chromium_name
    async_playwright, sync_playwright = _chromium_api
else:
    BROWSER_ENGINE = None
    raise ImportError(
        "No browser engine available (camoufox, patchright, or playwright required)"
    )
