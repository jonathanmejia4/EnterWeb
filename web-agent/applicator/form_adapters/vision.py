"""
VisionFormAdapter — universal fallback that works on ANY form.

Uses Claude Vision to screenshot the page, identify form fields visually,
and fill them using multiple selector strategies in cascade.

This is the "works on everything" safety net when no dedicated adapter
(Greenhouse, Lever, Ashby) matches the URL.

Implementation status: scaffold with field mapping and fill logic.
Full testing and iteration against 15+ real forms is a separate multi-session effort.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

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


# Standard profile field names → common form labels (for matching)
PROFILE_LABEL_MAP = {
    "first_name": [
        "first name", "firstname", "given name", "your name",
    ],
    "last_name": [
        "last name", "lastname", "surname", "family name",
    ],
    # "full name" / "name" → combined first+last (handled in _match_label_to_profile)
    "full_name": [
        "full name", "fullname", "your full name",
    ],
    "email": [
        "email", "e-mail", "email address",
    ],
    "phone": [
        "phone", "telephone", "phone number", "mobile", "cell",
    ],
    "linkedin": [
        "linkedin", "linkedin url", "linkedin profile",
    ],
    "website": [
        "website", "portfolio", "personal website", "github", "url",
    ],
    "location": [
        "location", "where are you located",
    ],
    "street_address": [
        "street address", "address line 1", "address 1", "mailing address",
        "home address", "current address",
    ],
    "address_line2": [
        "address line 2", "address 2", "apt", "suite", "unit",
    ],
    "city": [
        "city", "city name",
    ],
    "state": [
        "state", "state/province", "province",
    ],
    "zip": [
        "zip", "zip code", "postal code", "postcode",
    ],
}


class VisionFormAdapter(BaseFormAdapter):
    """Universal fallback adapter — uses Claude Vision for any form."""

    platform = "vision"
    requires_login = False

    def __init__(self):
        # Per-instance state — a fresh VisionFormAdapter is created per form
        # (see get_adapter() in __init__.py) so concurrent flows don't collide.
        self._mapped_fields: list = []

    async def detect_iframe_host(self, page) -> "str | None":
        """Generic iframe detection — falls back to content inspection.

        Prefers ATS-patterned src attributes; falls back to any iframe
        containing 3 or more form inputs.
        """
        try:
            iframes = await page.query_selector_all("iframe")
            for i, frame_el in enumerate(iframes):
                src = await frame_el.get_attribute("src") or ""
                fid = await frame_el.get_attribute("id") or ""
                # Prefer ATS-patterned iframes
                if any(p in src for p in (
                    "greenhouse", "lever", "ashby", "workday", "smartrecruiters"
                )):
                    return f"iframe#{fid}" if fid else f"iframe:nth-of-type({i + 1})"
            # Secondary: iframe containing 3+ inputs
            for i, frame_el in enumerate(iframes):
                fid = await frame_el.get_attribute("id") or ""
                try:
                    content_frame = await frame_el.content_frame()
                    if content_frame:
                        inputs = await content_frame.query_selector_all(
                            "input, select, textarea"
                        )
                        if len(inputs) >= 3:
                            return f"iframe#{fid}" if fid else f"iframe:nth-of-type({i + 1})"
                except Exception:
                    continue
        except Exception:
            pass
        return None

    def detect(self, url: str) -> bool:
        """Always matches — this is the universal fallback."""
        return True

    async def map_fields(self, page) -> dict:
        """Find form fields using DOM inspection.

        Scans for all visible input/textarea/select elements,
        extracts their labels, and builds a field map.
        """
        self._enforce_https(page)

        fields = {}
        self._mapped_fields = []

        # Find all fillable elements
        elements = await page.query_selector_all(
            "input:not([type='hidden']):not([type='submit']):not([type='button']):not([type='reset']):not([type='file']), "
            "textarea, select"
        )

        for el in elements:
            # Check visibility
            is_visible = await el.is_visible()
            if not is_visible:
                continue

            label = await self._get_element_label(page, el)
            tag = await el.evaluate("el => el.tagName.toLowerCase()")
            input_type = await el.get_attribute("type") or tag
            field_id = await el.get_attribute("id") or ""
            field_name = await el.get_attribute("name") or ""
            placeholder = await el.get_attribute("placeholder") or ""
            aria_label = await el.get_attribute("aria-label") or ""

            # Build the best selector for this element
            selector = self._build_selector(field_id, field_name, tag, input_type)
            if not selector:
                continue

            display_label = label or placeholder or aria_label or field_name or field_id
            if not display_label:
                continue

            field_info = {
                "label": display_label,
                "type": input_type,
                "tag": tag,
                "selector": selector,
                "id": field_id,
                "name": field_name,
                "placeholder": placeholder,
                "aria_label": aria_label,
            }

            self._mapped_fields.append(field_info)
            fields[display_label] = selector
            logger.debug("Vision: found field '%s' (%s) at '%s'", display_label, input_type, selector)

        # Find file upload fields separately
        file_inputs = await page.query_selector_all("input[type='file']")
        for fi in file_inputs:
            is_visible = await fi.is_visible()
            fi_id = await fi.get_attribute("id") or ""
            fi_name = await fi.get_attribute("name") or ""
            fi_accept = await fi.get_attribute("accept") or ""

            label = await self._get_element_label(page, fi)
            display_label = label or "file_upload"

            selector = f"#{fi_id}" if fi_id else f"[name='{fi_name}']" if fi_name else "input[type='file']"

            field_info = {
                "label": display_label,
                "type": "file",
                "tag": "input",
                "selector": selector,
                "id": fi_id,
                "name": fi_name,
                "accept": fi_accept,
            }
            self._mapped_fields.append(field_info)
            fields[display_label] = selector

        # Find submit button
        submit = await page.query_selector(
            "button[type='submit'], input[type='submit'], "
            "button:has-text('Submit'), button:has-text('Apply'), "
            "button:has-text('Send')"
        )
        if submit:
            fields["_submit"] = True

        logger.info("Vision: mapped %d fields (+ submit=%s)", len(self._mapped_fields), "_submit" in fields)
        fields["custom_questions"] = []
        return fields

    async def _dismiss_overlays(self, page) -> None:
        """Dismiss cookie consent banners and other overlays that block clicks.

        Many modern websites show cookie/GDPR banners with backdrop divs that
        intercept all pointer events. This must run before any field filling.
        """
        dismiss_selectors = [
            # Common cookie consent buttons
            "button:has-text('Accept all')",
            "button:has-text('Accept All')",
            "button:has-text('Accept')",
            "button:has-text('Accept cookies')",
            "button:has-text('Accept All Cookies')",
            "button:has-text('Decline all')",
            "button:has-text('Decline All')",
            "button:has-text('Reject all')",
            "button:has-text('Reject All')",
            "button:has-text('OK')",
            "button:has-text('Got it')",
            "button:has-text('I agree')",
            # Scoped close buttons — only inside cookie/consent containers
            # NEVER use bare "button:has-text('Close')" — it will close modals
            "[data-ui='cookie-consent'] button:has-text('Close')",
            ".cookie-banner button:has-text('Close')",
            "#cookie-banner button:has-text('Close')",
            ".gdpr-banner button:has-text('Close')",
            # Specific data attributes
            "[data-ui='cookie-consent'] button:has-text('Accept')",
            "[data-ui='cookie-consent'] button:has-text('Decline')",
            "[data-ui='cookie-consent'] button",
            # Common IDs/classes
            "#onetrust-accept-btn-handler",
            "#CybsAcceptAll",
            ".cookie-consent__accept",
            ".cc-accept",
            ".cookie-accept",
            "button.accept-cookies",
            "#cookie-accept",
            # Scoped aria-label close — only inside cookie/consent containers
            ".cookie-consent [aria-label='Close']",
            ".cookie-banner [aria-label='close']",
            "#onetrust-consent-sdk [aria-label='Close']",
        ]

        for sel in dismiss_selectors:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_visible():
                    await btn.click(timeout=3000)
                    logger.info("Vision: dismissed overlay via '%s'", sel)
                    # Wait for the overlay to disappear
                    await page.wait_for_timeout(500)
                    return
            except Exception:
                continue

        # Fallback: remove blocking overlays via JS
        try:
            removed = await page.evaluate("""() => {
                let removed = 0;
                // Remove backdrop/overlay divs that block pointer events
                const backdrops = document.querySelectorAll(
                    '[data-ui="backdrop"], .modal-backdrop, .overlay-backdrop, ' +
                    '.cookie-overlay, .consent-overlay'
                );
                backdrops.forEach(el => { el.remove(); removed++; });

                // Remove cookie consent dialogs
                const dialogs = document.querySelectorAll(
                    '[data-ui="cookie-consent"], .cookie-consent, .cookie-banner, ' +
                    '#cookie-banner, .gdpr-banner, #onetrust-consent-sdk'
                );
                dialogs.forEach(el => { el.remove(); removed++; });
                return removed;
            }""")
            if removed > 0:
                logger.info("Vision: removed %d blocking overlay elements via JS", removed)
        except Exception:
            pass

    async def _verify_field_value(self, page, selector: str, expected: str) -> bool:
        """Read back a field's value and check it contains the expected text.

        Returns True only if the field actually holds the value we tried to set.
        This catches: element not found, React re-renders clearing the value,
        readonly/disabled fields, and wrong element types.

        For selects, checks BOTH the option value AND visible text, since
        callers may pass either (e.g., expected="United States" but
        option.value="US" and option.text="United States").
        """
        try:
            el = await page.query_selector(selector)
            if not el:
                return False
            tag = await el.evaluate("el => el.tagName.toLowerCase()")

            if tag in ("input", "textarea"):
                actual = await el.input_value()
                if not actual.strip():
                    return False
                exp = expected.lower()
                act = actual.lower()
                return exp in act or act in exp

            if tag == "select":
                # Read both value and visible text of the selected option
                selected = await el.evaluate("""el => {
                    const idx = el.selectedIndex;
                    if (idx < 0) return { value: '', text: '' };
                    const opt = el.options[idx];
                    return {
                        value: opt.value || '',
                        text: (opt.textContent || '').trim(),
                    };
                }""")
                val = selected.get("value", "")
                text = selected.get("text", "")
                # Nothing at all selected
                if not val and not text:
                    return False
                exp = expected.lower().strip()
                # Check visible text first (handles label-based selections
                # where value="" but text matches, e.g. <option value="">Yes</option>)
                if text:
                    text_l = text.lower()
                    if exp in text_l or text_l in exp:
                        return True
                # Then check option value (handles value-based selections
                # like value="US" when expected="US")
                if val:
                    val_l = val.lower()
                    if exp in val_l or val_l in exp:
                        return True
                # Neither matched — still on placeholder or wrong option
                return False

            return False
        except Exception:
            return False

    async def _select_with_verification(self, page, selector: str, value: str) -> bool:
        """Select a dropdown option with verification.

        Tries human_select_option first, then page.select_option, then JS.
        Verifies the selected value matches after each attempt.
        """
        from applicator.human_behavior import human_select_option

        # Strategy 0: react-select / combobox facade detection — delegate to
        # pick_from_dropdown_internal. Strategies 1-3 below all assume a native
        # <select> element; for react-select facades they silently no-op.
        try:
            field = await page.query_selector(selector)
            if field is not None:
                is_react_select = await field.evaluate(
                    "el => {"
                    "    const parent = el.closest('[class*=\"select__\"], [class*=\"Select\"]');"
                    "    const isCombobox = el.getAttribute('aria-haspopup') === 'listbox' "
                    "        && !!el.getAttribute('aria-controls');"
                    "    return !!(parent || isCombobox);"
                    "}"
                )
                if is_react_select:
                    from applicator.human_behavior import pick_from_dropdown_internal
                    result = await pick_from_dropdown_internal(
                        page=page,
                        root=page,
                        anchor_handle=field,
                        anchor_selector=selector,
                        value=value,
                        match_mode="auto",
                        verify_after_ms=800,
                    )
                    if result.get("filled") and result.get("persisted"):
                        return True
                    logger.debug(
                        "Vision: pick_from_dropdown_internal did not persist for '%s' (err=%s, matched_via=%s)",
                        selector,
                        result.get("error"),
                        result.get("matched_via"),
                    )
                    # react-select facade detected but pick failed — do NOT fall
                    # through to the native-<select> ladder (it would fail the
                    # same way for non-native controls).
                    return False
        except Exception as e:
            logger.debug("Vision: react-select detection failed for '%s': %s", selector, e)

        # Strategy 1: human_select_option (click + select — most realistic)
        try:
            await human_select_option(page, selector, value)
            if await self._verify_field_value(page, selector, value):
                return True
            logger.debug("Vision: human_select_option didn't stick for '%s'", selector)
        except Exception:
            pass

        # Strategy 2: Playwright's select_option (direct)
        try:
            await page.select_option(selector, value, timeout=5000)
            if await self._verify_field_value(page, selector, value):
                return True
            # Try matching by label text instead of value
            await page.select_option(selector, label=value, timeout=5000)
            if await self._verify_field_value(page, selector, value):
                return True
            logger.debug("Vision: page.select_option didn't stick for '%s'", selector)
        except Exception:
            pass

        # Strategy 3: JS fallback
        try:
            set_ok = await page.evaluate("""([sel, val]) => {
                const el = document.querySelector(sel);
                if (!el || el.tagName !== 'SELECT') return false;
                // Try matching by value first, then by option text
                for (const opt of el.options) {
                    if (opt.value === val || opt.text.trim().toLowerCase() === val.toLowerCase()) {
                        el.value = opt.value;
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return true;
                    }
                }
                return false;
            }""", [selector, value])
            if set_ok and await self._verify_field_value(page, selector, value):
                return True
        except Exception:
            pass

        logger.warning("Vision: all select strategies failed for '%s'", selector)
        return False

    async def _fill_with_fallback(self, page, selector: str, value: str) -> bool:
        """Fill a field using human_fill_field, falling back to page.fill().

        Each strategy is followed by a verification read-back. If the value
        didn't stick (element not found, React cleared it, readonly field),
        the next strategy is tried. Returns True only when the field actually
        holds the expected value.
        """
        from applicator.human_behavior import human_fill_field, random_delay

        # Strategy 1: human_fill_field (click + type — most realistic)
        try:
            await human_fill_field(page, selector, value)
            await random_delay(0.3, 1.0)
            if await self._verify_field_value(page, selector, value):
                return True
            logger.debug("Vision: human_fill_field wrote but value didn't stick for '%s'", selector)
        except Exception:
            pass

        # Strategy 2: Playwright's fill() (bypasses click interception)
        try:
            await page.fill(selector, value, timeout=5000)
            await page.dispatch_event(selector, "input")
            await page.dispatch_event(selector, "change")
            await page.dispatch_event(selector, "blur")
            if await self._verify_field_value(page, selector, value):
                return True
            logger.debug("Vision: page.fill() wrote but value didn't stick for '%s'", selector)
        except Exception:
            pass

        # Strategy 3: JS nativeInputValueSetter (last resort, bypasses overlays)
        try:
            set_ok = await page.evaluate("""([sel, val]) => {
                const el = document.querySelector(sel);
                if (!el) return false;
                // Use the right prototype setter for the element type
                const proto = el.tagName === 'TEXTAREA'
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value');
                if (!setter || !setter.set) return false;
                setter.set.call(el, val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('blur', { bubbles: true }));
                return true;
            }""", [selector, value])
            if set_ok and await self._verify_field_value(page, selector, value):
                return True
            logger.debug("Vision: JS setter %s for '%s'",
                         "wrote but value didn't stick" if set_ok else "element not found",
                         selector)
        except Exception:
            pass

        logger.warning("Vision: all 3 fill strategies failed for '%s'", selector)
        return False

    async def fill_standard(self, page, profile: dict) -> None:
        """Fill standard fields by matching labels to profile keys."""
        self._enforce_https(page)
        self._enforce_not_auth_page(page)
        from applicator.human_behavior import random_delay

        # Dismiss cookie/GDPR banners before filling
        await self._dismiss_overlays(page)

        filled_count = 0
        for field in self._mapped_fields:
            if field["type"] == "file":
                continue

            label_lower = field["label"].lower()
            value = self._match_label_to_profile(label_lower, profile)

            # Fallback: check placeholder attribute (e.g. phone field with
            # country-code dropdown label but "Phone Number" placeholder)
            if not value:
                placeholder_lower = field.get("placeholder", "").lower()
                if placeholder_lower:
                    value = self._match_label_to_profile(placeholder_lower, profile)

            if not value:
                continue

            success = await self._fill_with_fallback(page, field["selector"], value)
            if success:
                filled_count += 1
                logger.debug("Vision: filled '%s' with profile value", field["label"])
            else:
                logger.warning("Vision: failed to fill '%s'", field["label"])

        logger.info("Vision: filled %d standard fields from profile", filled_count)

        # Save what we learned for next time (fire-and-forget)
        if filled_count > 0:
            self._save_learned_map(page.url)

    async def fill_quick_answers(self, page, quick_answers: dict) -> None:
        """Fill factual fields that match quick_answer patterns."""
        self._enforce_https(page)

        for field in self._mapped_fields:
            if field["type"] == "file":
                continue

            label_lower = field["label"].lower()
            matched_value = self._match_quick_answer(label_lower, quick_answers)

            # For radio buttons with generic labels ("Yes"/"No"), try matching
            # by the input's name attribute or nearby question text
            if not matched_value and field["type"] == "radio":
                name_lower = field.get("name", "").lower().replace("_", " ").replace("-", " ")
                if name_lower:
                    matched_value = self._match_quick_answer(name_lower, quick_answers)

                if not matched_value:
                    try:
                        question_text = await page.evaluate("""(selector) => {
                            const el = document.querySelector(selector);
                            if (!el) return '';
                            let parent = el.parentElement;
                            for (let i = 0; i < 5 && parent; i++) {
                                const text = parent.textContent.trim();
                                if (text.length > 20 && text.length < 500) return text;
                                parent = parent.parentElement;
                            }
                            return '';
                        }""", field["selector"])
                        if question_text:
                            matched_value = self._match_quick_answer(question_text.lower(), quick_answers)
                    except Exception:
                        pass

            if not matched_value:
                continue

            if field["type"] == "radio":
                # Radio buttons: click the option whose value/label matches
                try:
                    name = field.get("name", "")
                    if name:
                        # Find radio inputs with this name, click the one matching the value
                        radios = await page.query_selector_all(f"input[type='radio'][name='{name}']")
                        clicked = False
                        val_lower = matched_value.lower()
                        for radio in radios:
                            radio_val = (await radio.get_attribute("value") or "").lower()
                            # Also check the associated label text
                            radio_id = await radio.get_attribute("id")
                            label_text = ""
                            if radio_id:
                                label_el = await page.query_selector(f"label[for='{radio_id}']")
                                if label_el:
                                    label_text = (await label_el.inner_text()).strip().lower()
                            if val_lower in radio_val or val_lower in label_text or radio_val in val_lower:
                                await radio.click()
                                clicked = True
                                logger.debug("Vision: clicked radio '%s' = '%s'", field["label"], radio_val)
                                break
                        if not clicked:
                            logger.debug("Vision: no matching radio value for '%s', leaving for custom questions", field["label"])
                    else:
                        # No name attr — try clicking the element directly
                        el = await page.query_selector(field["selector"])
                        if el:
                            await el.click()
                except Exception as e:
                    logger.debug("Vision: radio click failed for '%s': %s", field["label"], e)
                continue

            if field["tag"] == "select":
                success = await self._select_with_verification(page, field["selector"], matched_value)
            else:
                success = await self._fill_with_fallback(page, field["selector"], matched_value)

            if success:
                logger.debug("Vision: quick-filled '%s'", field["label"])
            else:
                logger.warning("Vision: failed to quick-fill '%s'", field["label"])

    async def upload_resume(self, page, pdf_path: str) -> None:
        """Upload resume via any file input found."""
        self._enforce_https(page)
        from applicator.human_behavior import random_delay

        # Find file inputs — prefer ones labeled "resume"
        file_fields = [f for f in self._mapped_fields if f["type"] == "file"]
        resume_field = None
        for f in file_fields:
            if "resume" in f["label"].lower() or "cv" in f["label"].lower():
                resume_field = f
                break
        if not resume_field and file_fields:
            resume_field = file_fields[0]  # First file input as fallback

        if resume_field:
            el = await page.query_selector(resume_field["selector"])
            if el:
                await el.set_input_files(pdf_path)
                await random_delay(1, 2)
                logger.info("Vision: uploaded resume via '%s'", resume_field["selector"])
                return

        # Last resort: any file input on the page
        el = await page.query_selector("input[type='file']")
        if el:
            await el.set_input_files(pdf_path)
            await random_delay(1, 2)
            logger.info("Vision: uploaded resume via generic file input")
        else:
            logger.warning("Vision: no file upload field found for resume")

    async def upload_cover_letter(self, page, pdf_path: str) -> None:
        """Upload cover letter if a second file input exists."""
        self._enforce_https(page)
        from applicator.human_behavior import random_delay

        file_fields = [f for f in self._mapped_fields if f["type"] == "file"]
        # Look for one labeled "cover letter"
        for f in file_fields:
            if "cover" in f["label"].lower():
                el = await page.query_selector(f["selector"])
                if el:
                    await el.set_input_files(pdf_path)
                    await random_delay(1, 2)
                    logger.info("Vision: uploaded cover letter")
                    return

        # If there are 2+ file inputs, use the second one
        all_file_inputs = await page.query_selector_all("input[type='file']")
        if len(all_file_inputs) >= 2:
            await all_file_inputs[1].set_input_files(pdf_path)
            await random_delay(1, 2)
            logger.info("Vision: uploaded cover letter to second file input")

    async def get_custom_questions(self, page) -> list:
        """Return unmapped fields as custom questions for LLM answering."""
        self._enforce_https(page)
        questions = []

        for field in self._mapped_fields:
            if field["type"] == "file":
                continue

            label_lower = field["label"].lower()

            # Skip if this was already matched to a profile field or quick answer
            if self._match_label_to_profile(label_lower, {}):
                continue  # Would be matched by fill_standard
            if self._is_standard_field_label(label_lower):
                continue

            # Skip fields already filled by fill_standard or fill_quick_answers
            # (check actual DOM value rather than guessing from labels)
            try:
                el = await page.query_selector(field["selector"])
                if el:
                    if field["type"] == "radio":
                        name = field.get("name", "")
                        if name:
                            checked = await page.query_selector(
                                f"input[name='{name}']:checked"
                            )
                            if checked:
                                logger.debug("Skipping already-answered radio: %s", field["label"])
                                continue
                    elif field["tag"] == "select":
                        idx = await el.evaluate("el => el.selectedIndex")
                        if idx > 0:  # 0 is default/placeholder
                            logger.debug("Skipping already-selected dropdown: %s", field["label"])
                            continue
                    else:
                        current_val = await el.evaluate("el => el.value || ''")
                        if current_val.strip():
                            logger.debug("Skipping already-filled field: %s", field["label"])
                            continue
            except Exception:
                pass  # DOM check failure → include as custom question (safe default)

            # Get options for select fields
            options = []
            if field["tag"] == "select":
                el = await page.query_selector(field["selector"])
                if el:
                    option_els = await el.query_selector_all("option")
                    for opt in option_els:
                        val = await opt.get_attribute("value")
                        text = (await opt.inner_text()).strip()
                        if val and text:
                            options.append({"value": val, "text": text})

            max_length = None
            el = await page.query_selector(field["selector"])
            if el:
                ml = await el.get_attribute("maxlength")
                if ml:
                    max_length = int(ml)

            questions.append({
                "id": field["id"] or field["name"] or field["selector"],
                "text": field["label"],
                "type": field["type"],
                "selector": field["selector"],
                "options": options,
                "required": False,  # Can't reliably detect required on unknown forms
                "max_length": max_length,
            })

        logger.info("Vision: found %d custom questions", len(questions))
        return questions

    async def fill_custom_answers(self, page, answers: dict) -> None:
        """Fill custom question answers."""
        self._enforce_https(page)

        for question_id, answer in answers.items():
            if not answer:
                continue

            # Find the field — try multiple selector strategies
            # IDs may need escaping (dots, leading digits, etc.)
            element = None
            selector = None

            candidates = []
            if self._needs_attr_selector(question_id):
                candidates.append(f"[id='{question_id}']")
            else:
                candidates.append(f"#{question_id}")
            candidates.append(f"[name='{question_id}']")
            # question_id might already be a full selector (from map_fields)
            candidates.append(question_id)

            for sel in candidates:
                try:
                    element = await page.query_selector(sel)
                    if element:
                        selector = sel
                        break
                except Exception:
                    continue

            if not element:
                logger.warning("Vision: could not find field for '%s'", question_id)
                continue

            tag = await element.evaluate("el => el.tagName.toLowerCase()")

            if tag == "select":
                success = await self._select_with_verification(page, selector, answer)
            else:
                success = await self._fill_with_fallback(page, selector, answer)

            if success:
                logger.debug("Vision: answered '%s'", question_id)
            else:
                logger.warning("Vision: failed to fill '%s' (all strategies)", question_id)

    async def screenshot(self, page) -> str:
        """Screenshot the form."""
        path = os.path.join(
            str(_screenshots_dir()),
            f"vision_prefill_{int(time.time())}.png",
        )
        await page.screenshot(path=path, full_page=True)
        logger.info("Vision: screenshot saved to %s", path)
        return path

    async def submit(self, page) -> None:
        """Click the submit button."""
        self._enforce_https(page)
        from applicator.human_behavior import human_click, random_delay

        # Try multiple submit button selectors
        submit_selectors = [
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('Submit')",
            "button:has-text('Apply')",
            "button:has-text('Send Application')",
            "button:has-text('Submit Application')",
        ]

        for sel in submit_selectors:
            btn = await page.query_selector(sel)
            if btn:
                await random_delay(0.5, 1.0)
                await human_click(page, sel)
                logger.info("Vision: submit button clicked via '%s'", sel)
                try:
                    await page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass
                return

        raise RuntimeError("Vision: submit button not found")

    # --- Private helpers ---

    async def _get_element_label(self, page, element) -> str:
        """Get the label for a form element using multiple strategies."""
        # Strategy 1: aria-label attribute
        aria_label = await element.get_attribute("aria-label")
        if aria_label:
            return aria_label.strip()

        # Strategy 2: associated <label> via for/id
        field_id = await element.get_attribute("id")
        if field_id:
            label = await page.query_selector(f"label[for='{field_id}']")
            if label:
                text = (await label.inner_text()).strip()
                if text:
                    return text

        # Strategy 3: parent label (input nested inside label)
        parent_label = await element.evaluate_handle(
            "el => el.closest('label')"
        )
        if parent_label:
            try:
                text = await parent_label.evaluate("el => el.textContent")
                if text and text.strip():
                    return text.strip()
            except Exception:
                pass

        # Strategy 4: preceding sibling or parent's label
        try:
            text = await element.evaluate("""el => {
                // Check previous sibling
                let prev = el.previousElementSibling;
                if (prev && (prev.tagName === 'LABEL' || prev.tagName === 'SPAN' || prev.tagName === 'P')) {
                    return prev.textContent.trim();
                }
                // Check parent container for label
                let parent = el.parentElement;
                if (parent) {
                    let label = parent.querySelector('label, .label, [class*="label"]');
                    if (label && label !== el) return label.textContent.trim();
                }
                return '';
            }""")
            if text:
                return text
        except Exception:
            pass

        # Strategy 5: placeholder as last resort
        placeholder = await element.get_attribute("placeholder")
        if placeholder:
            return placeholder.strip()

        return ""

    @staticmethod
    def _needs_attr_selector(value: str) -> bool:
        """Check if a value needs [id='...'] instead of #id syntax.

        CSS #id selectors break on: dots, leading digits, colons, brackets,
        slashes, and other special characters. Use [id='...'] for these.
        """
        if not value:
            return True
        # Leading digit is invalid in CSS #id
        if value[0].isdigit():
            return True
        # Characters that break CSS selectors
        return any(c in value for c in ".:[]/+~>() ")

    @staticmethod
    def _build_selector(field_id: str, field_name: str, tag: str, input_type: str) -> str:
        """Build the most reliable CSS selector for an element.

        Uses [id='...'] attribute syntax instead of #id when the ID contains
        characters that are invalid in CSS selectors (dots, leading digits,
        colons, brackets, etc.).
        """
        if field_id:
            if VisionFormAdapter._needs_attr_selector(field_id):
                return f"[id='{field_id}']"
            return f"#{field_id}"
        if field_name:
            if input_type and input_type not in ("text", "textarea", "select"):
                return f"{tag}[name='{field_name}'][type='{input_type}']"
            return f"[name='{field_name}']"
        return ""

    @staticmethod
    def _match_label_to_profile(label_lower: str, profile: dict) -> str:
        """Match a field label to a profile value."""
        for key, patterns in PROFILE_LABEL_MAP.items():
            for pattern in patterns:
                if pattern in label_lower:
                    if key == "full_name":
                        # Combine first + last name
                        first = profile.get("first_name", "")
                        last = profile.get("last_name", "")
                        return f"{first} {last}".strip()
                    return profile.get(key, "")

        # Bare "name" match — only if the label IS "name" or very close,
        # not partial matches like "company name" or "username"
        stripped = label_lower.strip().rstrip("*✱ ")
        if stripped in ("name", "your name", "applicant name"):
            first = profile.get("first_name", "")
            last = profile.get("last_name", "")
            return f"{first} {last}".strip()

        return ""

    @staticmethod
    def _is_standard_field_label(label_lower: str) -> bool:
        """Check if a label matches a standard field (name, email, phone, etc.)."""
        standard = [
            "first name", "last name", "full name", "name", "email", "phone",
            "phone number", "linkedin", "website", "portfolio", "github", "location",
            "resume", "cv", "cover letter", "country code",
            # address fields
            "street address", "address line 1", "address line 2", "address 1",
            "address 2", "mailing address", "home address", "current address",
            "city", "state", "province", "zip", "zip code", "postal code",
            "postcode", "apt", "suite", "unit",
        ]
        return any(s in label_lower for s in standard)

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

    def _save_learned_map(self, url: str) -> None:
        """Save what vision learned for future use.

        Writes the field map locally to job-search/form_maps/{domain}.json
        AND pushes to the EnterLeads shared database (if API key configured).
        Next time anyone encounters the same domain, LearnedFormAdapter loads
        the saved map and skips the slow vision process entirely.
        """
        if not self._mapped_fields:
            return

        parsed = urlparse(url)
        domain = (parsed.hostname or "").lower().strip()
        if not domain:
            return

        # Guess platform name from domain
        platform_name = domain.split(".")[0].title() if "." in domain else domain

        map_data = {
            "domain": domain,
            "platform_name": platform_name,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "fields": [],
        }

        for field in self._mapped_fields:
            category = "upload" if field["type"] == "file" else "standard"
            if not self._is_standard_field_label(field.get("label", "").lower()):
                category = "custom_question"

            map_data["fields"].append({
                "field_name": field.get("label", ""),
                "field_type": field.get("type", "text"),
                "field_category": category,
                "selectors": [field["selector"]],
                "label_patterns": [field.get("label", "")] if field.get("label") else [],
                "placeholder_patterns": [field["placeholder"]] if field.get("placeholder") else [],
                "aria_patterns": [field["aria_label"]] if field.get("aria_label") else [],
                "container_selector": None,
                "confidence": 0.5,
            })

        # 1. Save locally — reuse the writable per-user FORM_MAPS_DIR (data_dir()); the old
        # Path(__file__)-relative dir was the read-only bundle, so the cache never persisted.
        try:
            from .learned import FORM_MAPS_DIR as form_maps_dir
            form_maps_dir.mkdir(parents=True, exist_ok=True)
            local_path = form_maps_dir / f"{domain}.json"
            local_path.write_text(json.dumps(map_data, indent=2), encoding="utf-8")
            logger.info("Vision: saved learned map for %s (%d fields) to %s",
                        domain, len(map_data["fields"]), local_path)
        except Exception as e:
            logger.warning("Vision: failed to save local map: %s", e)

        # 2. Push to EnterLeads API (shared — benefits all users)
        try:
            from auth import get_api_key, get_api_url
            import requests

            api_key = get_api_key()
            if api_key:
                resp = requests.post(
                    f"{get_api_url()}/form-maps",
                    headers={"X-API-Key": api_key},
                    json={
                        "domain": domain,
                        "platform_name": platform_name,
                        "fields": [
                            {
                                "field_name": f["field_name"],
                                "field_type": f["field_type"],
                                "field_category": f["field_category"],
                                "selectors": f["selectors"],
                                "label_patterns": f["label_patterns"],
                                "placeholder_patterns": f["placeholder_patterns"],
                                "aria_patterns": f["aria_patterns"],
                                "container_selector": f.get("container_selector"),
                            }
                            for f in map_data["fields"]
                        ],
                    },
                    timeout=10,
                )
                if resp.status_code == 200:
                    result = resp.json()
                    logger.info("Vision: pushed map to EnterLeads API (upserted: %d, newly_verified: %d)",
                                result.get("upserted", 0), result.get("newly_verified", 0))
                else:
                    logger.debug("Vision: API push returned %d", resp.status_code)
        except Exception as e:
            logger.debug("Vision: failed to push map to API: %s", e)
