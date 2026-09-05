"""
ScraplingFallbackMixin — Opt-in fallback scraping via Scrapling library.

Provides _scrapling_fallback() method that any ScraperAdapter subclass can
call when its primary scraping method fails. Uses Scrapling's fetcher classes
for TLS fingerprint spoofing, anti-bot bypass, and self-healing selectors.

Design:
- Mixin lives at the adapter level, NOT the dispatcher level
- Dispatcher is completely unaware — it just sees one ScraperResult per adapter
- Health service, circuit breaker, concurrency controls all work unchanged
- All scrapling imports are lazy (inside methods) — graceful ImportError if not installed

Usage:
    class MyAdapter(ScraplingFallbackMixin, ScraperAdapter):
        tool_id = "my_tool"

        def __init__(self, db):
            super().__init__(db)
            from anti_detection.scrapling_config import get_scrapling_config
            cfg = get_scrapling_config(self.tool_id)
            if cfg:
                self.scrapling_fallback_enabled = cfg.get("enabled", False)
                self.scrapling_fetcher_type = cfg.get("fetcher_type", "basic")
                self.scrapling_fallback_url_template = cfg.get("url_template", "")
                self.scrapling_selectors = cfg.get("selectors", {})
                self.scrapling_timeout = cfg.get("timeout", 30)

        async def run(self, query, city, state, industry, config):
            result = await self._run_primary(...)
            if result.error and not self._is_non_retriable_error(result.error):
                return await self._scrapling_fallback(query, city, state, industry, config)
            return result
"""

import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Errors that should NOT trigger Scrapling fallback — these indicate
# permanent failures (auth, ToS, missing config) not transient scrape failures
NON_RETRIABLE_PATTERNS = [
    "blocked", "tos", "terms of service",
    "api key", "not configured", "authentication",
    "not_recommended", "escalated", "not found",
]


class ScraplingFallbackMixin:
    """
    Mixin that adds Scrapling-based fallback scraping to any ScraperAdapter.

    Class attributes (set by subclass or loaded from scrapling_config):
        scrapling_fallback_enabled: bool — Master switch (default: False)
        scrapling_fetcher_type: str — "basic", "stealthy", or "dynamic"
        scrapling_fallback_url_template: str — URL with {query}, {city}, {state}, {industry}
        scrapling_selectors: dict — CSS selectors for data extraction
        scrapling_timeout: int — Timeout in seconds (default: 30)
    """

    scrapling_fallback_enabled: bool = False
    scrapling_fetcher_type: str = "basic"
    scrapling_fallback_url_template: str = ""
    scrapling_selectors: dict = {}
    scrapling_timeout: int = 30

    def _is_non_retriable_error(self, error: str) -> bool:
        """Check if error should NOT trigger Scrapling fallback."""
        if not error:
            return True
        error_lower = error.lower()
        return any(pattern in error_lower for pattern in NON_RETRIABLE_PATTERNS)

    async def _scrapling_fallback(
        self,
        query: str,
        city: str,
        state: str,
        industry: str,
        config: dict,
    ) -> "ScraperResult":
        """
        Fallback scrape using Scrapling library.

        Builds URL from template, fetches with configured fetcher backend,
        extracts data using CSS selectors, normalizes through the adapter's
        existing normalize() method.

        Returns:
            ScraperResult — same type the adapter's run() would return
        """
        from job_scrapers.dispatcher import ScraperResult

        if not self.scrapling_fallback_enabled:
            return ScraperResult(
                tool_id=self.tool_id,
                error="Scrapling fallback not enabled for this adapter",
                raw_count=0,
                companies=[],
            )

        if not self.scrapling_fallback_url_template:
            return ScraperResult(
                tool_id=self.tool_id,
                error="Scrapling fallback URL template not configured",
                raw_count=0,
                companies=[],
            )

        start_time = time.time()

        try:
            # Build target URL from template
            url = self.scrapling_fallback_url_template.format(
                query=(query or "").replace(" ", "+"),
                city=(city or "").replace(" ", "+"),
                state=state or "",
                industry=(industry or query or "").replace(" ", "+"),
            )

            logger.info(
                f"[scrapling-fallback] {self.tool_id}: fetching {url} "
                f"(fetcher={self.scrapling_fetcher_type})"
            )

            # Fetch page using configured backend
            page = await self._scrapling_fetch(url)

            # Extract listings using CSS selectors
            raw_results = self._scrapling_extract(page, city, state, industry)

            # Normalize using the adapter's existing normalize() method
            normalized = self.normalize(raw_results)

            duration = time.time() - start_time
            logger.info(
                f"[scrapling-fallback] SUCCESS {self.tool_id}: "
                f"{len(normalized)} companies from {len(raw_results)} raw "
                f"({duration:.1f}s, fetcher={self.scrapling_fetcher_type})"
            )

            return ScraperResult(
                tool_id=self.tool_id,
                companies=normalized,
                raw_count=len(raw_results),
                duration_seconds=duration,
            )

        except ImportError as e:
            duration = time.time() - start_time
            logger.warning(f"[scrapling-fallback] FAILED {self.tool_id}: scrapling not installed: {e}")
            return ScraperResult(
                tool_id=self.tool_id,
                error=f"Scrapling library not available: {e}",
                raw_count=0,
                companies=[],
                duration_seconds=duration,
            )
        except Exception as e:
            duration = time.time() - start_time
            logger.warning(
                f"[scrapling-fallback] FAILED {self.tool_id}: {e} ({duration:.1f}s)",
                exc_info=True,
            )
            return ScraperResult(
                tool_id=self.tool_id,
                error=f"Scrapling fallback error: {e}",
                raw_count=0,
                companies=[],
                duration_seconds=duration,
            )

    async def _scrapling_fetch(self, url: str):
        """
        Fetch a URL using the configured Scrapling fetcher backend.

        Returns a Scrapling page/response object with CSS/XPath selection.
        """
        if self.scrapling_fetcher_type == "stealthy":
            from scrapling.fetchers import StealthyFetcher
            page = StealthyFetcher.fetch(
                url,
                headless=True,
            )
        elif self.scrapling_fetcher_type == "dynamic":
            from scrapling.fetchers import PlayWrightFetcher
            page = PlayWrightFetcher.fetch(
                url,
                headless=True,
            )
        else:
            # "basic" — fastest, no browser needed
            from scrapling.fetchers import Fetcher
            page = Fetcher.get(
                url,
                stealthy_headers=True,
                timeout=self.scrapling_timeout,
            )

        return page

    def _scrapling_extract(
        self, page, city: str, state: str, industry: str
    ) -> list[dict]:
        """
        Extract business listings from a Scrapling page using CSS selectors.

        Uses self.scrapling_selectors dict:
            listing_container: CSS selector for each listing element
            name: CSS selector for business name within listing
            phone: CSS selector for phone number
            address: CSS selector for street address
            website: CSS selector for website link
            (additional custom selectors are supported)

        Returns:
            List of raw dicts ready for the adapter's normalize() method
        """
        selectors = self.scrapling_selectors
        container_sel = selectors.get("listing_container", ".result")

        listings = page.css(container_sel)
        if not listings:
            logger.warning(
                f"[scrapling-fallback] {self.tool_id}: no listings found "
                f"with selector '{container_sel}'"
            )
            return []

        results = []
        for listing in listings:
            item = {}

            for field, selector in selectors.items():
                if field == "listing_container":
                    continue

                try:
                    if field == "website":
                        # For website links, extract the href attribute
                        el = listing.css(selector)
                        if el:
                            href = el[0].attrib.get("href", "")
                            if href and href != "#":
                                item[field] = href
                    else:
                        # For text fields, get text content
                        el = listing.css(selector)
                        if el:
                            text = el[0].text
                            if text and text.strip():
                                item[field] = text.strip()
                except Exception:
                    continue

            # Inject location context from search params if not extracted
            if "city" not in item and city:
                item["city"] = city
            if "state" not in item and state:
                item["state"] = state

            # Only keep items with at least a name
            if item.get("name"):
                results.append(item)

        logger.info(
            f"[scrapling-fallback] {self.tool_id}: extracted {len(results)} "
            f"listings from {len(listings)} containers"
        )
        return results
