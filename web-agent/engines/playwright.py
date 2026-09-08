"""engines.playwright — Tier 3: stock Playwright (Chromium, no anti-detection).

The last resort.  Same API as Patchright, none of the driver patches: a site
running a modern CDP-leak check will see this one.  It stays in the matrix
because it is what a box with no patchright install can still do, and because
BROWSER_ENGINE=playwright is a supported deliberate choice (e.g. reproducing a
bug against upstream).

NOTE ON THE MODULE NAME: this file is ``engines.playwright``; Python 3 uses
absolute imports, so ``from playwright.async_api import ...`` inside it resolves
to the installed playwright package, never to itself.
"""

from .base import ChromiumEngine


class PlaywrightEngine(ChromiumEngine):
    name = "playwright"
    module = "playwright"
    _stealth_tier = 3

    def install_hint(self) -> str:
        return "pip install playwright && python -m playwright install chromium"

    def async_api(self):
        from playwright.async_api import async_playwright
        return async_playwright

    def sync_api(self):
        from playwright.sync_api import sync_playwright
        return sync_playwright
