"""
Rate Limiter for Marketing Tools

Implements token bucket algorithm to enforce rate limits on:
- Website scraping (polite crawling)
- API calls (respect quotas)
- Per-domain requests (avoid bans)

Usage:
    limiter = RateLimiter()

    # Wait if needed, then proceed
    limiter.wait_if_needed('website', 'example.com')
    response = requests.get('https://example.com')

    # Check if allowed without blocking
    if limiter.is_allowed('serpapi'):
        result = serpapi.search(...)
"""

import os
import time
import threading
from typing import Dict, Optional
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class RateLimit:
    """Rate limit configuration."""
    max_requests: int           # Maximum requests allowed
    time_window_seconds: int    # Time window for max_requests
    min_delay_seconds: float    # Minimum delay between requests


class RateLimiter:
    """
    Token bucket rate limiter supporting multiple resources and domains.

    Supports:
    - Global resource limits (e.g., 100 SerpAPI calls/day)
    - Per-domain limits (e.g., 60 requests/min to any single website)
    - Minimum delays between requests
    """

    # Predefined rate limits from Tool 56 spec
    LIMITS = {
        # --- Generic resource limits ---
        'website': RateLimit(max_requests=60, time_window_seconds=60, min_delay_seconds=1.0),
        'serpapi': RateLimit(max_requests=100, time_window_seconds=86400, min_delay_seconds=0.5),  # 100/day
        'per_company': RateLimit(max_requests=1, time_window_seconds=10, min_delay_seconds=10.0),

        # --- Per-tool API rate limits (Phase 20d) ---
        # API-based: daily quota limits matching provider free tiers
        'google_maps': RateLimit(max_requests=500, time_window_seconds=86400, min_delay_seconds=0.2),
        'yelp': RateLimit(max_requests=500, time_window_seconds=86400, min_delay_seconds=0.2),
        # Web scrapers: hourly polite-crawl limits
        'bbb': RateLimit(max_requests=30, time_window_seconds=3600, min_delay_seconds=2.0),
        'yellow_pages': RateLimit(max_requests=30, time_window_seconds=3600, min_delay_seconds=2.0),
        'apple_maps': RateLimit(max_requests=10, time_window_seconds=3600, min_delay_seconds=3.0),
        'job_board': RateLimit(max_requests=30, time_window_seconds=3600, min_delay_seconds=2.0),
        'new_business': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=2.0),
        'new_competitor': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=2.0),
        'equipment_supplier': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=2.0),
        'industry_assoc': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=2.0),
        # Government sites: extra conservative
        'state_license': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=2.5),
        'permit_database': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=3.0),
        'property': RateLimit(max_requests=15, time_window_seconds=3600, min_delay_seconds=3.0),
        'license': RateLimit(max_requests=15, time_window_seconds=3600, min_delay_seconds=2.5),
        'rfp': RateLimit(max_requests=15, time_window_seconds=3600, min_delay_seconds=2.5),
        'violations': RateLimit(max_requests=15, time_window_seconds=3600, min_delay_seconds=2.5),
        'utility': RateLimit(max_requests=15, time_window_seconds=3600, min_delay_seconds=2.5),
        'zoning': RateLimit(max_requests=15, time_window_seconds=3600, min_delay_seconds=3.0),
        # Playwright: resource-intensive, very conservative
        'slow_scraper': RateLimit(max_requests=10, time_window_seconds=3600, min_delay_seconds=5.0),
        # Listing extractor: browser-based, moderate
        'listing_extractor': RateLimit(max_requests=20, time_window_seconds=3600, min_delay_seconds=3.0),
    }

    def __init__(self, limits: Optional[Dict[str, RateLimit]] = None):
        """
        Initialize rate limiter.

        Args:
            limits: Optional custom rate limits (uses LIMITS if not provided)
        """
        self.limits = limits or self.LIMITS
        self.resource_history: Dict[str, list] = {}  # resource -> list of timestamps
        self.domain_history: Dict[str, list] = {}    # domain -> list of timestamps
        self.last_request: Dict[str, float] = {}     # key -> last request timestamp
        self.lock = threading.Lock()

    def wait_if_needed(self, resource: str, domain: Optional[str] = None) -> None:
        """
        Block until request is allowed under rate limits.

        Args:
            resource: Resource type ('website', 'serpapi', 'per_company')
            domain: Optional domain for per-domain limiting
        """
        while not self.is_allowed(resource, domain):
            time.sleep(0.1)  # Check every 100ms

    def is_allowed(self, resource: str, domain: Optional[str] = None) -> bool:
        """
        Check if request is allowed under rate limits.

        Args:
            resource: Resource type ('website', 'serpapi', 'per_company')
            domain: Optional domain for per-domain limiting

        Returns:
            bool: True if request is allowed, False if should wait
        """
        with self.lock:
            limit = self.limits.get(resource)
            if not limit:
                return True  # No limit defined, allow

            now = time.time()
            key = f"{resource}:{domain}" if domain else resource

            # Check minimum delay
            if key in self.last_request:
                elapsed = now - self.last_request[key]
                if elapsed < limit.min_delay_seconds:
                    return False

            # Check request count in time window
            history = self.resource_history.get(key, [])

            # Remove expired timestamps
            cutoff = now - limit.time_window_seconds
            history = [ts for ts in history if ts > cutoff]

            # Check if under limit
            if len(history) >= limit.max_requests:
                return False

            # Record this request
            history.append(now)
            self.resource_history[key] = history
            self.last_request[key] = now

            return True

    def get_wait_time(self, resource: str, domain: Optional[str] = None) -> float:
        """
        Get seconds to wait until request is allowed.

        Args:
            resource: Resource type
            domain: Optional domain

        Returns:
            float: Seconds to wait (0.0 if request allowed now)
        """
        with self.lock:
            limit = self.limits.get(resource)
            if not limit:
                return 0.0

            now = time.time()
            key = f"{resource}:{domain}" if domain else resource

            # Check minimum delay
            if key in self.last_request:
                elapsed = now - self.last_request[key]
                if elapsed < limit.min_delay_seconds:
                    return limit.min_delay_seconds - elapsed

            # Check request count
            history = self.resource_history.get(key, [])
            cutoff = now - limit.time_window_seconds
            history = [ts for ts in history if ts > cutoff]

            if len(history) < limit.max_requests:
                return 0.0

            # Calculate wait time until oldest request expires
            oldest = min(history)
            wait = (oldest + limit.time_window_seconds) - now
            return max(wait, 0.0)

    def reset(self, resource: Optional[str] = None) -> None:
        """
        Reset rate limit history.

        Args:
            resource: Optional resource to reset (resets all if None)
        """
        with self.lock:
            if resource:
                keys_to_remove = [k for k in self.resource_history.keys() if k.startswith(resource)]
                for key in keys_to_remove:
                    del self.resource_history[key]
                    if key in self.last_request:
                        del self.last_request[key]
            else:
                self.resource_history.clear()
                self.last_request.clear()

    def wait_if_needed_global(self) -> None:
        """Block until global outbound rate limit allows another request."""
        while not self._check_global_allowed():
            time.sleep(0.05)

    def _check_global_allowed(self) -> bool:
        """Check and record if global outbound rate limit allows next request."""
        with self.lock:
            now = time.time()
            key = "_GLOBAL_OUTBOUND_"
            history = self.resource_history.get(key, [])
            cutoff = now - GLOBAL_OUTBOUND_LIMIT.time_window_seconds
            history = [ts for ts in history if ts > cutoff]

            if len(history) >= GLOBAL_OUTBOUND_LIMIT.max_requests:
                return False

            history.append(now)
            self.resource_history[key] = history
            return True

    def get_stats(self, resource: str) -> Dict[str, any]:
        """
        Get rate limit statistics for a resource.

        Args:
            resource: Resource type

        Returns:
            dict: Statistics including current usage and limits
        """
        with self.lock:
            limit = self.limits.get(resource)
            if not limit:
                return {'error': 'Unknown resource'}

            now = time.time()
            history = self.resource_history.get(resource, [])
            cutoff = now - limit.time_window_seconds
            current_count = len([ts for ts in history if ts > cutoff])

            return {
                'resource': resource,
                'current_count': current_count,
                'max_requests': limit.max_requests,
                'time_window_seconds': limit.time_window_seconds,
                'usage_percent': (current_count / limit.max_requests) * 100,
                'wait_time_seconds': self.get_wait_time(resource)
            }


# Global outbound rate limit — caps ALL outbound HTTP requests combined
GLOBAL_OUTBOUND_LIMIT = RateLimit(
    max_requests=int(os.getenv("GLOBAL_OUTBOUND_MAX_REQUESTS", "100")),
    time_window_seconds=int(os.getenv("GLOBAL_OUTBOUND_TIME_WINDOW", "10")),
    min_delay_seconds=0.0,
)

# Global rate limiter instance (shared across all tools)
_global_limiter = None

def get_rate_limiter() -> RateLimiter:
    """Get or create global rate limiter instance."""
    global _global_limiter
    if _global_limiter is None:
        _global_limiter = RateLimiter()
    return _global_limiter


def wait_for_global_outbound() -> None:
    """Wait if needed before making any outbound HTTP request."""
    get_rate_limiter().wait_if_needed_global()


# Convenience functions
def wait_for_website(domain: str) -> None:
    """Wait if needed before scraping a website."""
    limiter = get_rate_limiter()
    limiter.wait_if_needed('website', domain)

def wait_for_api(api_name: str) -> None:
    """Wait if needed before calling an API."""
    limiter = get_rate_limiter()
    limiter.wait_if_needed(api_name)

def is_api_allowed(api_name: str) -> bool:
    """Check if API call is allowed without blocking."""
    limiter = get_rate_limiter()
    return limiter.is_allowed(api_name)
