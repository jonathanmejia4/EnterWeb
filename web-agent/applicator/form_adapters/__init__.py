"""
ATS form adapters — platform-specific form filling logic.

Each adapter knows the DOM structure of a specific ATS platform
and can map, fill, and submit application forms.

Detection cascade: Greenhouse → Lever → Ashby → Learned → Vision (fallback).
"""

from .base import BaseFormAdapter, SecurityError
from .greenhouse import GreenhouseFormAdapter
from .lever import LeverFormAdapter
from .ashby import AshbyFormAdapter
from .learned import LearnedFormAdapter
from .vision import VisionFormAdapter

# Stateless singletons — shared across all calls.
# Learned and Vision store per-form state, so fresh instances are
# created per get_adapter() call below.
DEDICATED_ADAPTERS = [
    GreenhouseFormAdapter(),
    LeverFormAdapter(),
    AshbyFormAdapter(),
]


def get_adapter(url: str) -> BaseFormAdapter:
    """Return the first adapter that can handle this URL (URL-only, synchronous).

    Cascade order:
      1. Dedicated adapters (Greenhouse, Lever, Ashby) — hardcoded, instant
      2. Learned adapter — saved maps from previous vision runs, fast
      3. Vision adapter — screenshots + DOM inspection, slow but universal

    Learned and Vision store per-form state (_mapped_fields), so fresh
    instances are created each time to prevent concurrent flows from colliding.

    When a live Playwright page is available (after navigation), prefer
    get_adapter_with_page(url, page) which adds an iframe-presence fallback
    for embedded ATS forms on non-ATS-domain URLs (e.g. example-company.com
    embedding a Greenhouse iframe).
    """
    for adapter in DEDICATED_ADAPTERS:
        if adapter.detect(url):
            return adapter

    # Learned adapter — fresh instance per form (stores per-form state)
    learned = LearnedFormAdapter()
    if learned.detect(url):
        return learned

    # Vision fallback — fresh instance per form
    return VisionFormAdapter()


async def get_adapter_with_page(url: str, page) -> BaseFormAdapter:
    """Return the best adapter for this URL + live page, with iframe fallback.

    Same cascade as get_adapter() but adds a second pass: when no dedicated
    adapter claims the URL, probe the live page for ATS-branded iframes.
    This handles embedded career pages like example-company.com/careers/<req-id>
    which embed a Greenhouse form in iframe#grnhse_iframe even though the
    host URL does not contain 'greenhouse.io'.

    Pass 1 — URL match (fast, no page access):
        Same as get_adapter(). Returns immediately if any dedicated adapter
        claims the URL.

    Pass 2 — iframe probe (async, requires live page):
        Each dedicated adapter's detect_iframe_host() is called in cascade
        order. The first adapter whose IFRAME_SELECTORS match an iframe
        present on the page wins and a fresh instance is returned.

    Pass 3 — Learned / Vision fallback:
        Same as get_adapter().

    The page argument must already be loaded (navigate first, then call this).
    """
    # Pass 1: fast URL-only detection (unchanged from get_adapter)
    for adapter in DEDICATED_ADAPTERS:
        if adapter.detect(url):
            return adapter

    # Pass 2: iframe-presence probe on the live page
    if page is not None:
        for adapter in DEDICATED_ADAPTERS:
            try:
                matched_sel = await adapter.detect_iframe_host(page)
                if matched_sel is not None:
                    # Return a fresh instance (singletons are not safe for
                    # per-form state like _iframe_host_cached)
                    return type(adapter)()
            except Exception:
                # Never let a probe failure block the cascade
                pass

    # Pass 3: Learned / Vision fallback
    learned = LearnedFormAdapter()
    if learned.detect(url):
        return learned

    return VisionFormAdapter()
