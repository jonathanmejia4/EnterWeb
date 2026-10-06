"""engines.base — the Engine interface: one object per automation PACKAGE.

WHY THIS EXISTS
---------------
Before this package the three-tier cascade (Camoufox -> Patchright -> Playwright)
was written out longhand INSIDE ``BrowserPool.start()``, and the chromium half of
it was written a SECOND time inside ``_ensure_persistent_chrome_context()`` and a
third time inside ``attach_over_cdp()`` — as ``self._playwright.chromium.<verb>``
calls that could never have run Camoufox at all.  "Which programs can drive a
browser here, and in what order?" could only be answered by reading three
functions.  An ``Engine`` answers it once, and ``engines.resolve(need=...)``
returns the answer as data (see ``engines/__init__.py``).

THE PAIR THAT MATTERS
---------------------
An engine is the PACKAGE (camoufox / patchright / playwright); a *channel* is the
BINARY it drives (chrome / chromium / msedge / bundled — see ``channels.py``).
Every launch is an (engine, channel) pair, and ``matrix()`` is the full grid.

CAPABILITIES ARE LOAD-BEARING, NOT DECORATION
---------------------------------------------
``capabilities()['supports_persistent_context']`` is False for Camoufox, and that
is what keeps a Firefox driver out of ``launch_persistent_context()`` /
``connect_over_cdp()`` — both of which were, and remain, Chromium-only.  A single
engine answer shared by all three call paths would hand an AsyncCamoufox object to
a chromium-only API on any box with camoufox installed.  ``resolve()`` therefore
takes a REQUIRED ``need`` and filters on these flags.

RULES
-----
* NO module in this package may raise at IMPORT time because a browser package is
  missing.  ``available()`` is a probe; the real import happens in ``start()``.
  ``anti_detection/browser_compat.py`` still raises its historical ImportErrors —
  that contract belongs to the shim, not to this layer.
* NO ``os.name`` / ``sys.platform`` / ``platform.system()`` here.  The only
  per-OS knowledge an engine needs is "where is the chrome binary", and that is
  ``hosts.Host.browser_executable(channel)`` — see ``executable_for()``.
"""

import importlib.util
import logging

from . import channels as _channels

logger = logging.getLogger(__name__)


def module_available(name: str) -> bool:
    """True if `name` looks importable, WITHOUT importing it.

    ``find_spec`` on a top-level name touches the finders only — no package code
    runs — so probing all three engines costs nothing and, crucially, importing
    ``engines`` never drags patchright/playwright into the process.  A broken
    install that finds a spec but fails to import is caught later, by
    ``async_api()`` inside a try/except ImportError (that is exactly how
    browser_compat has always decided availability).

    Tests monkeypatch THIS function to simulate an engine being present or
    absent, so keep it a module-level function, not a method.
    """
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        # ModuleNotFoundError for a submodule whose PARENT is missing, plus
        # ValueError for a half-initialised module: both mean "not available".
        return False


class Engine:
    """One browser-automation package, and everything the pool needs from it."""

    #: short stable name — also the accepted value of BROWSER_ENGINE.
    name = ""
    #: the top-level module available() probes.
    module = ""
    #: True when start() returns an object with a Playwright-shaped API
    #: (driver.chromium.launch(...), driver.stop()), i.e. what
    #: BrowserPool._playwright has always held.  False for Camoufox, whose
    #: driver is an async context manager instead.
    driver_is_playwright = True

    # ── availability ─────────────────────────────────────────────────────────
    def available(self) -> bool:
        """True if this package is installed on this box (import probe only)."""
        return module_available(self.module)

    def install_hint(self) -> str:
        """The exact command that makes available() True. Never empty."""
        raise NotImplementedError

    def launch_note(self) -> str:
        """A short marker BrowserPool appends to its launch-success log line.

        Empty for the Chromium engines, whose old success line carried nothing
        extra ("Chromium launched via patchright (...)"). Camoufox overrides it
        with "C++ stealth active" — the phrase ee5f068's line carried and that
        operators grep for. It lives here so browser_pool needs no engine-name
        literal to decide what to print.
        """
        return ""

    def capabilities(self) -> dict:
        """What this engine can do — the five flags resolve() and doctor read.

        stealth_tier                1 = strongest (Camoufox), 3 = none (Playwright)
        browser_family              'chromium' | 'firefox'
        supports_channel            can be pointed at a separately-installed binary
        supports_persistent_context launch_persistent_context() exists
        supports_cdp_attach         connect_over_cdp() exists
        """
        raise NotImplementedError

    def channels(self) -> tuple:
        """The channel names this engine accepts (always includes 'bundled')."""
        if self.capabilities()["supports_channel"]:
            return _channels.ALL
        return (_channels.BUNDLED,)

    def executable_for(self, channel, host):
        """Absolute path to the binary for `channel` on `host`, or None.

        Delegates to ``hosts.Host.browser_executable`` — the ONE per-OS browser
        search table in this codebase (the H/E/D seam: the doctor's
        ``browser_executable`` instrument reads the same table).  'bundled' has
        no separately-installed binary, so it answers None by definition.
        """
        if _channels.normalize(channel) == _channels.BUNDLED:
            return None
        return host.browser_executable(_channels.normalize(channel))

    # ── the driver API modules (real imports — may raise ImportError) ────────
    def async_api(self):
        """The package's async_playwright factory (raises ImportError if absent)."""
        raise NotImplementedError

    def sync_api(self):
        """The package's sync_playwright factory (raises ImportError if absent)."""
        raise NotImplementedError

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def start(self):
        """Start the driver and return it (what BrowserPool stores)."""
        raise NotImplementedError

    def normalize_launch_kwargs(self, chromium_kwargs: dict, *, headless: bool, proxy_url) -> dict:
        """Translate the pool's Chromium launch kwargs into THIS engine's kwargs.

        Chromium engines take them unchanged (that dict IS a Chromium launch
        config).  Camoufox accepts neither args nor downloads_path nor
        chromium_sandbox, so it overrides this and rebuilds the exact two-key
        dict the pool has always passed to AsyncCamoufox.
        """
        return chromium_kwargs

    async def launch(self, driver, channel, **kwargs):
        """Launch an EPHEMERAL browser. `channel` is an engines channel NAME."""
        raise NotImplementedError

    async def launch_persistent(self, driver, profile_dir, channel, **kwargs):
        """Launch a browser bound to an on-disk profile; returns a BrowserContext."""
        raise NotImplementedError

    async def connect_over_cdp(self, driver, url):
        """Attach to an already-running browser over its DevTools endpoint."""
        raise NotImplementedError

    async def stop(self, driver) -> None:
        """Shut the driver down (never raises)."""
        raise NotImplementedError

    # ── identity ─────────────────────────────────────────────────────────────
    def describe(self) -> dict:
        """Flat, JSON-safe — what doctor prints for this engine."""
        caps = self.capabilities()
        return {
            "engine": self.name,
            "module": self.module,
            "available": self.available(),
            "install_hint": self.install_hint(),
            "channels": list(self.channels()),
            **caps,
        }

    def __repr__(self) -> str:
        return f"<{type(self).__name__} name={self.name!r}>"


class ChromiumEngine(Engine):
    """Shared body for the two Playwright-API engines (Patchright, Playwright).

    Both expose the identical ``driver.chromium.{launch, launch_persistent_context,
    connect_over_cdp}`` surface, so the only difference between them is which
    module ``async_api()`` imports and what ``capabilities()['stealth_tier']`` says.
    The three call bodies below are the ones lifted out of BrowserPool.start(),
    _ensure_persistent_chrome_context() and attach_over_cdp() — same ternary,
    same argument order, so a Chromium launch is byte-identical in behaviour to
    what those functions did inline.
    """

    driver_is_playwright = True
    _stealth_tier = 3

    def capabilities(self) -> dict:
        return {
            "stealth_tier": self._stealth_tier,
            "browser_family": "chromium",
            "supports_channel": True,
            "supports_persistent_context": True,
            "supports_cdp_attach": True,
        }

    async def start(self):
        return await self.async_api()().start()

    async def launch(self, driver, channel, **kwargs):
        ch = _channels.playwright_channel(channel)
        if ch:
            return await driver.chromium.launch(channel=ch, **kwargs)
        return await driver.chromium.launch(**kwargs)

    async def launch_persistent(self, driver, profile_dir, channel, **kwargs):
        ch = _channels.playwright_channel(channel)
        if ch:
            return await driver.chromium.launch_persistent_context(profile_dir, channel=ch, **kwargs)
        return await driver.chromium.launch_persistent_context(profile_dir, **kwargs)

    async def connect_over_cdp(self, driver, url):
        return await driver.chromium.connect_over_cdp(url)

    async def stop(self, driver) -> None:
        if driver is None:
            return
        try:
            await driver.stop()
        except Exception as e:
            logger.warning("engines: error stopping %s driver: %s", self.name, e)
