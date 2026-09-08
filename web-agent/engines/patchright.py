"""engines.patchright — Tier 2: Patchright (Chromium, AST-patched driver).

The DEFAULT engine, and the one this box runs.  Patchright is a drop-in
Playwright fork whose driver removes the CDP/runtime leaks Playwright leaves
behind (~67% detection reduction), so its API surface is Playwright's exactly —
hence ChromiumEngine holds every call body and this file holds only identity.

Load-bearing pairing: Patchright is recommended WITH real Chrome
(channel="chrome"), not the bundled Chromium — see the --disable-blink-features
comment block in browser_pool._build_launch_config, which explains why the flag
that comes with that pairing is the only thing setting navigator.webdriver=false
on a real-Chrome launch.
"""

from .base import ChromiumEngine


class PatchrightEngine(ChromiumEngine):
    name = "patchright"
    module = "patchright"
    _stealth_tier = 2

    def install_hint(self) -> str:
        return "pip install patchright && python -m patchright install chrome"

    def async_api(self):
        from patchright.async_api import async_playwright
        return async_playwright

    def sync_api(self):
        from patchright.sync_api import sync_playwright
        return sync_playwright
