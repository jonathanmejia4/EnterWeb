"""
AshbyFormAdapter — fills Ashby ATS application forms.

Ashby uses React with data-testid attributes at jobs.ashbyhq.com.
Standard fields use data-testid or name attributes; custom questions
are in structured containers.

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


class AshbyFormAdapter(BaseFormAdapter):
    """Form adapter for Ashby ATS (jobs.ashbyhq.com)."""

    platform = "ashby"
    requires_login = False

    # Iframe selectors — Ashby may be embedded via iframe on company career pages
    IFRAME_SELECTORS = [
        'iframe[src*="ashbyhq.com"]',
        'iframe[src*="jobs.ashbyhq.com"]',
    ]

    # --- Known Ashby selectors ---
    # Ashby uses data-testid and aria-label attributes, plus standard name attrs.
    # Multiple selectors per field for resilience against layout changes.
    SELECTORS = {
        "first_name": (
            '[data-testid="first-name-input"], '
            'input[name="firstName"], '
            'input[aria-label*="First" i]'
        ),
        "last_name": (
            '[data-testid="last-name-input"], '
            'input[name="lastName"], '
            'input[aria-label*="Last" i]'
        ),
        "email": (
            '[data-testid="email-input"], '
            'input[name="email"], '
            'input[type="email"]'
        ),
        "phone": (
            '[data-testid="phone-input"], '
            'input[name="phone"], '
            'input[type="tel"]'
        ),
        "resume": (
            'input[type="file"][accept*="pdf"], '
            'input[type="file"]'
        ),
        "linkedin": (
            '[data-testid="linkedin-input"], '
            'input[name="linkedIn"], '
            'input[name*="linkedin" i], '
            'input[aria-label*="LinkedIn" i]'
        ),
        "website": (
            '[data-testid="website-input"], '
            'input[name="website"], '
            'input[name="portfolio"], '
            'input[aria-label*="Website" i]'
        ),
        "submit": (
            '[data-testid="submit-application"], '
            'button[type="submit"], '
            'input[type="submit"]'
        ),
    }

    # Custom question container
    CUSTOM_QUESTION_CONTAINER = (
        '[data-testid*="question"], '
        '.ashby-application-form-question, '
        '.application-question'
    )

    def detect(self, url: str) -> bool:
        """Detect Ashby application URLs."""
        url_lower = url.lower()
        return "jobs.ashbyhq.com" in url_lower or "ashbyhq.com" in url_lower

    async def map_fields(self, page) -> dict:
        """Map Ashby form fields to their selectors."""
        self._enforce_https(page)
        fields = {}

        for name, selector in self.SELECTORS.items():
            element = await page.query_selector(selector)
            if element:
                fields[name] = selector
                logger.debug("Ashby: found field '%s' at '%s'", name, selector)

        fields["custom_questions"] = await self._find_custom_questions(page)
        return fields

    async def fill_standard(self, page, profile: dict) -> None:
        """Fill standard Ashby fields from user profile."""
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
                logger.debug("Ashby: filled '%s'", field_name)

        # Fill LinkedIn URL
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

        # Fill website/portfolio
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

        # Verify required fields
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
        from applicator.human_behavior import human_fill_field, human_fill_locator, human_select_option, random_delay

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        if iframe_sel:
            field_locators = await root.locator(
                "input[type='text'], select, input[type='radio'], textarea"
            ).all()
            for field_loc in field_locators:
                field_id = await field_loc.get_attribute("id") or ""
                field_name = await field_loc.get_attribute("name") or ""
                data_testid = await field_loc.get_attribute("data-testid") or ""
                label_text = await field_loc.get_attribute("aria-label") or ""
                if not label_text and field_id:
                    lbl = root.locator(f"label[for='{field_id}']")
                    if await lbl.count():
                        label_text = (await lbl.first.inner_text()).strip()
                if not label_text:
                    continue
                label_lower = label_text.lower()
                matched_value = self._match_quick_answer(label_lower, quick_answers)
                if not matched_value:
                    continue
                tag = await field_loc.evaluate("el => el.tagName.toLowerCase()")
                if field_id:
                    selector = f"#{field_id}"
                elif data_testid:
                    selector = f"[data-testid='{data_testid}']"
                elif field_name:
                    selector = f"[name='{field_name}']"
                else:
                    continue
                if tag == "select":
                    await root.locator(selector).first.select_option(matched_value)
                else:
                    await human_fill_locator(page, root.locator(selector).first, matched_value)
                await random_delay(0.3, 0.8)
                logger.debug("Ashby: quick-filled '%s' = '%s'", label_text, matched_value)
            return

        fields = await page.query_selector_all(
            "input[type='text'], select, input[type='radio'], textarea"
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
            field_name = await field.get_attribute("name") or ""
            data_testid = await field.get_attribute("data-testid") or ""

            if field_id:
                selector = f"#{field_id}"
            elif data_testid:
                selector = f"[data-testid='{data_testid}']"
            elif field_name:
                selector = f"[name='{field_name}']"
            else:
                continue

            if tag == "select":
                await human_select_option(page, selector, matched_value)
            else:
                await human_fill_field(page, selector, matched_value)
            await random_delay(0.3, 0.8)
            logger.debug("Ashby: quick-filled '%s' = '%s'", label_text, matched_value)

    async def upload_resume(self, page, pdf_path: str) -> None:
        """Upload resume PDF to Ashby file input."""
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
            logger.info("Ashby: uploaded resume from %s", pdf_path)
        else:
            logger.warning("Ashby: no resume upload field found")

    async def upload_cover_letter(self, page, pdf_path: str) -> None:
        """Upload cover letter PDF if a second file field exists."""
        self._enforce_https(page)
        from applicator.human_behavior import random_delay

        iframe_sel = await self._resolve_and_remember_iframe(page)
        root = self._root_locator(page, iframe_sel)

        # Ashby typically has a single file upload; look for a second one
        file_inputs = await root.locator("input[type='file']").all()
        if len(file_inputs) >= 2:
            await file_inputs[1].set_input_files(pdf_path)
            await random_delay(1, 2)
            logger.info("Ashby: uploaded cover letter from %s", pdf_path)

    async def get_custom_questions(self, page) -> list:
        """Extract custom questions from Ashby form."""
        self._enforce_https(page)
        return await self._find_custom_questions(page)

    async def fill_custom_answers(self, page, answers: dict) -> None:
        """Fill in custom question answers on Ashby form."""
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

            # Check for radio group
            radio_loc = root.locator(f"input[type='radio'][name='{question_id}']")
            if await radio_loc.count():
                clicked = await self._click_radio_option(page, question_id, answer, root=root)
                if clicked:
                    await random_delay(0.5, 1.5)
                    logger.debug("Ashby: radio answered '%s'", question_id)
                    continue
                logger.warning(
                    "Ashby: no radio option matched '%s' for '%s'",
                    answer, question_id,
                )
                continue

            # Find by id, data-testid, or name
            selector = f"#{question_id}"
            loc = root.locator(selector)
            if not await loc.count():
                selector = f"[data-testid='{question_id}']"
                loc = root.locator(selector)
            if not await loc.count():
                selector = f"[name='{question_id}']"
                loc = root.locator(selector)

            if not await loc.count():
                logger.warning("Ashby: could not find field for question '%s'", question_id)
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
            logger.debug("Ashby: answered question '%s'", question_id)

    async def screenshot(self, page) -> str:
        """Screenshot the completed Ashby form."""
        path = os.path.join(
            str(_screenshots_dir()),
            f"ashby_prefill_{int(time.time())}.png",
        )
        await page.screenshot(path=path, full_page=True)
        logger.info("Ashby: screenshot saved to %s", path)
        return path

    async def submit(self, page) -> None:
        """Click the Ashby submit button."""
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
            logger.info("Ashby: submit button clicked")

            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
        else:
            raise RuntimeError("Ashby: submit button not found")

    # --- Private helpers ---

    async def _find_custom_questions(self, page) -> list:
        """Find all custom question fields on the Ashby form."""
        questions = []

        # Ashby wraps questions in containers — try multiple selectors
        containers = await page.query_selector_all(self.CUSTOM_QUESTION_CONTAINER)

        # If no question containers found, fall back to scanning all label/input pairs
        if not containers:
            containers = await page.query_selector_all(
                "div:has(> label):has(> input), "
                "div:has(> label):has(> textarea), "
                "div:has(> label):has(> select)"
            )

        for container in containers:
            label_el = await container.query_selector("label")
            if not label_el:
                continue

            label_text = (await label_el.inner_text()).strip()
            if not label_text:
                continue

            # Skip standard fields
            label_lower = label_text.lower()
            if any(
                skip in label_lower
                for skip in [
                    "first name", "last name", "email", "phone",
                    "resume", "cover letter", "linkedin",
                ]
            ):
                continue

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
            data_testid = await input_el.get_attribute("data-testid") or ""
            max_length = await input_el.get_attribute("maxlength")
            required = await input_el.get_attribute("required") is not None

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

            # Build identifier — prefer data-testid > id > name
            identifier = data_testid or field_id or field_name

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
                if data_testid:
                    sel = f"[data-testid='{data_testid}']"
                elif field_id:
                    sel = f"#{field_id}"
                else:
                    sel = f"[name='{field_name}']"

                questions.append({
                    "id": identifier,
                    "text": label_text,
                    "type": input_type,
                    "selector": sel,
                    "options": options,
                    "required": required,
                    "max_length": int(max_length) if max_length else None,
                })

        logger.info("Ashby: found %d custom questions", len(questions))
        return questions

    async def _get_field_label(self, page, field) -> str:
        """Get the label text for a form field."""
        # Try aria-label first (Ashby uses this)
        aria_label = await field.get_attribute("aria-label")
        if aria_label:
            return aria_label.strip()

        field_id = await field.get_attribute("id")
        if field_id:
            label = await page.query_selector(f"label[for='{field_id}']")
            if label:
                return (await label.inner_text()).strip()

        # Try parent container label
        parent = await field.evaluate_handle(
            "el => el.closest('[data-testid], .application-question')"
        )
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
        """Click the radio button in a group that matches the answer."""
        if root is None:
            root = page
        radios = await root.locator(f"input[type='radio'][name='{group_name}']").all()
        answer_lower = answer.lower().strip()

        for radio in radios:
            val = (await radio.get_attribute("value") or "").strip()
            if val.lower() == answer_lower:
                await radio.click()
                return True

        for radio in radios:
            radio_id = await radio.get_attribute("id")
            if radio_id:
                label = root.locator(f"label[for='{radio_id}']")
                if await label.count():
                    label_text = (await label.first.inner_text()).strip()
                    if label_text.lower() == answer_lower:
                        await radio.click()
                        return True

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
            "salary": "salary_expectation",
            "compensation": "salary_expectation",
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
