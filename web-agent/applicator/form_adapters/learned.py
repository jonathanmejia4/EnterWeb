"""
LearnedFormAdapter — uses saved field maps from local cache or EnterLeads API.

Sits BETWEEN dedicated adapters (Greenhouse/Lever/Ashby) and the vision fallback
in the adapter cascade. When a domain has a saved map:

  1. Load map (local cache first, then API)
  2. Verify each selector still resolves on the page
  3. If some selectors are stale → fall through to vision for JUST those fields
  4. If >50% stale → map is dead → fall through entirely to full vision

Self-heals: when an ATS redesigns their form, stale selectors are detected,
vision patches just the changed fields, and the map updates.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .base import BaseFormAdapter

logger = logging.getLogger(__name__)

# Local cache directory — WRITABLE per-user (data_dir(): repo in dev, app-data when packaged). The
# bundle dir is read-only, so anchoring to Path(__file__) silently disabled the form-map cache on every
# install → every apply re-ran the expensive vision form-mapping. Repo fallback keeps dev identical.
def _form_maps_dir() -> Path:
    try:
        import sys as _s
        _m = str(Path(__file__).resolve().parent.parent.parent / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import data_dir
        return data_dir() / "form_maps"
    except Exception:
        return Path(__file__).parent.parent.parent / "form_maps"


FORM_MAPS_DIR = _form_maps_dir()


# Screenshots dir — WRITABLE per-user (screenshots_dir(): repo .session_cache in dev, app-data when
# packaged). The bundle dir is read-only, so anchoring to Path(__file__) + os.makedirs raised on every
# packaged install. Repo fallback keeps dev identical. Mirrors _form_maps_dir() above.
def _screenshots_dir() -> Path:
    try:
        import sys as _s
        _m = str(Path(__file__).resolve().parent.parent.parent / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import screenshots_dir
        return screenshots_dir()
    except Exception:
        d = Path(__file__).parent.parent.parent / "screenshots"
        d.mkdir(parents=True, exist_ok=True)
        return d

# Cache TTL: 7 days — after this, re-fetch from API (other users may have enriched it)
CACHE_TTL_SECONDS = 7 * 24 * 3600


class LearnedFormAdapter(BaseFormAdapter):
    """Uses saved field maps for fast form filling with self-healing."""

    platform = "learned"
    requires_login = False

    def __init__(self):
        self._mapped_fields: list = []
        self._loaded_map: Optional[dict] = None
        self._domain: Optional[str] = None
        # Set when full vision fallback is triggered (catastrophically stale map).
        # All fill/submit calls delegate to this instance directly.
        self._vision_delegate: Optional[object] = None

    async def detect_iframe_host(self, page) -> "str | None":
        """Generic iframe detection — delegates to VisionFormAdapter logic."""
        from .vision import VisionFormAdapter
        return await VisionFormAdapter().detect_iframe_host(page)

    @staticmethod
    def _extract_domain(url: str) -> str:
        """Extract the registrable domain from a URL.

        jobs.lever.co → jobs.lever.co
        boards.greenhouse.io → boards.greenhouse.io
        mycompany.bamboohr.com → bamboohr.com (keep parent domain for ATS platforms)
        """
        parsed = urlparse(url)
        host = parsed.hostname or ""
        # Keep full hostname for known multi-tenant ATS hosts
        return host.lower().strip()

    def detect(self, url: str) -> bool:
        """Return True if we have a saved map for this domain."""
        domain = self._extract_domain(url)
        if not domain:
            return False
        loaded = self._load_map(domain)
        if loaded and loaded.get("fields"):
            self._loaded_map = loaded
            self._domain = domain
            return True
        return False

    def _load_map(self, domain: str) -> Optional[dict]:
        """Load a field map — local cache first, then API.

        Local cache has a 7-day TTL. After that, re-fetch from the API
        (other users may have contributed new selectors or verified existing ones).
        """
        # 1. Try local cache
        local_path = FORM_MAPS_DIR / f"{domain}.json"
        if local_path.exists():
            try:
                data = json.loads(local_path.read_text(encoding="utf-8"))
                fetched_at = data.get("fetched_at", "")
                if fetched_at:
                    ts = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
                    # Defensive: if no tz info present, assume UTC to avoid
                    # crashing on naive-vs-aware datetime comparison.
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - ts).total_seconds()
                    if age < CACHE_TTL_SECONDS:
                        logger.debug("Learned: loaded local map for %s (%d fields, %.0fh old)",
                                     domain, len(data.get("fields", [])), age / 3600)
                        return data
                    else:
                        logger.debug("Learned: local map for %s expired (%.0f days old)",
                                     domain, age / 86400)
            except (json.JSONDecodeError, ValueError, KeyError):
                pass

        # 2. Try EnterLeads API
        api_data = self._fetch_from_api(domain)
        if api_data and api_data.get("fields"):
            # Save to local cache for next time
            self._save_local_cache(domain, api_data)
            return api_data

        # 3. Stale local cache is better than nothing (if API failed)
        if local_path.exists():
            try:
                data = json.loads(local_path.read_text(encoding="utf-8"))
                if data.get("fields"):
                    logger.debug("Learned: using stale local map for %s (API unavailable)", domain)
                    return data
            except (json.JSONDecodeError, ValueError):
                pass

        return None

    def _fetch_from_api(self, domain: str) -> Optional[dict]:
        """Fetch field map from EnterLeads shared database.

        TRUST POLICY: Only loads maps verified by 3+ independent users.
        Unverified maps (single contributor) are never served to clients —
        they could contain incorrect selectors from a bad actor or a one-off
        vision misidentification. Local maps (from your own vision runs)
        are always trusted because you created them.
        """
        try:
            from auth import get_api_key, get_api_url
            import requests
        except ImportError:
            return None

        api_key = get_api_key()
        if not api_key:
            return None

        try:
            resp = requests.get(
                f"{get_api_url()}/form-maps",
                params={"domain": domain, "verified_only": "true"},
                headers={"X-API-Key": api_key},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("fields"):
                    logger.info("Learned: fetched %d verified fields for %s from API",
                                data["field_count"], domain)
                    return {
                        "domain": domain,
                        "platform_name": data["fields"][0].get("platform_name") if data["fields"] else None,
                        "fetched_at": datetime.now(timezone.utc).isoformat(),
                        "source": "api_verified",
                        "fields": data["fields"],
                    }
        except Exception as e:
            logger.debug("Learned: API fetch failed for %s: %s", domain, e)

        return None

    def _save_local_cache(self, domain: str, data: dict) -> None:
        """Save map data to local cache directory."""
        try:
            FORM_MAPS_DIR.mkdir(parents=True, exist_ok=True)
            local_path = FORM_MAPS_DIR / f"{domain}.json"
            data["fetched_at"] = datetime.now(timezone.utc).isoformat()
            local_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as e:
            logger.debug("Learned: failed to write local cache for %s: %s", domain, e)

    async def map_fields(self, page) -> dict:
        """Load saved map, verify each selector still works on the live page.

        When selectors are stale, delegates to VisionFormAdapter:
          - >50% stale: full delegation (map is dead, vision re-maps everything)
          - Any stale: vision patches the missing fields, results merged

        This ensures no fields or custom questions are silently skipped.
        """
        self._enforce_https(page)

        saved_map = self._loaded_map
        if not saved_map or not saved_map.get("fields"):
            return await self._full_vision_fallback(page)

        fields = {}
        self._mapped_fields = []
        verified_count = 0
        stale_count = 0
        verified_labels = set()

        for field in saved_map["fields"]:
            selectors = field.get("selectors", [])
            if not selectors:
                stale_count += 1
                continue

            # Try each selector in order
            found = False
            for selector in selectors:
                try:
                    element = await page.query_selector(selector)
                    if element and await element.is_visible():
                        field_info = {
                            "label": field.get("field_name", ""),
                            "type": field.get("field_type", "text"),
                            "tag": await element.evaluate("el => el.tagName.toLowerCase()"),
                            "selector": selector,
                            "id": await element.get_attribute("id") or "",
                            "name": await element.get_attribute("name") or "",
                            "placeholder": await element.get_attribute("placeholder") or "",
                            "aria_label": await element.get_attribute("aria-label") or "",
                        }
                        self._mapped_fields.append(field_info)
                        fields[field_info["label"]] = selector
                        verified_labels.add(field_info["label"])
                        verified_count += 1
                        found = True
                        break
                except Exception:
                    continue

            if not found:
                stale_count += 1
                self._report_failure(saved_map.get("domain", ""), field.get("field_name", ""))

        total = verified_count + stale_count

        # Catastrophically stale (>50%): map is dead — full vision takeover
        if total > 0 and stale_count > total * 0.5:
            logger.warning("Learned: %d/%d fields stale for %s — delegating entirely to vision",
                           stale_count, total, self._domain)
            return await self._full_vision_fallback(page)

        # Partially stale: run vision to discover fields we missed
        if stale_count > 0:
            logger.info("Learned: %d/%d fields stale for %s — running vision to patch gaps",
                        stale_count, total, self._domain)
            await self._vision_patch(page, fields, verified_labels)

        # Find submit button
        submit = await page.query_selector(
            "button[type='submit'], input[type='submit'], "
            "button:has-text('Submit'), button:has-text('Apply'), "
            "button:has-text('Send')"
        )
        if submit:
            fields["_submit"] = True

        logger.info("Learned: mapped %d fields total (stale patched: %d, submit=%s) for %s",
                     len(self._mapped_fields), stale_count, "_submit" in fields, self._domain)
        fields["custom_questions"] = []
        return fields

    async def _full_vision_fallback(self, page) -> dict:
        """Delegate entirely to a fresh VisionFormAdapter.

        Used when the saved map is empty or catastrophically stale.
        The vision adapter will save a new map after successful fill.
        """
        from .vision import VisionFormAdapter
        vision = VisionFormAdapter()
        fields = await vision.map_fields(page)
        # Adopt vision's mapped fields so fill methods work
        self._mapped_fields = vision._mapped_fields
        self._vision_delegate = vision
        logger.info("Learned: full vision fallback — %d fields detected", len(self._mapped_fields))
        return fields

    async def _vision_patch(self, page, fields: dict, verified_labels: set) -> None:
        """Run vision to find fields that the saved map missed.

        Vision scans the entire DOM. We only add fields whose labels
        are NOT already in our verified set (avoids duplicates).
        """
        from .vision import VisionFormAdapter
        vision = VisionFormAdapter()
        await vision.map_fields(page)

        patched = 0
        for vf in vision._mapped_fields:
            if vf["label"] not in verified_labels:
                self._mapped_fields.append(vf)
                fields[vf["label"]] = vf["selector"]
                verified_labels.add(vf["label"])
                patched += 1

        if patched > 0:
            logger.info("Learned: vision patched %d missing fields", patched)

    def _report_failure(self, domain: str, field_name: str) -> None:
        """Report a stale selector to the API (fire-and-forget)."""
        try:
            from auth import get_api_key, get_api_url
            import requests

            api_key = get_api_key()
            if not api_key or not domain or not field_name:
                return

            requests.post(
                f"{get_api_url()}/form-maps/report-failure",
                headers={"X-API-Key": api_key},
                json={"domain": domain, "field_name": field_name},
                timeout=5,
            )
        except Exception:
            pass  # Best-effort — don't let API failures block form filling

    def _get_vision_helper(self):
        """Return the vision delegate (full fallback) or a fresh helper with our mapped fields."""
        if self._vision_delegate:
            return self._vision_delegate
        from .vision import VisionFormAdapter
        v = VisionFormAdapter()
        v._mapped_fields = self._mapped_fields
        return v

    async def fill_standard(self, page, profile: dict) -> None:
        """Fill standard fields — delegates to vision helper with our merged field list."""
        self._enforce_https(page)
        self._enforce_not_auth_page(page)
        v = self._get_vision_helper()
        await v.fill_standard(page, profile)

    async def fill_quick_answers(self, page, quick_answers: dict) -> None:
        """Fill factual fields — delegates to vision helper."""
        self._enforce_https(page)
        v = self._get_vision_helper()
        await v.fill_quick_answers(page, quick_answers)

    async def upload_resume(self, page, pdf_path: str) -> None:
        """Upload resume — delegates to vision helper."""
        self._enforce_https(page)
        v = self._get_vision_helper()
        await v.upload_resume(page, pdf_path)

    async def upload_cover_letter(self, page, pdf_path: str) -> None:
        """Upload cover letter — delegates to vision helper."""
        self._enforce_https(page)
        v = self._get_vision_helper()
        await v.upload_cover_letter(page, pdf_path)

    async def get_custom_questions(self, page) -> list:
        """Return unmapped fields as custom questions — delegates to vision helper."""
        self._enforce_https(page)
        v = self._get_vision_helper()
        return await v.get_custom_questions(page)

    async def fill_custom_answers(self, page, answers: dict) -> None:
        """Fill custom question answers — delegates to vision helper."""
        self._enforce_https(page)
        v = self._get_vision_helper()
        await v.fill_custom_answers(page, answers)

    async def screenshot(self, page) -> str:
        """Screenshot the form."""
        path = os.path.join(
            str(_screenshots_dir()),
            f"learned_prefill_{int(time.time())}.png",
        )
        await page.screenshot(path=path, full_page=True)
        return path

    async def submit(self, page) -> None:
        """Click the submit button — delegates to vision helper."""
        self._enforce_https(page)
        v = self._get_vision_helper()
        await v.submit(page)
