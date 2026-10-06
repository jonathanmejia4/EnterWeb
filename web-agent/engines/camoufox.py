"""engines.camoufox — Tier 1: Camoufox (Firefox, C++-level fingerprint spoofing).

Strongest stealth tier and the FIRST choice when BROWSER_ENGINE=camoufox and the
package is installed.  It is also the reason ``resolve()`` takes a required
``need``:

    Camoufox is FIREFOX.  It has no launch_persistent_context(), no
    connect_over_cdp(), and no channel concept at all.

``BrowserPool._ensure_persistent_chrome_context()`` and ``attach_over_cdp()``
have always been Chromium-only — they called ``self._playwright.chromium.<verb>``
and never consulted BROWSER_ENGINE.  Declaring supports_persistent_context =
supports_cdp_attach = False here is what reproduces that exactly: those two paths
filter Camoufox out of the matrix and land on the Chromium engine, as they always
did, instead of being handed a Firefox driver they cannot drive.

DRIVER SHAPE: AsyncCamoufox is an async CONTEXT MANAGER, not a driver object with
.chromium on it.  ``start()`` therefore returns a small holder; ``launch()`` puts
the live context manager in it and returns the browser; ``stop()`` exits it.  That
is the same __aenter__ / __aexit__ pair BrowserPool.start()/stop() used to hold in
``self._camoufox_ctx``.
"""

import logging

from . import channels as _channels
from .base import Engine

_log = logging.getLogger(__name__)


class _CamoufoxDriver:
    """Holds the live AsyncCamoufox context manager between launch() and stop().

    Camoufox has no long-lived driver process to start up front (unlike
    Playwright's ``async_playwright().start()``), so start() is free and this
    object exists purely to give stop() something to close.
    """

    __slots__ = ("ctx",)

    def __init__(self):
        self.ctx = None


class CamoufoxEngine(Engine):
    name = "camoufox"
    module = "camoufox"
    driver_is_playwright = False

    def install_hint(self) -> str:
        return "pip install camoufox[geoip] && python -m camoufox fetch"

    def launch_note(self) -> str:
        """Preserves ee5f068's grep marker in the pool's success line.

        start() used to log "Camoufox (Firefox) launched — C++ stealth active";
        operators grep for that marker to tell the stealth tier apart from a
        Chromium launch at a glance, so the engine carries the phrase rather than
        BrowserPool re-growing an engine-name literal.
        """
        return "C++ stealth active"

    def capabilities(self) -> dict:
        return {
            "stealth_tier": 1,
            "browser_family": "firefox",
            # Firefox: no Chrome/Edge channels, no persistent-profile launch API,
            # no CDP endpoint.  All three are why the pool's persistent + attach
            # paths must never resolve to this engine.
            "supports_channel": False,
            "supports_persistent_context": False,
            "supports_cdp_attach": False,
        }

    def async_api(self):
        """Camoufox exposes AsyncCamoufox, NOT an async_playwright factory.

        browser_compat still needs a Playwright-shaped async_playwright for
        non-pool code even when Camoufox is the selected engine — that is why the
        shim falls back to patchright's/playwright's factory there and raises
        ImportError when neither exists.  Answering None here is what makes that
        fallback fire.
        """
        return None

    def sync_api(self):
        """See async_api(): Camoufox provides no sync_playwright factory."""
        return None

    def browser_class(self):
        """The AsyncCamoufox class (real import; raises ImportError if absent)."""
        from camoufox.async_api import AsyncCamoufox
        return AsyncCamoufox

    def sync_browser_class(self):
        """The sync Camoufox class (real import; raises ImportError if absent)."""
        from camoufox.sync_api import Camoufox
        return Camoufox

    async def start(self):
        return _CamoufoxDriver()

    def normalize_launch_kwargs(self, chromium_kwargs: dict, *, headless: bool, proxy_url) -> dict:
        """AsyncCamoufox takes NONE of the Chromium launch kwargs.

        The two keys below are exactly what BrowserPool.start() passed inline
        before this package existed:
            AsyncCamoufox(headless=HEADLESS,
                          proxy={"server": proxy_url} if proxy_url else None)
        Passing args / downloads_path / chromium_sandbox through would raise.
        """
        return {"headless": headless, "proxy": {"server": proxy_url} if proxy_url else None}

    async def launch(self, driver, channel, **kwargs):
        """Enter the AsyncCamoufox context and return the Browser it yields.

        `channel` is accepted for interface symmetry and ignored — Camoufox
        always runs its own bundled Firefox (channels.order() returns
        ['bundled'] for it, so nothing else is ever passed).
        """
        del channel
        # ENTER FIRST, then store. A failed __aenter__ must leave the holder
        # EMPTY so stop() never calls __aexit__ on a context manager that never
        # entered — the old inline code simply dropped the reference
        # (`self._camoufox_ctx = None`) on a failed launch, and start() calls
        # engines.stop() on the driver before trying the chromium tier.
        ctx = self.browser_class()(**kwargs)
        browser = await ctx.__aenter__()
        driver.ctx = ctx
        return browser

    async def launch_persistent(self, driver, profile_dir, channel, **kwargs):
        raise NotImplementedError(
            "camoufox is Firefox: it has no launch_persistent_context(). "
            "Resolve with need='persistent' — that filters this engine out.")

    async def connect_over_cdp(self, driver, url):
        raise NotImplementedError(
            "camoufox is Firefox: it exposes no CDP endpoint. "
            "Resolve with need='cdp' — that filters this engine out.")

    async def stop(self, driver) -> None:
        if driver is None or getattr(driver, "ctx", None) is None:
            return
        ctx, driver.ctx = driver.ctx, None
        try:
            await ctx.__aexit__(None, None, None)
        except Exception as e:
            _log.warning("engines: error stopping camoufox driver: %s", e)

    def channels(self) -> tuple:
        return (_channels.BUNDLED,)
