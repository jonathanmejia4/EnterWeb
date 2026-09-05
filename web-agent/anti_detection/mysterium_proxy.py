"""
MysteriumProxyManager — Manages residential proxy connections via Mysterium Network.

Controls the Mysterium consumer daemon via its TequilAPI REST interface.
Selects exit nodes by city/country for geo-targeted scraping.
Auto-reconnects on node drops. Exposes proxy URL for httpx/Playwright.

TequilAPI endpoints used:
  GET  /healthcheck           — daemon alive?
  GET  /identities            — list identities
  GET  /proposals?...         — list available exit nodes
  PUT  /connection            — connect to an exit node
  DELETE /connection          — disconnect
  GET  /connection            — current connection status + proxy port
"""

import asyncio
import logging
import os
import random
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

# TequilAPI base URL — Mysterium daemon on Railway internal network
TEQUILAPI_BASE = os.getenv(
    "MYSTERIUM_TEQUILAPI_URL",
    "http://myst.railway.internal:4050",
)

# Port 4050 = TequilAPI management REST API (healthcheck, connect, proposals)
# Port 8080 = HTTP proxy (requested via connect_options.proxy_port in PUT /connection)
# These are DIFFERENT ports — never send browser CONNECT requests to TequilAPI.
TEQUILAPI_PORT = 4050
DEFAULT_PROXY_PORT = 8080


class MysteriumProxyManager:
    """Manages Mysterium Network proxy connections for residential IP access."""

    def __init__(self, db=None):
        self.db = db
        self._connected = False
        self._current_city = None
        self._current_country = None
        self._current_exit_ip = None
        self._proxy_port = DEFAULT_PROXY_PORT
        self._identity = None
        self._health_task = None

    async def start(self):
        """Initialize: check daemon health, get identity."""
        try:
            health = await self.health_check()
            if not health.get("alive"):
                logger.warning("Mysterium daemon not reachable at %s", TEQUILAPI_BASE)
                return False

            # Get or create identity
            self._identity = await self._get_identity()
            if self._identity:
                logger.info("Mysterium proxy manager started, identity: %s", self._identity[:16])
                return True
            else:
                logger.warning("Mysterium: could not get identity")
                return False
        except Exception as e:
            logger.warning("Mysterium proxy manager start failed: %s", e)
            return False

    async def stop(self):
        """Disconnect and cleanup."""
        if self._health_task:
            self._health_task.cancel()
        await self.disconnect()

    async def health_check(self) -> Dict:
        """Check if Mysterium daemon is alive."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{TEQUILAPI_BASE}/healthcheck")
                if resp.status_code == 200:
                    return {"alive": True, **resp.json()}
                return {"alive": False, "status_code": resp.status_code}
        except Exception as e:
            return {"alive": False, "error": str(e)}

    async def deep_health_check(self) -> Dict:
        """
        Full proxy health verification:
        1. Daemon alive (TequilAPI responds)
        2. WireGuard connection active
        3. HTTP proxy port listening (dynamic, requested as DEFAULT_PROXY_PORT)
        4. Traffic routes through residential IP (not datacenter)

        Returns dict with all check results + overall healthy bool.
        Auto-reconnects if proxy is down but daemon is alive.
        """
        import socket

        result = {
            "healthy": False,
            "daemon_alive": False,
            "connection_active": False,
            "proxy_listening": False,
            "ip_residential": False,
            "exit_ip": None,
            "reconnect_attempted": False,
        }

        # Check 1: Daemon alive
        health = await self.health_check()
        result["daemon_alive"] = health.get("alive", False)
        if not result["daemon_alive"]:
            logger.error("PROXY HEALTH: Mysterium daemon is DOWN at %s", TEQUILAPI_BASE)
            return result

        await asyncio.sleep(random.uniform(0.5, 1.0))

        # Check 2: WireGuard connection active
        conn = await self._get_connection_status()
        result["connection_active"] = conn.get("status") == "Connected"
        if not result["connection_active"]:
            logger.error("PROXY HEALTH: WireGuard connection is NOT active — attempting reconnect")
            result["reconnect_attempted"] = True
            success = await self.connect(country="US")
            result["reconnect_success"] = success
            if not success:
                return result
            result["connection_active"] = True

        await asyncio.sleep(random.uniform(0.5, 1.0))

        # Check 3: Proxy port listening
        proxy_host = TEQUILAPI_BASE.split("://")[1].split(":")[0]
        try:
            s = socket.create_connection((proxy_host, self._proxy_port), timeout=3)
            s.close()
            result["proxy_listening"] = True
        except Exception:
            logger.error(
                "PROXY HEALTH: Port %d NOT listening — reconnecting with proxy_port=%d",
                self._proxy_port, DEFAULT_PROXY_PORT,
            )
            result["reconnect_attempted"] = True
            await self.disconnect()
            success = await self.connect(country="US")
            result["reconnect_success"] = success
            if success:
                # Re-check port after reconnect
                try:
                    s = socket.create_connection((proxy_host, self._proxy_port), timeout=3)
                    s.close()
                    result["proxy_listening"] = True
                except Exception:
                    logger.error("PROXY HEALTH: Port STILL not listening after reconnect")
                    return result
            else:
                return result

        await asyncio.sleep(random.uniform(0.5, 1.0))

        # Check 4: Traffic routes through residential IP
        try:
            async with httpx.AsyncClient(
                proxy=f"http://{proxy_host}:{self._proxy_port}",
                timeout=10.0,
            ) as client:
                resp = await client.get("https://api.ipify.org?format=json")
                if resp.status_code == 200:
                    exit_ip = resp.json().get("ip", "")
                    result["exit_ip"] = exit_ip
                    self._current_exit_ip = exit_ip

                    # Check if IP is residential (not a known datacenter range)
                    await asyncio.sleep(random.uniform(0.5, 1.0))
                    loc_resp = await client.get(f"https://ipinfo.io/{exit_ip}/json")
                    if loc_resp.status_code == 200:
                        ip_info = loc_resp.json()
                        org = ip_info.get("org", "").lower()
                        # Datacenter indicators
                        datacenter_keywords = ["amazon", "google", "microsoft", "azure",
                                               "digitalocean", "linode", "vultr", "hetzner",
                                               "ovh", "railway", "render", "fly.io"]
                        is_datacenter = any(kw in org for kw in datacenter_keywords)
                        result["ip_residential"] = not is_datacenter
                        result["ip_org"] = ip_info.get("org", "")
                        result["ip_city"] = ip_info.get("city", "")
                        if is_datacenter:
                            logger.error(
                                "PROXY HEALTH: Traffic routing through DATACENTER IP %s (%s) — proxy not tunneling!",
                                exit_ip, org,
                            )
                        else:
                            logger.info(
                                "PROXY HEALTH: Residential IP verified — %s (%s, %s)",
                                exit_ip, ip_info.get("city", "?"), ip_info.get("org", "?"),
                            )
                    else:
                        # Can't verify — assume OK if proxy works at all
                        result["ip_residential"] = True
        except Exception as e:
            logger.error("PROXY HEALTH: IP verification failed — %s", e)
            # Proxy works for HTTP but IP check failed — still partially healthy
            result["ip_residential"] = None

        result["healthy"] = (
            result["daemon_alive"]
            and result["connection_active"]
            and result["proxy_listening"]
            and result["ip_residential"] is not False  # True or None (unknown) = OK
        )

        if result["healthy"]:
            logger.info("PROXY HEALTH: All checks passed — residential proxy operational")
        else:
            logger.error("PROXY HEALTH: UNHEALTHY — %s", {k: v for k, v in result.items() if not v})

        return result

    async def connect(self, city: str = None, state: str = None, country: str = "US") -> bool:
        """
        Connect to a Mysterium exit node, optionally targeting a specific city.

        Args:
            city: Target city (e.g., "Denver")
            state: Target state (e.g., "CO")
            country: Target country code (default "US")

        Returns True if connection established.
        """
        if not self._identity:
            logger.warning("Mysterium: no identity, call start() first")
            return False

        # Find proposals (available exit nodes)
        proposals = await self._get_proposals(city=city, country=country)
        if not proposals:
            # Fallback: try without city filter
            if city:
                logger.info("Mysterium: no nodes in %s, trying any US node", city)
                proposals = await self._get_proposals(country=country)
            if not proposals:
                logger.warning("Mysterium: no proposals available for %s", country)
                return False

        # Sort by quality (bandwidth desc) and pick best
        proposals.sort(key=lambda p: p.get("quality", {}).get("bandwidth", 0), reverse=True)
        best = proposals[0]
        provider_id = best.get("provider_id", "")

        # Connect
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.put(
                    f"{TEQUILAPI_BASE}/connection",
                    json={
                        "consumer_id": self._identity,
                        "provider_id": provider_id,
                        "service_type": "wireguard",
                        "connect_options": {
                            "proxy_port": DEFAULT_PROXY_PORT,
                        },
                    },
                )
                if resp.status_code in (200, 201):
                    self._connected = True
                    self._current_city = city
                    self._current_country = country

                    # Get connection details (proxy port, exit IP)
                    await self._update_connection_info()

                    # Propagate dynamic proxy URL to env vars so all consumers
                    # (browser_pool, research_engine, scrapers) pick it up
                    proxy_url = self.get_proxy_url()
                    if proxy_url:
                        os.environ["SCRAPING_PROXY_URL"] = proxy_url
                        os.environ["PROXY_URL"] = proxy_url

                    logger.info(
                        "Mysterium: connected to %s (%s, %s) via %s — proxy port %d, url %s",
                        provider_id[:16], city or "any", country,
                        self._current_exit_ip or "unknown", self._proxy_port,
                        proxy_url or "N/A",
                    )
                    return True
                elif resp.status_code == 422 and "already_exists" in resp.text:
                    # Connection already active (daemon auto-connected or previous session)
                    # Adopt the existing connection
                    self._connected = True
                    await self._update_connection_info()
                    proxy_url = self.get_proxy_url()
                    if proxy_url:
                        os.environ["SCRAPING_PROXY_URL"] = proxy_url
                        os.environ["PROXY_URL"] = proxy_url
                    logger.info(
                        "Mysterium: adopted existing connection — proxy port %d, url %s",
                        self._proxy_port, proxy_url or "N/A",
                    )
                    return True
                else:
                    logger.warning("Mysterium connect failed: %d %s", resp.status_code, resp.text[:200])
                    return False
        except Exception as e:
            logger.warning("Mysterium connect error: %s", e)
            return False

    async def disconnect(self):
        """Disconnect from current exit node."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.delete(f"{TEQUILAPI_BASE}/connection")
            self._connected = False
            self._current_city = None
            self._current_exit_ip = None
            logger.info("Mysterium: disconnected")
        except Exception as e:
            logger.debug("Mysterium disconnect error: %s", e)

    async def ensure_connected(self, city: str = None, state: str = None, country: str = "US") -> bool:
        """
        Ensure we're connected to the right city. Reconnect if needed.

        Use this before each scraping batch — it's idempotent.
        """
        if self._connected:
            # Check if still alive
            conn = await self._get_connection_status()
            if conn.get("status") == "Connected":
                # Already connected — is it the right city?
                if city and self._current_city and self._current_city.lower() != city.lower():
                    logger.info("Mysterium: switching from %s to %s", self._current_city, city)
                    await self.disconnect()
                else:
                    return True  # Already connected to right city

        return await self.connect(city=city, state=state, country=country)

    def get_proxy_url(self) -> Optional[str]:
        """Get the proxy URL for httpx/Playwright. Returns None if not connected."""
        if not self._connected:
            return None
        # Use Railway internal hostname
        host = TEQUILAPI_BASE.replace("/healthcheck", "").split("://")[1].split(":")[0]
        return f"http://{host}:{self._proxy_port}"

    async def get_connection_info(self) -> Dict:
        """Get current connection details."""
        return {
            "connected": self._connected,
            "city": self._current_city,
            "country": self._current_country,
            "exit_ip": self._current_exit_ip,
            "proxy_url": self.get_proxy_url(),
            "proxy_port": self._proxy_port,
            "identity": self._identity[:16] if self._identity else None,
        }

    # ── Internal methods ──────────────────────────────────────────

    async def _get_identity(self) -> Optional[str]:
        """Get existing identity or None."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"{TEQUILAPI_BASE}/identities")
                if resp.status_code == 200:
                    identities = resp.json().get("identities", [])
                    if identities:
                        return identities[0].get("id")
        except Exception as e:
            logger.debug("Mysterium identity fetch error: %s", e)
        return None

    async def _get_proposals(
        self, city: str = None, country: str = "US"
    ) -> List[Dict]:
        """Query available exit node proposals."""
        try:
            params = {
                "service_type": "wireguard",
                "location_country": country,
            }
            if city:
                params["location_city"] = city

            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"{TEQUILAPI_BASE}/proposals", params=params)
                if resp.status_code == 200:
                    return resp.json().get("proposals", [])
        except Exception as e:
            logger.debug("Mysterium proposals fetch error: %s", e)
        return []

    async def _get_connection_status(self) -> Dict:
        """Get current connection status from TequilAPI."""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{TEQUILAPI_BASE}/connection")
                if resp.status_code == 200:
                    return resp.json()
        except Exception:
            pass
        return {"status": "NotConnected"}

    async def _update_connection_info(self):
        """Update proxy port and exit IP from connection status."""
        conn = await self._get_connection_status()
        if conn.get("status") == "Connected":
            self._proxy_port = conn.get("proxy_port", DEFAULT_PROXY_PORT)
            # Get exit IP
            session = conn.get("session", {})
            self._current_exit_ip = session.get("consumer_ip")


# Module-level singleton
_manager: Optional[MysteriumProxyManager] = None


def get_mysterium_manager() -> Optional[MysteriumProxyManager]:
    """Get the global Mysterium proxy manager instance."""
    return _manager


async def init_mysterium_manager(db=None) -> Optional[MysteriumProxyManager]:
    """Initialize and start the global Mysterium proxy manager."""
    global _manager
    _manager = MysteriumProxyManager(db)
    success = await _manager.start()
    if not success:
        logger.warning("Mysterium proxy manager initialization failed — proxy unavailable")
        _manager = None
    return _manager


def get_dynamic_proxy_url() -> Optional[str]:
    """Get current proxy URL from Mysterium manager, falling back to env var.

    Use this instead of reading SCRAPING_PROXY_URL/PROXY_URL directly.
    The Mysterium proxy port is dynamic (changes per connection), so the
    env var may be stale after a reconnect. This function checks the
    live manager first.
    """
    mgr = get_mysterium_manager()
    if mgr and mgr._connected:
        return mgr.get_proxy_url()
    return os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
