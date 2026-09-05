"""
Cloudflare Fetcher - Playwright-based fetcher for Cloudflare-protected sites

This module provides a drop-in replacement for requests.get() that can handle
Cloudflare protection using Playwright browser automation and optional
Turnstile CAPTCHA solving.

Usage:
    # Simple usage (like requests)
    from anti_detection.cloudflare_fetcher import CloudflareFetcher

    fetcher = CloudflareFetcher()
    html = fetcher.fetch("https://www.yellowpages.com/search?...")

    # With existing scraper
    from anti_detection.cloudflare_fetcher import CloudflareFetcher

    fetcher = CloudflareFetcher()
    html = fetcher.fetch(url)
    soup = BeautifulSoup(html, 'html.parser')
    # ... rest of parsing logic unchanged

Features:
    - Playwright browser (executes JavaScript)
    - Stealth mode (avoids bot detection)
    - Cloudflare Turnstile detection and solving
    - Human-like delays and behavior
    - Reusable browser session for efficiency

Requirements:
    pip install playwright
    playwright install chromium

    For CAPTCHA solving (optional):
    pip install httpx  # For capsolver API calls

Cost:
    - Playwright: Free
    - Capsolver (if CAPTCHA solving needed): ~$0.001-0.002 per solve
"""

import asyncio
import logging
import os
import random
import time
from typing import Optional, Dict, Any
from dataclasses import dataclass

try:
    from anti_detection.browser_compat import async_playwright, sync_playwright
    from playwright.async_api import Page, Browser
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    print("Warning: Playwright not installed. Run: pip install playwright && playwright install chromium")

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


@dataclass
class FetchResult:
    """Result of a fetch operation."""
    success: bool
    html: Optional[str]
    url: str
    status_code: Optional[int]
    cloudflare_detected: bool
    captcha_solved: bool
    error: Optional[str] = None


class CloudflareFetcher:
    """
    Playwright-based fetcher that handles Cloudflare protection.

    This is designed as a drop-in replacement for requests.get() when
    dealing with Cloudflare-protected sites.

    Example:
        >>> fetcher = CloudflareFetcher()
        >>> html = fetcher.fetch("https://www.yellowpages.com/hvac/austin-tx")
        >>> soup = BeautifulSoup(html, 'html.parser')
        >>> # ... parse as normal
    """

    # Cloudflare challenge-page detection patterns.
    # NOTE: "cloudflare" alone is too broad — many sites use Cloudflare CDN
    # and mention it in scripts/headers without actually blocking.  Only match
    # indicators that appear on actual challenge/interstitial pages.
    CF_PATTERNS = [
        "cf-browser-verification",
        "cf_chl_opt",
        "Checking your browser",
        "cf-turnstile",
        "challenges.cloudflare.com",
        "Just a moment...",
        "Enable JavaScript and cookies",
    ]

    # Turnstile iframe pattern
    TURNSTILE_FRAME = "challenges.cloudflare.com/cdn-cgi/challenge-platform"

    def __init__(
        self,
        headless: bool = True,
        capsolver_api_key: Optional[str] = None,
        min_delay: float = 2.0,
        max_delay: float = 5.0,
        timeout: int = 60000,
    ):
        """
        Initialize the Cloudflare fetcher.

        Args:
            headless: Run browser in headless mode (default: True)
            capsolver_api_key: API key for Capsolver (for CAPTCHA solving)
                              If not provided, checks CAPSOLVER_API_KEY env var
            min_delay: Minimum delay between actions (seconds)
            max_delay: Maximum delay between actions (seconds)
            timeout: Page load timeout in milliseconds
        """
        if not PLAYWRIGHT_AVAILABLE:
            raise ImportError(
                "Playwright is required. Install with:\n"
                "pip install playwright && playwright install chromium"
            )

        self.headless = headless
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.timeout = timeout

        # Capsolver API key (for Turnstile solving)
        self.capsolver_api_key = capsolver_api_key or os.environ.get("CAPSOLVER_API_KEY")

        # Browser will be lazily initialized
        self._playwright = None
        self._browser = None
        self._context = None

        # Stats
        self.requests_made = 0
        self.cloudflare_bypassed = 0
        self.captchas_solved = 0

    def _random_delay(self):
        """Add human-like random delay."""
        delay = random.uniform(self.min_delay, self.max_delay)
        time.sleep(delay)

    def _get_stealth_args(self) -> list:
        """Get browser launch arguments for stealth."""
        return [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--disable-infobars",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-breakpad",
            "--disable-component-extensions-with-background-pages",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-extensions",
            "--disable-features=TranslateUI",
            "--disable-hang-monitor",
            "--disable-ipc-flooding-protection",
            "--disable-popup-blocking",
            "--disable-prompt-on-repost",
            "--disable-renderer-backgrounding",
            "--disable-sync",
            "--enable-features=NetworkService,NetworkServiceInProcess",
            "--force-color-profile=srgb",
            "--metrics-recording-only",
            "--no-first-run",
            "--password-store=basic",
            "--use-mock-keychain",
        ]

    def _init_browser_sync(self):
        """Initialize browser synchronously."""
        if self._browser is not None:
            return

        self._playwright = sync_playwright().start()

        # ENGINE NOTE: this module imports `sync_playwright` from the browser_compat shim (top of
        # file), so when patchright is installed (the stack DEFAULT — see requirements.txt) this IS
        # patchright's sync API and the browser is already patched at the engine level
        # (navigator.webdriver=false natively, CDP-clean). The add_init_script tricks below are only
        # a FALLBACK for when the shim degrades to stock Playwright — patchright neutralizes
        # main-world init-script overrides, so they're inert (harmless) under patchright.
        # PROXY (14D — the dominant detection lever on a datacenter IP): route through a residential
        # proxy when configured, mirroring browser_pool. Env: SCRAPING_PROXY_URL or PROXY_URL.
        proxy_url = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
        # Real Google Chrome (channel="chrome") when the HOST has it (most human); empty default =
        # bundled Chromium (the Railway/headless case). Falls back to bundled if the channel launch
        # fails. Env: CF_BROWSER_CHANNEL (then BROWSER_CHANNEL).
        channel = os.getenv("CF_BROWSER_CHANNEL", os.getenv("BROWSER_CHANNEL", "")).strip() or None
        # Headless override: CF_HEADLESS=0/false → headful (where a display exists, e.g. xvfb).
        _hl = os.getenv("CF_HEADLESS")
        headless = self.headless if _hl is None else (_hl.strip().lower() not in ("0", "false", "no"))
        launch_kwargs = {"headless": headless, "args": self._get_stealth_args()}
        if proxy_url:
            launch_kwargs["proxy"] = {"server": proxy_url}
        try:
            self._browser = (self._playwright.chromium.launch(channel=channel, **launch_kwargs)
                             if channel else self._playwright.chromium.launch(**launch_kwargs))
        except Exception:  # channel=chrome not available on this host → bundled Chromium
            self._browser = self._playwright.chromium.launch(**launch_kwargs)

        # Create context with a realistic, CURRENT viewport + user agent. UA is overridable via
        # CF_USER_AGENT; the default tracks the Chrome version the rest of the anti-detect stack
        # impersonates (curl_cffi Chrome 131) so the UA, TLS, and Client-Hints fingerprints stay
        # CONSISTENT — a UA that disagrees with the TLS fingerprint is itself a bot tell.
        _ua = os.getenv("CF_USER_AGENT") or (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
        self._context = self._browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=_ua,
            locale="en-US",
            timezone_id="America/Chicago",
        )

        # Add stealth scripts to every page
        self._context.add_init_script("""
            // navigator.webdriver — stock Playwright leaves this true; hide it. (Patchright sets this
            // natively at a lower level, but this fetcher runs on stock Playwright.)
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

            // window.chrome — headless Chrome omits this object; provide a plausible shape rather
            // than the bare {runtime:{}} stub (which is itself a known stealth-script tell).
            window.chrome = window.chrome || { runtime: {}, app: { isInstalled: false } };

            // permissions.query — align the Notifications answer with the real permission state.
            const originalQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (parameters) => (
                parameters.name === 'notifications' ?
                    Promise.resolve({ state: Notification.permission }) :
                    originalQuery(parameters)
            );

            // navigator.plugins — real Chrome reports a PluginArray of Plugin OBJECTS (the PDF-viewer
            // set), NOT the integer array [1,2,3,4,5] that screams 'stealth script'. Mock a faithful
            // 5-entry PDF plugin set so both the length AND the object shape match real Chrome.
            const _mk = (name, filename, desc) => ({ name: name, filename: filename, description: desc, length: 1 });
            const _plugins = [
                _mk('PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                _mk('Chrome PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                _mk('Chromium PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                _mk('Microsoft Edge PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
                _mk('WebKit built-in PDF', 'internal-pdf-viewer', 'Portable Document Format'),
            ];
            Object.defineProperty(navigator, 'plugins', {get: () => _plugins});

            // navigator.languages — match the en-US locale set on the context.
            Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
        """)

        logger.info("Browser initialized with stealth settings")

    def _detect_cloudflare(self, page_content: str) -> bool:
        """Check if page has an active Cloudflare challenge/block.

        Returns False for legitimate pages that merely use Cloudflare CDN.
        A real challenge page is typically < 15 KB and contains specific
        interstitial indicators.
        """
        content_lower = page_content.lower()

        # Large pages are almost certainly real content, not a challenge page.
        # Cloudflare interstitials are tiny (< 15 KB).
        if len(page_content) > 15000:
            return False

        for pattern in self.CF_PATTERNS:
            if pattern.lower() in content_lower:
                return True
        return False

    def _detect_turnstile(self, page) -> Optional[Dict[str, str]]:
        """
        Detect Turnstile CAPTCHA and extract site key.

        Returns:
            Dict with 'sitekey' if found, None otherwise
        """
        try:
            # Look for Turnstile iframe or widget
            turnstile = page.query_selector("[data-sitekey]")
            if turnstile:
                sitekey = turnstile.get_attribute("data-sitekey")
                if sitekey:
                    return {"sitekey": sitekey}

            # Try to find in page source
            content = page.content()
            import re
            match = re.search(r'data-sitekey=["\']([^"\']+)["\']', content)
            if match:
                return {"sitekey": match.group(1)}

            # Look for cf-turnstile class
            turnstile_div = page.query_selector(".cf-turnstile")
            if turnstile_div:
                sitekey = turnstile_div.get_attribute("data-sitekey")
                if sitekey:
                    return {"sitekey": sitekey}

        except Exception as e:
            logger.debug(f"Turnstile detection error: {e}")

        return None

    def _solve_turnstile(self, sitekey: str, page_url: str) -> Optional[str]:
        """
        Solve Turnstile CAPTCHA using Capsolver API.

        Args:
            sitekey: The Turnstile site key
            page_url: The URL of the page with the CAPTCHA

        Returns:
            Solved token string, or None if failed
        """
        if not self.capsolver_api_key:
            logger.warning("No Capsolver API key - cannot solve Turnstile")
            return None

        if not HTTPX_AVAILABLE:
            logger.warning("httpx not installed - cannot call Capsolver API")
            return None

        logger.info(f"Solving Turnstile CAPTCHA for {page_url}")

        try:
            # Create task
            create_response = httpx.post(
                "https://api.capsolver.com/createTask",
                json={
                    "clientKey": self.capsolver_api_key,
                    "task": {
                        "type": "AntiTurnstileTaskProxyLess",
                        "websiteURL": page_url,
                        "websiteKey": sitekey,
                    }
                },
                timeout=30,
            )
            if create_response.status_code not in (200, 201, 202):
                logger.warning(f"Capsolver createTask returned {create_response.status_code}: {create_response.text[:200]}")
                return None
            create_data = create_response.json()

            if create_data.get("errorId", 0) != 0:
                logger.error(f"Capsolver create error: {create_data}")
                return None

            task_id = create_data.get("taskId")
            if not task_id:
                logger.error("No task ID returned")
                return None

            # Poll for result
            for _ in range(60):  # Max 60 attempts (2 minutes)
                time.sleep(2)

                result_response = httpx.post(
                    "https://api.capsolver.com/getTaskResult",
                    json={
                        "clientKey": self.capsolver_api_key,
                        "taskId": task_id,
                    },
                    timeout=30,
                )
                if result_response.status_code not in (200, 201, 202):
                    logger.warning(f"Capsolver getTaskResult returned {result_response.status_code}: {result_response.text[:200]}")
                    continue
                result_data = result_response.json()

                status = result_data.get("status")
                if status == "ready":
                    token = result_data.get("solution", {}).get("token")
                    if token:
                        logger.info("Turnstile solved successfully")
                        self.captchas_solved += 1
                        return token
                elif status == "failed":
                    logger.error(f"Capsolver failed: {result_data}")
                    return None
                # else: still processing, continue polling

            logger.error("Capsolver timeout")
            return None

        except Exception as e:
            logger.error(f"Capsolver error: {e}")
            return None

    def _inject_turnstile_token(self, page, token: str) -> bool:
        """
        Inject solved Turnstile token into page.

        Returns:
            True if injection succeeded
        """
        try:
            # Find the turnstile response input
            page.evaluate(f"""
                // Find and fill the turnstile response
                const inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
                inputs.forEach(input => {{
                    input.value = "{token}";
                }});

                // Also try the callback approach
                if (typeof turnstile !== 'undefined' && turnstile.render) {{
                    // Turnstile callback might be registered
                    const callbacks = document.querySelectorAll('[data-callback]');
                    callbacks.forEach(el => {{
                        const callbackName = el.getAttribute('data-callback');
                        if (window[callbackName]) {{
                            window[callbackName]("{token}");
                        }}
                    }});
                }}

                // Try submitting form if present
                const form = document.querySelector('form');
                if (form) {{
                    form.submit();
                }}
            """)
            return True
        except Exception as e:
            logger.error(f"Token injection error: {e}")
            return False

    def fetch(self, url: str, wait_for_selector: Optional[str] = None) -> Optional[str]:
        """
        Fetch a URL, handling Cloudflare if present.

        This is the main method - use it like requests.get().

        Args:
            url: URL to fetch
            wait_for_selector: Optional CSS selector to wait for before returning

        Returns:
            HTML content as string, or None if failed

        Example:
            >>> fetcher = CloudflareFetcher()
            >>> html = fetcher.fetch("https://www.yellowpages.com/hvac/austin-tx")
            >>> if html:
            ...     soup = BeautifulSoup(html, 'html.parser')
        """
        result = self.fetch_detailed(url, wait_for_selector)
        return result.html if result.success else None

    def fetch_detailed(
        self,
        url: str,
        wait_for_selector: Optional[str] = None
    ) -> FetchResult:
        """
        Fetch URL with detailed result information.

        Returns:
            FetchResult with success status, HTML, and metadata
        """
        self._init_browser_sync()
        self.requests_made += 1

        page = None
        try:
            page = self._context.new_page()

            # Navigate to URL
            logger.info(f"Fetching: {url}")
            response = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout)

            # Initial delay to let JS run
            self._random_delay()

            # Get initial content
            content = page.content()
            cloudflare_detected = self._detect_cloudflare(content)
            captcha_solved = False

            if cloudflare_detected:
                logger.info("Cloudflare detected, attempting bypass...")

                # Wait a bit - sometimes Cloudflare resolves on its own
                time.sleep(5)

                # Try to wait for network idle, but don't fail if it times out
                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    logger.debug("Network idle timeout, continuing anyway")

                # Check again
                content = page.content()
                if not self._detect_cloudflare(content):
                    logger.info("Cloudflare bypassed with wait")
                    self.cloudflare_bypassed += 1
                else:
                    # Check for Turnstile CAPTCHA
                    turnstile_info = self._detect_turnstile(page)
                    if turnstile_info:
                        logger.info(f"Turnstile CAPTCHA detected: {turnstile_info}")
                        token = self._solve_turnstile(
                            turnstile_info["sitekey"],
                            url
                        )
                        if token:
                            if self._inject_turnstile_token(page, token):
                                captcha_solved = True
                                time.sleep(3)
                                page.wait_for_load_state("networkidle", timeout=10000)
                                content = page.content()
                                self.cloudflare_bypassed += 1
                    else:
                        # No Turnstile, might be JS challenge - wait longer
                        logger.info("Waiting for JS challenge to resolve...")
                        time.sleep(8)

                        # Scroll and move mouse to look more human
                        try:
                            page.mouse.move(500, 300)
                            page.mouse.wheel(0, 200)
                            time.sleep(2)
                        except Exception:
                            pass

                        # Try waiting for content again
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=10000)
                        except Exception:
                            pass

                        content = page.content()
                        if not self._detect_cloudflare(content):
                            self.cloudflare_bypassed += 1

            # Wait for specific selector if requested
            if wait_for_selector:
                try:
                    page.wait_for_selector(wait_for_selector, timeout=10000)
                    content = page.content()
                except Exception as e:
                    logger.warning(f"Selector wait timeout: {wait_for_selector}")

            # Final content
            content = page.content()
            status_code = response.status if response else None

            # Check if we're still on Cloudflare
            still_cloudflare = self._detect_cloudflare(content)

            return FetchResult(
                success=not still_cloudflare,
                html=content if not still_cloudflare else None,
                url=page.url,
                status_code=status_code,
                cloudflare_detected=cloudflare_detected,
                captcha_solved=captcha_solved,
                error="Cloudflare block persists" if still_cloudflare else None,
            )

        except Exception as e:
            logger.error(f"Fetch error: {e}")
            return FetchResult(
                success=False,
                html=None,
                url=url,
                status_code=None,
                cloudflare_detected=False,
                captcha_solved=False,
                error=str(e),
            )
        finally:
            if page:
                page.close()

    def get_stats(self) -> Dict[str, int]:
        """Get fetcher statistics."""
        return {
            "requests_made": self.requests_made,
            "cloudflare_bypassed": self.cloudflare_bypassed,
            "captchas_solved": self.captchas_solved,
        }

    def close(self):
        """Close browser and cleanup resources."""
        if self._context:
            self._context.close()
            self._context = None
        if self._browser:
            self._browser.close()
            self._browser = None
        if self._playwright:
            self._playwright.stop()
            self._playwright = None
        logger.info("Browser closed")

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()


# Convenience function for simple usage
def fetch_with_cloudflare(url: str, **kwargs) -> Optional[str]:
    """
    One-shot fetch that handles Cloudflare.

    Creates a browser, fetches the URL, closes browser.
    For multiple requests, use CloudflareFetcher class directly.

    Args:
        url: URL to fetch
        **kwargs: Passed to CloudflareFetcher

    Returns:
        HTML content or None

    Example:
        >>> html = fetch_with_cloudflare("https://www.yellowpages.com/...")
    """
    with CloudflareFetcher(**kwargs) as fetcher:
        return fetcher.fetch(url)


# Example usage and testing
if __name__ == "__main__":
    import sys

    # Default test URL
    test_url = sys.argv[1] if len(sys.argv) > 1 else "https://www.yellowpages.com/austin-tx/hvac"

    print(f"Testing CloudflareFetcher with: {test_url}")
    print("-" * 60)

    with CloudflareFetcher(headless=True) as fetcher:
        result = fetcher.fetch_detailed(test_url)

        print(f"Success: {result.success}")
        print(f"Final URL: {result.url}")
        print(f"Status Code: {result.status_code}")
        print(f"Cloudflare Detected: {result.cloudflare_detected}")
        print(f"CAPTCHA Solved: {result.captcha_solved}")
        print(f"Error: {result.error}")

        if result.html:
            print(f"Content Length: {len(result.html)} bytes")

            # Quick check for Yellow Pages specific content
            if "yellowpages" in test_url.lower():
                if ".result" in result.html or "business-name" in result.html:
                    print("Yellow Pages content detected!")
                else:
                    print("Warning: Expected Yellow Pages selectors not found")

        print("-" * 60)
        print(f"Stats: {fetcher.get_stats()}")
