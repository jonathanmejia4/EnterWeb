"""
Centralized proxy client for the Job Search Toolkit.

All scrapers import proxy_fetch() from here instead of making raw requests.
Routes through EnterLeads residential proxy when an API key is configured,
falls back to direct requests otherwise.

Two distinct modes:
  - No API key: always goes direct (intentional degraded mode, no warning)
  - API key present: routes through proxy. On proxy failure, falls back to
    direct BUT warns the caller via proxied=False so they can decide.

Usage:
    from anti_detection.proxy_client import proxy_fetch

    result = proxy_fetch("https://linkedin.com/jobs/view/12345")
    if result["ok"]:
        html = result["body"]
    else:
        print(f"Failed: {result['status_code']}")
"""

import logging
import random
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

# Add job-search/ to path so we can import auth
_JOB_SEARCH_DIR = Path(__file__).parent.parent
if str(_JOB_SEARCH_DIR) not in sys.path:
    sys.path.insert(0, str(_JOB_SEARCH_DIR))


def _direct_fetch(
    url: str,
    headers: dict,
    method: str = "GET",
    body: Optional[str] = None,
) -> dict:
    """Make a direct HTTP request (no proxy)."""
    import requests

    start = time.monotonic()
    try:
        if method.upper() == "POST":
            resp = requests.post(url, headers=headers, data=body, timeout=30)
        else:
            resp = requests.get(url, headers=headers, timeout=30)

        latency = int((time.monotonic() - start) * 1000)
        return {
            "ok": 200 <= resp.status_code < 400,
            "status_code": resp.status_code,
            "body": resp.text,
            "headers": dict(resp.headers),
            "proxied": False,
            "latency_ms": latency,
        }
    except requests.RequestException as e:
        return {
            "ok": False,
            "status_code": 0,
            "body": str(e),
            "headers": {},
            "proxied": False,
            "latency_ms": int((time.monotonic() - start) * 1000),
        }


def proxy_fetch(
    url: str,
    headers: Optional[dict] = None,
    method: str = "GET",
    body: Optional[str] = None,
    pre_delay: Tuple[float, float] = (0, 0),
    require_proxy: bool = False,
    _retry_depth: int = 0,
) -> dict:
    """Fetch a URL, routing through EnterLeads proxy if available.

    Args:
        pre_delay: (min_seconds, max_seconds) — random delay before request.
            Default (0,0) = no delay. Callers opt in: pre_delay=(1, 3).
        require_proxy: When True (for LinkedIn/Indeed), raise RuntimeError on
            proxy failure instead of falling back to direct — prevents exposing
            the user's real IP to sites that fingerprint it.
        _retry_depth: Internal recursion guard for 429 retries. Callers should
            never set this.

    Returns:
        {
            "ok": bool,
            "status_code": int,
            "body": str,
            "headers": dict,
            "proxied": bool,    # True only if request went through residential proxy
            "latency_ms": int,
        }
    """
    import requests
    from auth import get_api_key, get_api_url

    # Optional pre-request delay for pacing (callers control this)
    if pre_delay[1] > 0:
        time.sleep(random.uniform(*pre_delay))

    api_key = get_api_key()
    headers = headers or {}

    # ── No API key → intentional degraded mode (direct, no warning) ──
    if not api_key:
        if require_proxy:
            raise RuntimeError(
                "Proxy required but no API key configured. "
                f"Cannot access {url} without residential proxy — your IP would be exposed."
            )
        return _direct_fetch(url, headers, method, body)

    # ── API key present → attempt proxy ──
    api_url = get_api_url()
    fail_reason = None
    try:
        resp = requests.post(
            f"{api_url}/proxy/session",
            headers={"X-API-Key": api_key, "Content-Type": "application/json"},
            json={
                "target_url": url,
                "headers": headers,
                "method": method,
                "body": body,
            },
            timeout=45,
        )

        if resp.status_code in (200, 201, 202, 204):
            data = resp.json().get("data", {})
            return {
                "ok": 200 <= data.get("status_code", 0) < 400,
                "status_code": data.get("status_code", 0),
                "body": data.get("body", ""),
                "headers": data.get("headers", {}),
                "proxied": data.get("proxied", False),
                "latency_ms": data.get("latency_ms", 0),
            }

        # ── 429 rate limit — special handling ──
        if resp.status_code == 429:
            if require_proxy:
                raise RuntimeError(
                    "Proxy rate limited (429). Cannot proceed — respect the rate limit."
                )
            if _retry_depth < 1:
                delay = random.uniform(30, 60)
                logger.warning("Proxy rate limited (429). Retrying in %.0fs...", delay)
                time.sleep(delay)
                return proxy_fetch(
                    url, headers, method, body, pre_delay,
                    require_proxy=require_proxy, _retry_depth=_retry_depth + 1,
                )
            logger.warning("Proxy still rate limited after retry. Falling back to direct.")
            fail_reason = "429 rate limit (after retry)"
        elif resp.status_code == 401:
            fail_reason = "auth failed (invalid API key)"
            logger.warning("Proxy auth failed (invalid API key). Falling back to direct.")
        elif resp.status_code == 403:
            fail_reason = "access denied (tier/scope)"
            logger.warning("Proxy access denied (tier/scope). Falling back to direct.")
        elif resp.status_code == 503:
            fail_reason = "temporarily unavailable"
            logger.warning("Proxy temporarily unavailable. Falling back to direct.")
        else:
            fail_reason = f"HTTP {resp.status_code}"
            logger.warning("Proxy returned %d. Falling back to direct.", resp.status_code)

    except requests.RequestException as e:
        fail_reason = str(e)
        logger.warning("Proxy request failed (%s). Falling back to direct.", e)

    # ── require_proxy: raise instead of silent fallback ──
    if require_proxy:
        raise RuntimeError(
            f"Proxy required but unavailable ({fail_reason}). "
            f"Cannot access {url} without residential proxy — your IP would be exposed."
        )

    # Explicit fallback — caller sees proxied=False
    return _direct_fetch(url, headers, method, body)


def has_proxy() -> bool:
    """Check if proxy is available (API key configured)."""
    from auth import has_api_key
    return has_api_key()
