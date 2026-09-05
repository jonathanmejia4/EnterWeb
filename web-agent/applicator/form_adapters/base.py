"""
BaseFormAdapter — abstract base class for ATS form filling.

All platform-specific adapters inherit from this and implement
the abstract methods for their specific DOM structure.

SECURITY: HTTPS is enforced before filling ANY form field.
Traffic goes through Mysterium residential proxy — without HTTPS,
the exit node could read form data, passwords, and resume contents.
"""

import logging
from abc import ABC, abstractmethod
from typing import Optional

logger = logging.getLogger(__name__)


class SecurityError(Exception):
    """Raised when a security check fails (e.g., non-HTTPS page)."""


class BaseFormAdapter(ABC):
    """Base class for ATS form filling adapters."""

    platform: str = "unknown"
    requires_login: bool = False  # True → headless=False, user handles auth

    # ATS-specific iframe selectors (override in subclass)
    IFRAME_SELECTORS: list = []

    # URL patterns that indicate login/signup/auth pages — NEVER fill these
    _AUTH_URL_PATTERNS = (
        "authenticate", "login", "signin", "sign-in", "sign_in",
        "signup", "sign-up", "sign_up", "register", "create-account",
        "create_account", "oauth", "/sso", "/auth",
    )

    def _enforce_not_auth_page(self, page) -> None:
        """Refuse to fill login/signup/account-creation forms.

        These are NOT job applications. Filling them would create unwanted
        accounts on platforms the user didn't authorize.
        """
        url = page.url.lower()
        for pattern in self._AUTH_URL_PATTERNS:
            if pattern in url:
                raise SecurityError(
                    f"Refusing to fill form — this is a login/signup page: {url}. "
                    "Auto-apply only fills job application forms, not auth pages. "
                    "Log in manually, then provide the direct application URL."
                )

    async def detect_iframe_host(self, page) -> "str | None":
        """Check if the target ATS form is inside an iframe on this page.

        Returns the iframe's CSS selector if found, else None. Subclasses
        override IFRAME_SELECTORS with their ATS-specific patterns.

        Fix-18c: a wildcard like `iframe[src*="greenhouse.io"]` will match
        Greenhouse's 0×0 telemetry iframe (`iframe#apiproxy...`) on native
        boards.greenhouse.io pages where the form actually lives in the
        main frame. Routing locators into that empty iframe makes
        fill_standard fail with `Required fields not filled`. Guard by
        verifying the matched iframe actually contains expected form
        anchors (`#first_name`, `#email`, etc.) before claiming it as
        the host. If no IFRAME_SELECTORS pattern matches a form-bearing
        frame, fall back to None (form is in main frame).
        """
        anchors = self._iframe_form_anchors()
        for sel in self.IFRAME_SELECTORS:
            try:
                count = await page.locator(sel).count()
                if count < 1:
                    continue
                if not anchors:
                    return sel
                # Probe the iframe for any of the form anchors. If at
                # least one is found, accept this iframe as the host.
                frame_loc = page.frame_locator(sel)
                for anchor_sel in anchors:
                    try:
                        if await frame_loc.locator(anchor_sel).count() >= 1:
                            return sel
                    except Exception:
                        continue
                # No anchors found inside this iframe → it's not the
                # form host. Try the next pattern.
            except Exception:
                continue
        return None

    def _iframe_form_anchors(self) -> list:
        """Return CSS selectors that should exist inside the form-hosting
        iframe. Default empty list (no probing — accept first match).
        Subclasses with known anchor selectors should override this so
        `detect_iframe_host` can distinguish form iframes from sibling
        telemetry iframes that share a domain pattern."""
        return []

    def _root_locator(self, page, iframe_sel: "str | None"):
        """Return a locator root that matches either page.locator or frame_locator.

        When iframe_sel is None, returns page (has .locator() on its surface).
        When iframe_sel is a selector, returns page.frame_locator(iframe_sel)
        which also exposes .locator() scoped inside the iframe.
        Both surfaces have compatible .locator() semantics for fill operations.
        """
        if iframe_sel:
            return page.frame_locator(iframe_sel)
        return page

    async def _resolve_and_remember_iframe(self, page) -> "str | None":
        """Detect + cache the iframe host selector for this adapter instance."""
        if not hasattr(self, "_iframe_host_cached"):
            self._iframe_host_cached = await self.detect_iframe_host(page)
        return self._iframe_host_cached

    def _enforce_https(self, page) -> None:
        """Refuse to interact with non-HTTPS pages.

        This check is critical when using Mysterium proxy: traffic goes through
        a third-party residential exit node. HTTPS encrypts data end-to-end
        (browser -> job board server), so the exit node only sees the domain.
        Without HTTPS, the exit node could read form data and resume contents.
        """
        url = page.url
        if not url.startswith("https://"):
            raise SecurityError(
                f"Refusing to fill form on non-HTTPS page: {url}. "
                "This page is not encrypted — your data would be visible "
                "to the proxy exit node."
            )

    async def dismiss_overlays(self, page, awareness=None) -> None:
        """Dismiss cookie consent banners and overlays that block form filling.

        Called automatically before fill_standard(). Subclasses can override.

        If awareness is passed and a modal with a form is currently open,
        returns immediately — cookie-banner heuristics can accidentally
        close the application modal.
        """
        if awareness is not None:
            try:
                snap = await awareness.snapshot()
                if any(m.get("has_form") for m in snap.modals):
                    logger.debug("dismiss_overlays: modal with form detected, skipping")
                    return
            except Exception:
                pass  # awareness failure → fall through to normal behavior

        selectors = [
            "button:has-text('Accept all')",
            "button:has-text('Accept All')",
            "button:has-text('Accept')",
            "button:has-text('Decline all')",
            "button:has-text('Reject all')",
            "button:has-text('OK')",
            "button:has-text('Got it')",
            "[data-ui='cookie-consent'] button",
            "#onetrust-accept-btn-handler",
            ".cookie-consent__accept",
            ".cc-accept",
        ]
        for sel in selectors:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_visible():
                    await btn.click(timeout=3000)
                    logger.info("Dismissed overlay via '%s'", sel)
                    await page.wait_for_timeout(500)
                    return
            except Exception:
                continue

        # Fallback: remove blocking elements via JS
        try:
            await page.evaluate("""() => {
                document.querySelectorAll(
                    '[data-ui="backdrop"], .modal-backdrop, .cookie-overlay, ' +
                    '[data-ui="cookie-consent"], .cookie-consent, .cookie-banner, ' +
                    '#cookie-banner, .gdpr-banner, #onetrust-consent-sdk'
                ).forEach(el => el.remove());
            }""")
        except Exception:
            pass

    @abstractmethod
    def detect(self, url: str) -> bool:
        """Return True if this adapter can handle the given URL."""

    @abstractmethod
    async def map_fields(self, page) -> dict:
        """Map form fields to their purposes.

        Returns a dict like:
        {
            "first_name": "input#first_name",
            "last_name": "input#last_name",
            "email": "input#email",
            "phone": "input#phone",
            "resume": "input[type=file]#resume",
            "cover_letter": "input[type=file]#cover_letter",
            "linkedin": "input#linkedin",
            "custom_questions": [...],
        }
        """

    @abstractmethod
    async def fill_standard(self, page, profile: dict) -> None:
        """Fill name, email, phone, location — no LLM needed."""
        self._enforce_https(page)
        self._enforce_not_auth_page(page)

    @abstractmethod
    async def fill_quick_answers(self, page, quick_answers: dict) -> None:
        """Fill factual fields (visa, experience, start date)."""
        self._enforce_https(page)

    @abstractmethod
    async def upload_resume(self, page, pdf_path: str) -> None:
        """Upload the resume PDF."""
        self._enforce_https(page)

    async def upload_cover_letter(self, page, pdf_path: str) -> None:
        """Upload a cover letter PDF. Override if the platform supports it."""
        self._enforce_https(page)
        logger.debug("%s: cover letter upload not implemented", self.platform)

    @abstractmethod
    async def get_custom_questions(self, page) -> list:
        """Extract custom questions that need LLM answers.

        Returns a list of dicts:
        [
            {
                "id": "question_123",
                "text": "Why do you want to work here?",
                "type": "textarea",  # text, textarea, select, radio, checkbox
                "selector": "textarea#question_123",
                "options": [],  # for select/radio/checkbox
                "required": True,
                "max_length": 500,  # None if no limit
            },
        ]
        """

    @abstractmethod
    async def fill_custom_answers(self, page, answers: dict) -> None:
        """Fill in LLM-generated custom question answers.

        answers: {question_id: answer_text}
        """
        self._enforce_https(page)

    @abstractmethod
    async def screenshot(self, page) -> str:
        """Screenshot the completed form for user approval.

        Returns the path to the saved screenshot file.
        """

    @abstractmethod
    async def submit(self, page) -> None:
        """Click the submit button."""
        self._enforce_https(page)

    async def screenshot_confirmation(self, page) -> Optional[str]:
        """Screenshot the confirmation page after submission.

        Returns the path to the screenshot or None.
        """
        try:
            import os
            import time
            screenshots_dir = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                "screenshots",
            )
            os.makedirs(screenshots_dir, exist_ok=True)
            path = os.path.join(
                screenshots_dir,
                f"confirmation_{self.platform}_{int(time.time())}.png",
            )
            await page.screenshot(path=path, full_page=True)
            return path
        except Exception as e:
            logger.warning("Failed to screenshot confirmation: %s", e)
            return None
