"""
Browser automation compatibility shim.

Three-tier browser engine cascade:
  Tier 1: Camoufox (Firefox, C++ fingerprint spoofing, 0% detection)
  Tier 2: Patchright (Chromium, AST patches, ~67% detection reduction)
  Tier 3: Playwright (Chromium, no anti-detection, last resort)

The active engine is selected via BROWSER_ENGINE env var:
  "camoufox"  → use Camoufox (falls back to Patchright if unavailable)
  "patchright" → use Patchright (default)
  "playwright" → use standard Playwright
"""
import os

PREFERRED_ENGINE = os.getenv("BROWSER_ENGINE", "patchright")

# Check what's available
CAMOUFOX_AVAILABLE = False
PATCHRIGHT_AVAILABLE = False
PLAYWRIGHT_AVAILABLE = False

try:
    from camoufox.async_api import AsyncCamoufox
    from camoufox.sync_api import Camoufox
    CAMOUFOX_AVAILABLE = True
except ImportError:
    pass

try:
    from patchright.async_api import async_playwright as _pr_async
    from patchright.sync_api import sync_playwright as _pr_sync
    PATCHRIGHT_AVAILABLE = True
except ImportError:
    pass

try:
    from playwright.async_api import async_playwright as _pw_async
    from playwright.sync_api import sync_playwright as _pw_sync
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    pass

# Select the engine based on preference + availability
if PREFERRED_ENGINE == "camoufox" and CAMOUFOX_AVAILABLE:
    BROWSER_ENGINE = "camoufox"
    # For camoufox, async_playwright/sync_playwright still needed for non-browser-pool code
    if PATCHRIGHT_AVAILABLE:
        async_playwright = _pr_async
        sync_playwright = _pr_sync
    elif PLAYWRIGHT_AVAILABLE:
        async_playwright = _pw_async
        sync_playwright = _pw_sync
    else:
        raise ImportError(
            "Camoufox selected but no fallback playwright/patchright available "
            "for non-pool browser code"
        )
elif PATCHRIGHT_AVAILABLE:
    BROWSER_ENGINE = "patchright"
    async_playwright = _pr_async
    sync_playwright = _pr_sync
elif PLAYWRIGHT_AVAILABLE:
    BROWSER_ENGINE = "playwright"
    async_playwright = _pw_async
    sync_playwright = _pw_sync
else:
    BROWSER_ENGINE = None
    raise ImportError(
        "No browser engine available (camoufox, patchright, or playwright required)"
    )
