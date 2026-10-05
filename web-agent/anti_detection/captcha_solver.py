"""
CaptchaSolver — solves hCaptcha and Turnstile CAPTCHAs via Capsolver API.

Usage:
    solver = CaptchaSolver()
    solved = await solver.solve_on_page(page)  # True if solved

Mirrors the pattern from cloudflare_fetcher.py _solve_turnstile() but:
  - Async (rest of codebase is async)
  - Supports hCaptcha (HCaptchaTaskProxyLess) in addition to Turnstile
  - Standalone module, not buried inside CloudflareFetcher
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_JOB_SEARCH_DIR = Path(__file__).parent.parent


def _config_path() -> Path:
    """config.yml under profile_dir() (repo in dev, app-data when packaged), repo fallback.
    config.yml is per-user state written by setup-profile; repo-relative would miss the user's
    CAPSOLVER key on a packaged install."""
    try:
        import sys as _s
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import profile_path
        return profile_path("config.yml")
    except Exception:
        return _JOB_SEARCH_DIR / "config.yml"


CAPSOLVER_API_URL = "https://api.capsolver.com"
POLL_INTERVAL = 2  # seconds between result polls
MAX_POLLS = 60  # 2 minutes max wait


class CaptchaSolver:
    """Detects and solves hCaptcha / Turnstile CAPTCHAs on a Playwright page."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("CAPSOLVER_API_KEY")
        if not self.api_key:
            # Fallback: read from the per-user config.yml (profile_dir() — repo in dev,
            # app-data when packaged; repo-relative misses the user's key on installs).
            try:
                import yaml
                config_path = _config_path()
                if config_path.exists():
                    with open(config_path, encoding="utf-8") as f:
                        config = yaml.safe_load(f) or {}
                    self.api_key = config.get("capsolver_api_key", "") or ""
            except Exception:
                pass

    async def solve_on_page(self, page) -> bool:
        """Detect and solve any CAPTCHA on the current page. Returns True if solved."""
        if not self.api_key:
            logger.warning("No CAPSOLVER_API_KEY set — cannot solve CAPTCHAs")
            return False

        captcha = await self._detect_captcha(page)
        if not captcha:
            logger.debug("No CAPTCHA detected on page")
            return False

        captcha_type = captcha["type"]
        sitekey = captcha["sitekey"]
        page_url = page.url

        logger.info("Detected %s CAPTCHA (sitekey=%s…)", captcha_type, sitekey[:12])

        # Click the hCaptcha checkbox to trigger the challenge before solving
        if captcha_type == "hcaptcha":
            try:
                checkbox = await page.query_selector(
                    'iframe[src*="hcaptcha"] ~ div, .h-captcha iframe'
                )
                if checkbox:
                    await checkbox.click()
                    await asyncio.sleep(2)
            except Exception:
                pass

        if captcha_type == "hcaptcha":
            token = await self._solve_hcaptcha(sitekey, page_url)
        elif captcha_type == "turnstile":
            token = await self._solve_turnstile(sitekey, page_url)
        else:
            logger.warning("Unknown CAPTCHA type: %s", captcha_type)
            return False

        if not token:
            logger.error("CAPTCHA solving failed for %s", captcha_type)
            return False

        injected = await self._inject_token(page, token, captcha_type)
        if injected:
            logger.info("CAPTCHA token injected successfully")
        return injected

    async def _detect_captcha(self, page) -> Optional[dict]:
        """Detect hCaptcha or Turnstile on the page.

        Returns {"type": "hcaptcha"|"turnstile", "sitekey": "..."} or None.
        """
        result = await page.evaluate("""() => {
            // hCaptcha: div with data-sitekey (with or without .h-captcha class)
            const hcaptcha = document.querySelector(
                '.h-captcha[data-sitekey], [data-sitekey][data-hcaptcha-widget-id], div[data-sitekey]'
            );
            if (hcaptcha) {
                const key = hcaptcha.getAttribute('data-sitekey');
                if (key) return {type: 'hcaptcha', sitekey: key};
            }

            // hCaptcha via iframe — extract sitekey from iframe src URL params
            const hframe = document.querySelector('iframe[src*="hcaptcha.com"]');
            if (hframe) {
                const src = hframe.src || '';
                const match = src.match(/sitekey=([a-f0-9-]+)/i);
                if (match) return {type: 'hcaptcha', sitekey: match[1]};
                // Fallback: check parent for data-sitekey
                const parent = hframe.closest('[data-sitekey]');
                if (parent) return {type: 'hcaptcha', sitekey: parent.getAttribute('data-sitekey')};
            }

            // Turnstile
            const turnstile = document.querySelector('.cf-turnstile[data-sitekey]');
            if (turnstile) return {type: 'turnstile', sitekey: turnstile.getAttribute('data-sitekey')};

            return null;
        }""")
        return result

    async def _solve_hcaptcha(self, sitekey: str, page_url: str) -> Optional[str]:
        """Solve hCaptcha via Capsolver. Tries proxy mode first, then proxyless."""
        proxy_url = os.environ.get("SCRAPING_PROXY_URL", "")
        if proxy_url:
            token = await self._create_and_poll_task({
                "type": "HCaptchaTask",
                "websiteURL": page_url,
                "websiteKey": sitekey,
                "proxy": proxy_url,
            })
            if token:
                return token
            logger.info("HCaptchaTask with proxy failed, falling back to proxyless")
        return await self._create_and_poll_task({
            "type": "HCaptchaTaskProxyLess",
            "websiteURL": page_url,
            "websiteKey": sitekey,
        })

    async def _solve_turnstile(self, sitekey: str, page_url: str) -> Optional[str]:
        """Solve Turnstile via Capsolver. Tries proxy mode first, then proxyless."""
        proxy_url = os.environ.get("SCRAPING_PROXY_URL", "")
        if proxy_url:
            token = await self._create_and_poll_task({
                "type": "AntiTurnstileTask",
                "websiteURL": page_url,
                "websiteKey": sitekey,
                "proxy": proxy_url,
            })
            if token:
                return token
            logger.info("AntiTurnstileTask with proxy failed, falling back to proxyless")
        return await self._create_and_poll_task({
            "type": "AntiTurnstileTaskProxyLess",
            "websiteURL": page_url,
            "websiteKey": sitekey,
        })

    async def _create_and_poll_task(self, task: dict) -> Optional[str]:
        """Create a Capsolver task and poll for the result."""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=30) as client:
                # Create task
                resp = await client.post(
                    f"{CAPSOLVER_API_URL}/createTask",
                    json={"clientKey": self.api_key, "task": task},
                )
                if resp.status_code not in (200, 201, 202):
                    logger.warning("Capsolver createTask returned %d: %s", resp.status_code, resp.text[:200])
                    return None
                data = resp.json()

                if data.get("errorId", 0) != 0:
                    logger.error("Capsolver createTask error: %s", data)
                    return None

                task_id = data.get("taskId")
                if not task_id:
                    logger.error("No taskId returned from Capsolver")
                    return None

                # Poll for result
                for _ in range(MAX_POLLS):
                    await asyncio.sleep(POLL_INTERVAL)

                    resp = await client.post(
                        f"{CAPSOLVER_API_URL}/getTaskResult",
                        json={"clientKey": self.api_key, "taskId": task_id},
                    )
                    if resp.status_code not in (200, 201, 202):
                        logger.warning("Capsolver getTaskResult returned %d: %s", resp.status_code, resp.text[:200])
                        continue
                    result = resp.json()

                    status = result.get("status")
                    if status == "ready":
                        solution = result.get("solution", {})
                        # hCaptcha returns gRecaptchaResponse, Turnstile returns token
                        token = solution.get("gRecaptchaResponse") or solution.get("token")
                        if token:
                            logger.info("Capsolver task %s solved", task_id)
                            return token
                        logger.error("Capsolver returned ready but no token: %s", solution)
                        return None
                    elif status == "failed":
                        logger.error("Capsolver task failed: %s", result)
                        return None
                    # else: still processing

                logger.error("Capsolver timeout after %d polls", MAX_POLLS)
                return None

        except Exception as e:
            logger.error("Capsolver API error: %s", e)
            return None

    async def _inject_token(self, page, token: str, captcha_type: str) -> bool:
        """Inject solved token into the page and trigger verification."""
        try:
            if captcha_type == "hcaptcha":
                await page.evaluate("""(token) => {
                    // hCaptcha uses two hidden textareas
                    const hResp = document.querySelector('textarea[name="h-captcha-response"]');
                    if (hResp) hResp.value = token;
                    const gResp = document.querySelector('textarea[name="g-recaptcha-response"]');
                    if (gResp) gResp.value = token;

                    // Trigger hcaptcha callback if available
                    if (window.hcaptcha) {
                        try {
                            const widgets = document.querySelectorAll('[data-hcaptcha-widget-id]');
                            widgets.forEach(w => {
                                const id = w.getAttribute('data-hcaptcha-widget-id');
                                if (id) window.hcaptcha.execute(id);
                            });
                        } catch(e) {}
                    }

                    // Also try data-callback on the captcha div
                    const cbEl = document.querySelector('.h-captcha[data-callback]');
                    if (cbEl) {
                        const cbName = cbEl.getAttribute('data-callback');
                        if (window[cbName]) window[cbName](token);
                    }
                }""", token)

            elif captcha_type == "turnstile":
                await page.evaluate("""(token) => {
                    const inputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
                    inputs.forEach(input => { input.value = token; });

                    // Try callback approach
                    const callbacks = document.querySelectorAll('[data-callback]');
                    callbacks.forEach(el => {
                        const callbackName = el.getAttribute('data-callback');
                        if (window[callbackName]) window[callbackName](token);
                    });
                }""", token)

            return True

        except Exception as e:
            logger.error("Token injection failed: %s", e)
            return False
