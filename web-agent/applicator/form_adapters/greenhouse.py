"""
GreenhouseFormAdapter — fills Greenhouse ATS application forms.

Greenhouse uses a predictable DOM structure at boards.greenhouse.io.
Standard fields have known selectors; custom questions live in
div.custom-question containers.

No login required (Tier A) — runs fully headless.
"""

import logging
import os
import time
from pathlib import Path

from .base import BaseFormAdapter

logger = logging.getLogger(__name__)


# Screenshots dir — WRITABLE per-user (screenshots_dir(): repo .session_cache in dev, app-data when
# packaged). The bundle dir is read-only, so anchoring to Path(__file__) + os.makedirs raised on every
# packaged install. Repo fallback keeps dev identical. Mirrors learned.py's _form_maps_dir() pattern.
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


class GreenhouseFormAdapter(BaseFormAdapter):
    """Form adapter for Greenhouse ATS (boards.greenhouse.io)."""

    platform = "greenhouse"
    requires_login = False

    # Iframe selectors — Greenhouse embeds its form in an iframe on company career pages
    IFRAME_SELECTORS = [
        "iframe#grnhse_iframe",
        'iframe[src*="greenhouse.io"]',
        'iframe[src*="boards.greenhouse.io"]',
        'iframe[src*="job-boards.greenhouse.io"]',
    ]

    def _iframe_form_anchors(self) -> list:
        """Probe selectors that confirm a Greenhouse form lives inside a
        candidate iframe. Used by `detect_iframe_host` to skip sibling
        telemetry iframes (e.g. `iframe#apiproxy...`) that share the
        greenhouse.io src wildcard but don't host the form. Fix-18c."""
        return [
            "input#first_name",
            "input#email",
            "form#application-form",
        ]

    # --- Known Greenhouse selectors ---
    SELECTORS = {
        "first_name": "#first_name",
        "last_name": "#last_name",
        "email": "#email",
        "phone": "#phone",
        "resume": "input[type='file'][id*='resume'], input[type='file'][data-field='resume']",
        "cover_letter": (
            "input[type='file'][id*='cover_letter'], "
            "input[type='file'][data-field='cover_letter']"
        ),
        "linkedin": (
            "#job_application_answers_attributes_0_text_value, "
            "input[id*='linkedin'], input[name*='linkedin']"
        ),
        "website": "input[id*='website'], input[name*='website']",
        "location": "#job_application_location",
        "submit": "input[type='submit'], button[type='submit']",
    }

    # Custom question container
    CUSTOM_QUESTION_CONTAINER = ".field, .custom-question"

    def detect(self, url: str) -> bool:
        """Detect Greenhouse application URLs."""
        url_lower = url.lower()
        return (
            "boards.greenhouse.io" in url_lower
            or "greenhouse.io" in url_lower
            or "job_app" in url_lower and "greenhouse" in url_lower
        )

    async def map_fields(self, page) -> dict:
        """Map Greenhouse form fields to their selectors."""
        self._enforce_https(page)
        fields = {}

        for name, selector in self.SELECTORS.items():
            element = await page.query_selector(selector)
            if element:
                fields[name] = selector
                logger.debug("Greenhouse: found field '%s' at '%s'", name, selector)

        # Map custom questions
        fields["custom_questions"] = await self._find_custom_questions(page)

        return fields

    async def fill_standard(self, page, profile: dict) -> None:
        """Fill standard Greenhouse fields from user profile."""
        self._enforce_https(page)
        self._enforce_not_auth_page(page)
        from applicator.human_behavior import human_fill_field, human_fill_locator, random_delay

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        field_map = {
            "first_name": profile.get("first_name", ""),
            "last_name": profile.get("last_name", ""),
            "email": profile.get("email", ""),
            "phone": profile.get("phone", ""),
        }

        for field_name, value in field_map.items():
            if not value:
                continue
            selector = self.SELECTORS.get(field_name)
            if not selector:
                continue
            loc = root.locator(selector)
            if await loc.count():
                if iframe_sel:
                    await human_fill_locator(page, loc.first, value)
                else:
                    await human_fill_field(page, selector, value)
                await random_delay(0.3, 1.0)
                logger.debug("Greenhouse: filled '%s'", field_name)

        # Fill LinkedIn URL if present
        linkedin = profile.get("linkedin", "")
        if linkedin:
            linkedin_sel = self.SELECTORS["linkedin"]
            loc = root.locator(linkedin_sel)
            if await loc.count():
                if iframe_sel:
                    await human_fill_locator(page, loc.first, linkedin)
                else:
                    await human_fill_field(page, linkedin_sel, linkedin)
                await random_delay(0.3, 0.8)

        # Fill website if present
        website = profile.get("website", "") or profile.get("github", "")
        if website:
            website_sel = self.SELECTORS["website"]
            loc = root.locator(website_sel)
            if await loc.count():
                if iframe_sel:
                    await human_fill_locator(page, loc.first, website)
                else:
                    await human_fill_field(page, website_sel, website)
                await random_delay(0.3, 0.8)

        # Verify required fields were actually filled
        missing = []
        for field in ["first_name", "last_name", "email"]:
            sel = self.SELECTORS.get(field, "")
            loc = root.locator(sel)
            if await loc.count():
                value = await loc.first.input_value()
                if not value.strip():
                    missing.append(field)
            else:
                missing.append(field)
        if missing:
            raise ValueError(
                f"Required fields not filled: {missing}. Form layout may have changed."
            )

    async def fill_quick_answers(self, page, quick_answers: dict) -> None:
        """Fill factual fields that match quick_answer patterns."""
        self._enforce_https(page)
        from applicator.human_behavior import (
            human_fill_field,
            human_fill_locator,
            human_select_option,
            pick_from_dropdown_internal,
            random_delay,
        )

        # React-select detection heuristic (shared between iframe + non-iframe paths).
        # Matches Greenhouse's react-select facade:
        #   <div class="select__control"><input role="combobox"
        #     aria-haspopup="listbox" aria-controls="react-select-X-listbox" ... /></div>
        _react_select_js = (
            "el => {"
            "    const parent = el.closest('[class*=\"select__\"], [class*=\"Select\"]');"
            "    const isCombobox = el.getAttribute('aria-haspopup') === 'listbox' "
            "        && !!el.getAttribute('aria-controls');"
            "    return !!(parent || isCombobox);"
            "}"
        )

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        # Get all visible form fields and try to match them to quick answers
        # For iframe path use locator.all(); for page path use query_selector_all
        # so that _get_field_label (which uses ElementHandle API) stays compatible.
        if iframe_sel:
            field_locators = await root.locator(
                "input[type='text'], select, input[type='radio']"
            ).all()
            for field_loc in field_locators:
                field_id = await field_loc.get_attribute("id") or ""
                # For label, try aria-label then parent label via JS
                label_text = await field_loc.get_attribute("aria-label") or ""
                if not label_text and field_id:
                    label_loc = root.locator(f"label[for='{field_id}']")
                    if await label_loc.count():
                        label_text = (await label_loc.first.inner_text()).strip()
                if not label_text:
                    continue

                label_lower = label_text.lower()
                matched_value = self._match_quick_answer(label_lower, quick_answers)
                if not matched_value:
                    continue

                tag = await field_loc.evaluate("el => el.tagName.toLowerCase()")
                if not field_id:
                    continue
                selector = f"#{field_id}"

                # React-select facade detection — route to pick_from_dropdown_internal
                # BEFORE native <select> handling so combobox-style inputs aren't
                # silently no-op'd by Playwright's select_option (which requires
                # a genuine <select> element).
                is_react_select = False
                try:
                    is_react_select = bool(
                        await field_loc.evaluate(_react_select_js)
                    )
                except Exception:
                    is_react_select = False

                if is_react_select:
                    try:
                        result = await pick_from_dropdown_internal(
                            page=page,
                            root=root,
                            anchor_handle=field_loc,
                            anchor_selector=selector,
                            value=str(matched_value),
                            match_mode="auto",
                            verify_after_ms=800,
                        )
                        if result.get("filled") and result.get("persisted"):
                            await random_delay(0.3, 0.8)
                            logger.debug(
                                "Greenhouse: react-select quick-filled '%s' = '%s' (via=%s)",
                                label_text, matched_value, result.get("matched_via"),
                            )
                            continue
                        logger.debug(
                            "Greenhouse: react-select did not persist for '%s' (err=%s, matched_via=%s)",
                            label_text,
                            result.get("error"),
                            result.get("matched_via"),
                        )
                    except Exception as e:
                        logger.debug(
                            "Greenhouse: react-select route raised for '%s': %s",
                            label_text, e,
                        )
                    # Fall through to native handling only if react-select failed.
                    continue

                if tag == "select":
                    await root.locator(selector).first.select_option(matched_value)
                else:
                    await human_fill_locator(page, root.locator(selector).first, matched_value)
                await random_delay(0.3, 0.8)
                logger.debug("Greenhouse: quick-filled '%s' = '%s'", label_text, matched_value)
            return

        # Non-iframe path (original logic)
        fields = await page.query_selector_all(
            "input[type='text'], select, input[type='radio']"
        )

        for field in fields:
            label_text = await self._get_field_label(page, field)
            if not label_text:
                continue

            label_lower = label_text.lower()
            matched_value = self._match_quick_answer(label_lower, quick_answers)
            if not matched_value:
                continue

            tag = await field.evaluate("el => el.tagName.toLowerCase()")
            field_id = await field.get_attribute("id") or ""
            selector = f"#{field_id}" if field_id else None
            if not selector:
                continue

            # React-select facade detection (non-iframe path).
            is_react_select = False
            try:
                is_react_select = bool(await field.evaluate(_react_select_js))
            except Exception:
                is_react_select = False

            if is_react_select:
                try:
                    result = await pick_from_dropdown_internal(
                        page=page,
                        root=page,
                        anchor_handle=field,
                        anchor_selector=selector,
                        value=str(matched_value),
                        match_mode="auto",
                        verify_after_ms=800,
                    )
                    if result.get("filled") and result.get("persisted"):
                        await random_delay(0.3, 0.8)
                        logger.debug(
                            "Greenhouse: react-select quick-filled '%s' = '%s' (via=%s)",
                            label_text, matched_value, result.get("matched_via"),
                        )
                        continue
                    logger.debug(
                        "Greenhouse: react-select did not persist for '%s' (err=%s, matched_via=%s)",
                        label_text,
                        result.get("error"),
                        result.get("matched_via"),
                    )
                except Exception as e:
                    logger.debug(
                        "Greenhouse: react-select route raised for '%s': %s",
                        label_text, e,
                    )
                continue

            if tag == "select":
                await human_select_option(page, selector, matched_value)
            else:
                await human_fill_field(page, selector, matched_value)
            await random_delay(0.3, 0.8)
            logger.debug("Greenhouse: quick-filled '%s' = '%s'", label_text, matched_value)

    async def upload_resume(self, page, pdf_path: str) -> None:
        """Upload resume PDF to Greenhouse file input."""
        self._enforce_https(page)
        from applicator.human_behavior import random_delay

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        resume_loc = root.locator(self.SELECTORS["resume"])
        if not await resume_loc.count():
            resume_loc = root.locator("input[type='file']")

        if await resume_loc.count():
            await resume_loc.first.set_input_files(pdf_path)
            await random_delay(1, 2)
            logger.info("Greenhouse: uploaded resume from %s", pdf_path)
        else:
            logger.warning("Greenhouse: no resume upload field found")

    async def upload_cover_letter(self, page, pdf_path: str) -> None:
        """Upload cover letter PDF if the field exists."""
        self._enforce_https(page)
        from applicator.human_behavior import random_delay

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        cl_loc = root.locator(self.SELECTORS["cover_letter"])
        if await cl_loc.count():
            await cl_loc.first.set_input_files(pdf_path)
            await random_delay(1, 2)
            logger.info("Greenhouse: uploaded cover letter from %s", pdf_path)

    async def get_custom_questions(self, page) -> list:
        """Extract custom questions from Greenhouse form."""
        self._enforce_https(page)
        return await self._find_custom_questions(page)

    async def fill_custom_answers(self, page, answers: dict) -> None:
        """Fill in custom question answers on Greenhouse form."""
        self._enforce_https(page)
        from applicator.human_behavior import (
            human_fill_field,
            human_fill_locator,
            human_select_option,
            random_delay,
        )

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        for question_id, answer in answers.items():
            if not answer:
                continue

            # First, check if this is a radio group (id is a name attribute)
            radio_loc = root.locator(f"input[type='radio'][name='{question_id}']")
            if await radio_loc.count():
                # Radio group — match answer by value or by label text
                clicked = await self._click_radio_option(
                    page, question_id, answer, root=root
                )
                if clicked:
                    await random_delay(0.5, 1.5)
                    logger.debug("Greenhouse: radio answered '%s'", question_id)
                    continue
                logger.warning(
                    "Greenhouse: no radio option matched '%s' for '%s'",
                    answer, question_id,
                )
                continue

            # Non-radio: find by id or name
            selector = f"#{question_id}"
            loc = root.locator(selector)
            if not await loc.count():
                selector = f"[name='{question_id}']"
                loc = root.locator(selector)

            if not await loc.count():
                logger.warning("Greenhouse: could not find field for question '%s'", question_id)
                continue

            element = loc.first
            tag = await element.evaluate("el => el.tagName.toLowerCase()")

            if tag == "textarea":
                if iframe_sel:
                    await human_fill_locator(page, element, answer)
                else:
                    await human_fill_field(page, selector, answer)
            elif tag == "select":
                if iframe_sel:
                    await element.select_option(answer)
                else:
                    await human_select_option(page, selector, answer)
            elif tag == "input":
                if iframe_sel:
                    await human_fill_locator(page, element, answer)
                else:
                    await human_fill_field(page, selector, answer)

            await random_delay(0.5, 1.5)
            logger.debug("Greenhouse: answered question '%s'", question_id)

    async def screenshot(self, page) -> str:
        """Screenshot the completed Greenhouse form."""
        path = os.path.join(
            str(_screenshots_dir()),
            f"greenhouse_prefill_{int(time.time())}.png",
        )
        await page.screenshot(path=path, full_page=True)
        logger.info("Greenhouse: screenshot saved to %s", path)
        return path

    async def submit(self, page) -> None:
        """Click the Greenhouse submit button."""
        self._enforce_https(page)
        from applicator.human_behavior import human_click, random_delay

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        submit_loc = root.locator(self.SELECTORS["submit"])
        if await submit_loc.count():
            await random_delay(0.5, 1.0)
            if iframe_sel:
                await submit_loc.first.click()
            else:
                await human_click(page, self.SELECTORS["submit"])
            logger.info("Greenhouse: submit button clicked")

            # Wait for navigation or confirmation
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
        else:
            raise RuntimeError("Greenhouse: submit button not found")

    # --- Private helpers ---

    async def _find_custom_questions(self, page) -> list:
        """Find all custom question fields on the Greenhouse form."""
        questions = []

        # Greenhouse puts custom questions in .field containers
        # with labels and various input types
        containers = await page.query_selector_all(self.CUSTOM_QUESTION_CONTAINER)

        for container in containers:
            label_el = await container.query_selector("label")
            if not label_el:
                continue

            label_text = (await label_el.inner_text()).strip()
            if not label_text:
                continue

            # Skip standard fields we already handle
            label_lower = label_text.lower()
            if any(
                skip in label_lower
                for skip in [
                    "first name", "last name", "email", "phone",
                    "resume", "cover letter",
                ]
            ):
                continue

            # Find the input element
            input_el = await container.query_selector(
                "textarea, select, input[type='text'], input[type='radio'], "
                "input[type='checkbox'], input[type='number'], input[type='url']"
            )
            if not input_el:
                continue

            tag = await input_el.evaluate("el => el.tagName.toLowerCase()")
            input_type = await input_el.get_attribute("type") or tag
            field_id = await input_el.get_attribute("id") or ""
            field_name = await input_el.get_attribute("name") or ""
            max_length = await input_el.get_attribute("maxlength")
            required = await input_el.get_attribute("required") is not None

            # Get options for select/radio fields
            options = []
            if tag == "select":
                option_els = await input_el.query_selector_all("option")
                for opt in option_els:
                    val = await opt.get_attribute("value")
                    text = (await opt.inner_text()).strip()
                    if val and text:
                        options.append({"value": val, "text": text})
            elif input_type == "radio":
                radio_els = await container.query_selector_all("input[type='radio']")
                for radio in radio_els:
                    val = await radio.get_attribute("value") or ""
                    radio_label = await self._get_radio_label(container, radio)
                    options.append({"value": val, "text": radio_label or val})

            # For radio groups, use the shared name attribute as the identifier
            # (radio buttons share a name, not an id — the id is per-option).
            if input_type == "radio":
                group_name = field_name
                questions.append({
                    "id": group_name,
                    "text": label_text,
                    "type": "radio",
                    "selector": f"input[type='radio'][name='{group_name}']",
                    "options": options,
                    "required": required,
                    "max_length": None,
                })
            else:
                questions.append({
                    "id": field_id or field_name,
                    "text": label_text,
                    "type": input_type,
                    "selector": f"#{field_id}" if field_id else f"[name='{field_name}']",
                    "options": options,
                    "required": required,
                    "max_length": int(max_length) if max_length else None,
                })

        logger.info("Greenhouse: found %d custom questions", len(questions))
        return questions

    async def _get_field_label(self, page, field) -> str:
        """Get the label text for a form field."""
        field_id = await field.get_attribute("id")
        if field_id:
            label = await page.query_selector(f"label[for='{field_id}']")
            if label:
                return (await label.inner_text()).strip()

        # Try parent container label
        parent = await field.evaluate_handle("el => el.closest('.field, .custom-question')")
        if parent:
            label = await parent.query_selector("label")
            if label:
                return (await label.inner_text()).strip()

        return ""

    async def _get_radio_label(self, container, radio) -> str:
        """Get the label text for a radio button."""
        radio_id = await radio.get_attribute("id")
        if radio_id:
            label = await container.query_selector(f"label[for='{radio_id}']")
            if label:
                return (await label.inner_text()).strip()
        return ""

    async def _click_radio_option(self, page, group_name: str, answer: str, root=None) -> bool:
        """Click the radio button in a group that matches the answer.

        Matches by value attribute first, then by label text (case-insensitive).
        Returns True if a match was clicked.
        root: frame_locator or page (from _root_locator). Defaults to page.
        """
        if root is None:
            root = page
        radio_selector = f"input[type='radio'][name='{group_name}']"
        radios = await root.locator(radio_selector).all()
        answer_lower = answer.lower().strip()

        # Pass 1: exact value match
        for radio in radios:
            val = (await radio.get_attribute("value") or "").strip()
            if val.lower() == answer_lower:
                await radio.click()
                return True

        # Pass 2: label text match
        for radio in radios:
            radio_id = await radio.get_attribute("id")
            if radio_id:
                label = root.locator(f"label[for='{radio_id}']")
                if await label.count():
                    label_text = (await label.first.inner_text()).strip()
                    if label_text.lower() == answer_lower:
                        await radio.click()
                        return True

        # Pass 3: partial/contains match on label text
        for radio in radios:
            radio_id = await radio.get_attribute("id")
            if radio_id:
                label = root.locator(f"label[for='{radio_id}']")
                if await label.count():
                    label_text = (await label.first.inner_text()).strip().lower()
                    if answer_lower in label_text or label_text in answer_lower:
                        await radio.click()
                        return True

        return False

    @staticmethod
    def _match_quick_answer(label_lower: str, quick_answers: dict) -> str:
        """Match a form field label to a quick_answer value."""
        patterns = {
            "authorized": "authorized_to_work",
            "legally authorized": "authorized_to_work",
            "work authorization": "authorized_to_work",
            "sponsorship": "sponsorship_needed",
            "visa": "sponsorship_needed",
            "years of experience": "years_experience",
            "years experience": "years_experience",
            "experience level": "years_experience",
            "start date": "earliest_start",
            "earliest start": "earliest_start",
            "when can you start": "earliest_start",
            "available to start": "earliest_start",
            "notice period": "notice_period",
            "relocat": "willing_to_relocate",
            "language": "languages",
            "education": "education_level",
            "degree": "education_level",
            "driver": "has_drivers_license",
            "transportation": "has_reliable_transportation",
            "felony": "felony_conviction",
            "conviction": "felony_conviction",
            "criminal": "felony_conviction",
            "18 or older": "age_18_or_older",
            "age requirement": "age_18_or_older",
        }

        for pattern, key in patterns.items():
            if pattern in label_lower:
                return quick_answers.get(key, "")
        return ""
