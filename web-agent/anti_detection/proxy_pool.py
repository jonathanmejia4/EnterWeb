"""
VPS Proxy Pool Manager

Manages a pool of VPS proxies for web scraping at scale.

Based on: .claude/guidelines/marketing/PROXY_INFRASTRUCTURE.md (lines 209-277)

Features:
- Round-robin proxy rotation
- Automatic retry on failure
- Failed proxy tracking and recovery
- Performance statistics
- Support for authenticated proxies

Usage:
    from anti_detection.proxy_pool import ProxyPool

    # Define proxy list
    PROXIES = [
        {'host': '1.2.3.4', 'port': 3128, 'user': 'proxyuser', 'pass': 'password'},
        {'host': '5.6.7.8', 'port': 3128, 'user': 'proxyuser', 'pass': 'password'},
    ]

    # Create pool
    pool = ProxyPool(PROXIES)

    # Fetch with automatic rotation and retry
    response = pool.fetch('https://example.com')
    if response:
        print(response.text)

    # Get stats
    stats = pool.get_stats()
    print(f"Success rate: {stats['success_rate']:.1%}")
"""

import random
import requests
import logging
import time
from itertools import cycle
from typing import List, Dict, Optional, Any
from datetime import datetime, timedelta
from urllib.parse import urlparse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class ProxyPool:
    """
    Manages pool of VPS proxies with rotation and failure handling

    Based on PROXY_INFRASTRUCTURE.md specification (Phase 2: VPS Proxy Network)
    """

    def __init__(
        self,
        proxies: List[Dict[str, Any]],
        rotation_strategy: str = 'round-robin',
        max_retries: int = 3,
        failure_timeout: int = 300  # 5 minutes
    ):
        """
        Initialize proxy pool

        Args:
            proxies: List of proxy configurations
                [
                    {'host': '1.2.3.4', 'port': 3128, 'user': 'x', 'pass': 'y'},
                    {'host': '5.6.7.8', 'port': 3128, 'user': 'x', 'pass': 'y'},
                ]
            rotation_strategy: 'round-robin', 'random', or 'least-used'
            max_retries: Maximum retry attempts per request
            failure_timeout: Seconds before retrying a failed proxy

        Example:
            >>> proxies = [{'host': '1.2.3.4', 'port': 3128}]
            >>> pool = ProxyPool(proxies)
        """
        if not proxies:
            raise ValueError("Proxy list cannot be empty")

        self.proxies = proxies
        self.rotation_strategy = rotation_strategy
        self.max_retries = max_retries
        self.failure_timeout = failure_timeout

        # Rotation state
        self.proxy_cycle = cycle(proxies)
        self.current_index = 0

        # Failure tracking
        self.failed_proxies: Dict[str, datetime] = {}

        # Statistics
        self.stats = {
            'total_requests': 0,
            'successful_requests': 0,
            'failed_requests': 0,
            'proxy_usage': {self._proxy_key(p): 0 for p in proxies},
            'proxy_failures': {self._proxy_key(p): 0 for p in proxies},
        }

    def _proxy_key(self, proxy: Dict) -> str:
        """Generate unique key for proxy"""
        return f"{proxy['host']}:{proxy['port']}"

    def _is_proxy_failed(self, proxy: Dict) -> bool:
        """Check if proxy is currently marked as failed"""
        proxy_key = self._proxy_key(proxy)

        if proxy_key not in self.failed_proxies:
            return False

        # Check if failure timeout has passed
        failed_at = self.failed_proxies[proxy_key]
        if datetime.now() - failed_at > timedelta(seconds=self.failure_timeout):
            # Timeout passed, remove from failed list
            logger.info(f"Proxy {proxy_key} recovered from failure")
            del self.failed_proxies[proxy_key]
            return False

        return True

    def get_proxy(self) -> Dict:
        """
        Get next proxy based on rotation strategy

        Returns:
            Proxy configuration dict

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128}])
            >>> proxy = pool.get_proxy()
            >>> print(proxy['host'])
            '1.2.3.4'
        """
        if self.rotation_strategy == 'round-robin':
            return self._get_round_robin()
        elif self.rotation_strategy == 'random':
            return self._get_random()
        elif self.rotation_strategy == 'least-used':
            return self._get_least_used()
        else:
            raise ValueError(f"Unknown rotation strategy: {self.rotation_strategy}")

    def _get_round_robin(self) -> Dict:
        """Round-robin proxy selection"""
        # Try up to len(proxies) times to find non-failed proxy
        for _ in range(len(self.proxies)):
            proxy = next(self.proxy_cycle)
            if not self._is_proxy_failed(proxy):
                return proxy

        # All proxies failed, use least-recently-failed
        logger.warning("All proxies failed, using least-recently-failed")
        oldest_failed = min(
            self.failed_proxies.items(),
            key=lambda x: x[1]
        )
        # Find proxy with this key
        for proxy in self.proxies:
            if self._proxy_key(proxy) == oldest_failed[0]:
                return proxy
        # Fallback to first proxy
        return self.proxies[0]

    def _get_random(self) -> Dict:
        """Random proxy selection"""
        available = [p for p in self.proxies if not self._is_proxy_failed(p)]

        if available:
            return random.choice(available)

        # All failed, pick random
        logger.warning("All proxies failed, using random")
        return random.choice(self.proxies)

    def _get_least_used(self) -> Dict:
        """Least-used proxy selection"""
        available = [p for p in self.proxies if not self._is_proxy_failed(p)]

        if not available:
            logger.warning("All proxies failed, using least-used anyway")
            available = self.proxies

        # Sort by usage count
        return min(
            available,
            key=lambda p: self.stats['proxy_usage'][self._proxy_key(p)]
        )

    def format_proxy(self, proxy: Dict) -> Dict[str, str]:
        """
        Format proxy for requests library

        Args:
            proxy: Proxy configuration

        Returns:
            Dict formatted for requests.get(proxies=...)

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128, 'user': 'u', 'pass': 'p'}])
            >>> formatted = pool.format_proxy(pool.proxies[0])
            >>> print(formatted['http'])
            'http://u:p@1.2.3.4:3128'
        """
        if 'user' in proxy and 'pass' in proxy:
            # Authenticated proxy
            auth = f"{proxy['user']}:{proxy['pass']}"
            url = f"http://{auth}@{proxy['host']}:{proxy['port']}"
        else:
            # No authentication
            url = f"http://{proxy['host']}:{proxy['port']}"

        return {
            'http': url,
            'https': url
        }

    def mark_failed(self, proxy: Dict):
        """
        Mark proxy as temporarily failed

        Args:
            proxy: Proxy that failed

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128}])
            >>> pool.mark_failed(pool.proxies[0])
        """
        proxy_key = self._proxy_key(proxy)
        self.failed_proxies[proxy_key] = datetime.now()
        self.stats['proxy_failures'][proxy_key] += 1

        logger.warning(
            f"Proxy {proxy_key} marked as failed "
            f"(timeout: {self.failure_timeout}s)"
        )

    def reset_failed(self):
        """
        Reset all failed proxies (manual recovery)

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128}])
            >>> pool.reset_failed()  # Clear all failures
        """
        count = len(self.failed_proxies)
        self.failed_proxies.clear()
        logger.info(f"Reset {count} failed proxies")

    def fetch(
        self,
        url: str,
        method: str = 'GET',
        timeout: int = 30,
        **kwargs
    ) -> Optional[requests.Response]:
        """
        Fetch URL with automatic proxy rotation and retry

        Args:
            url: URL to fetch
            method: HTTP method ('GET', 'POST', etc.)
            timeout: Request timeout in seconds
            **kwargs: Additional arguments for requests.request()

        Returns:
            Response object if successful, None if all retries failed

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128}])
            >>> response = pool.fetch('https://example.com')
            >>> if response:
            ...     print(response.status_code)
        """
        self.stats['total_requests'] += 1

        for attempt in range(self.max_retries):
            proxy = self.get_proxy()
            proxy_key = self._proxy_key(proxy)

            try:
                logger.debug(f"Attempt {attempt + 1}/{self.max_retries} using {proxy_key}")

                # Track usage
                self.stats['proxy_usage'][proxy_key] += 1

                # Make request
                response = requests.request(
                    method,
                    url,
                    proxies=self.format_proxy(proxy),
                    timeout=timeout,
                    **kwargs
                )

                # Success
                self.stats['successful_requests'] += 1
                logger.debug(f"Success with {proxy_key}: {response.status_code}")
                return response

            except requests.exceptions.ProxyError as e:
                logger.warning(f"Proxy error with {proxy_key}: {e}")
                self.mark_failed(proxy)

            except requests.exceptions.Timeout as e:
                logger.warning(f"Timeout with {proxy_key}: {e}")
                # Don't mark as failed for timeout, might be target site issue

            except requests.exceptions.RequestException as e:
                logger.warning(f"Request failed with {proxy_key}: {e}")
                self.mark_failed(proxy)

            # Add delay before retry
            if attempt < self.max_retries - 1:
                time.sleep(1 * (attempt + 1))  # Exponential backoff

        # All retries failed
        self.stats['failed_requests'] += 1
        logger.error(f"All {self.max_retries} retries failed for {url}")
        return None

    def get_stats(self) -> Dict[str, Any]:
        """
        Get proxy pool statistics

        Returns:
            Dictionary with pool stats

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128}])
            >>> stats = pool.get_stats()
            >>> print(f"Success rate: {stats['success_rate']:.1%}")
        """
        total = self.stats['total_requests']
        success_rate = self.stats['successful_requests'] / total if total > 0 else 0

        return {
            'total_requests': total,
            'successful_requests': self.stats['successful_requests'],
            'failed_requests': self.stats['failed_requests'],
            'success_rate': success_rate,
            'active_proxies': len(self.proxies) - len(self.failed_proxies),
            'failed_proxies': len(self.failed_proxies),
            'proxy_usage': self.stats['proxy_usage'],
            'proxy_failures': self.stats['proxy_failures'],
        }

    def health_check(self, test_url: str = 'https://httpbin.org/ip') -> Dict[str, bool]:
        """
        Check health of all proxies

        Args:
            test_url: URL to test proxies against

        Returns:
            Dict mapping proxy_key -> is_healthy

        Example:
            >>> pool = ProxyPool([{'host': '1.2.3.4', 'port': 3128}])
            >>> health = pool.health_check()
            >>> for proxy_key, is_healthy in health.items():
            ...     print(f"{proxy_key}: {'OK' if is_healthy else 'FAILED'}")
        """
        results = {}

        for i, proxy in enumerate(self.proxies):
            proxy_key = self._proxy_key(proxy)

            # Delay between proxy tests (skip before the first one)
            if i > 0:
                time.sleep(random.uniform(1, 2))

            try:
                response = requests.get(
                    test_url,
                    proxies=self.format_proxy(proxy),
                    timeout=10
                )
                results[proxy_key] = response.status_code == 200

                if results[proxy_key]:
                    logger.info(f"Health check PASS: {proxy_key}")
                else:
                    logger.warning(f"Health check FAIL: {proxy_key} (status {response.status_code})")

            except Exception as e:
                logger.warning(f"Health check FAIL: {proxy_key} ({e})")
                results[proxy_key] = False

        return results


# Example usage and testing
if __name__ == '__main__':
    print("Proxy Pool Demo")
    print("=" * 60)

    # Example proxy list (these are fake, replace with real proxies)
    EXAMPLE_PROXIES = [
        {'host': 'proxy1.example.com', 'port': 3128, 'user': 'user1', 'pass': 'pass1'},
        {'host': 'proxy2.example.com', 'port': 3128, 'user': 'user2', 'pass': 'pass2'},
        {'host': 'proxy3.example.com', 'port': 3128, 'user': 'user3', 'pass': 'pass3'},
    ]

    print("\nNOTE: This is a demo with fake proxies.")
    print("Replace EXAMPLE_PROXIES with real VPS proxy addresses.\n")

    # Create pool
    pool = ProxyPool(
        EXAMPLE_PROXIES,
        rotation_strategy='round-robin',
        max_retries=3
    )

    print(f"Pool initialized with {len(EXAMPLE_PROXIES)} proxies")
    print(f"Rotation strategy: {pool.rotation_strategy}")
    print(f"Max retries: {pool.max_retries}")

    # Show proxy format
    print("\nProxy format example:")
    formatted = pool.format_proxy(EXAMPLE_PROXIES[0])
    print(f"  {formatted['http']}")

    # Get stats
    print("\nInitial statistics:")
    stats = pool.get_stats()
    for key, value in stats.items():
        if key == 'success_rate':
            print(f"  {key}: {value:.1%}")
        elif key in ('proxy_usage', 'proxy_failures'):
            print(f"  {key}: {len(value)} proxies tracked")
        else:
            print(f"  {key}: {value}")

    print("\n" + "=" * 60)
    print("\nTo use with real proxies:")
    print("1. Set up VPS servers with Squid proxy (see PROXY_INFRASTRUCTURE.md)")
    print("2. Replace EXAMPLE_PROXIES with real proxy addresses")
    print("3. Test with: response = pool.fetch('https://httpbin.org/ip')")
