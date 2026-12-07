"""
Human-like browser behavior helpers for anti-detection.

Provides realistic typing, scrolling, clicking, and delay patterns
that mimic actual human interaction with web forms.
"""

import asyncio
import math
import random
import re


def _gauss_delay(mean: float, stddev: float, minimum: float = 0.05) -> float:
    """Generate a Gaussian-distributed delay — clusters around mean with occasional outliers."""
    return max(minimum, random.gauss(mean, stddev))


async def random_delay(min_s: float, max_s: float) -> None:
    """Sleep for a random duration between min_s and max_s seconds."""
    await asyncio.sleep(random.uniform(min_s, max_s))


async def human_mouse_move(page, target_x: float, target_y: float, steps: int = 0) -> None:
    """Move mouse to target like a real human hand holding a mouse.

    Real humans:
      - Wander before reaching the target — sometimes drift to a wrong spot first
      - Circle/orbit near the target before landing on it
      - Have hand tremor (chaotic micro-jitter, not smooth curves)
      - Speed varies wildly — fast flicks, slow crawls, random pauses
      - Overshoot then correct back ~40% of the time
      - Occasionally pause mid-movement (distracted, reading, thinking)
    """
    current = await page.evaluate("() => ({x: window._mouseX || 0, y: window._mouseY || 0})")
    start_x = current.get("x", random.randint(100, 500))
    start_y = current.get("y", random.randint(100, 400))

    dx = target_x - start_x
    dy = target_y - start_y
    distance = math.sqrt(dx * dx + dy * dy)

    if distance < 5:
        await page.mouse.move(target_x, target_y)
        return

    if steps <= 0:
        steps = max(12, min(45, int(distance / 10)))

    # Perpendicular direction for lateral drift
    if distance > 0:
        perp_x = -dy / distance
        perp_y = dx / distance
    else:
        perp_x, perp_y = 0, 0

    # --- Wandering: 25% chance the mouse drifts to a wrong spot first ---
    if random.random() < 0.25 and distance > 80:
        wander_x = start_x + dx * random.uniform(0.3, 0.7) + perp_x * random.gauss(0, distance * 0.4)
        wander_y = start_y + dy * random.uniform(0.3, 0.7) + perp_y * random.gauss(0, distance * 0.4)
        # Quick drift to the wrong spot
        drift_steps = random.randint(5, 10)
        for i in range(drift_steps):
            t = (i + 1) / drift_steps
            wx = start_x + (wander_x - start_x) * t + random.gauss(0, 2)
            wy = start_y + (wander_y - start_y) * t + random.gauss(0, 2)
            await page.mouse.move(wx, wy)
            await asyncio.sleep(_gauss_delay(0.015, 0.008, 0.005))
        # Pause at the wrong spot (human realizes wrong target)
        await asyncio.sleep(random.uniform(0.1, 0.4))
        # Update start position
        start_x, start_y = wander_x, wander_y
        dx = target_x - start_x
        dy = target_y - start_y
        distance = math.sqrt(dx * dx + dy * dy)
        if distance > 0:
            perp_x = -dy / distance
            perp_y = dx / distance

    # --- Build a chaotic Bezier path with 2 wild control points ---
    # Wide elliptical arcs with random arc radius per control point.
    # Both control points favor the SAME SIDE 70% of the time (smooth arc).
    side = 1 if random.random() < 0.5 else -1
    same_side = random.random() < 0.70  # 70% smooth arc, 30% S-curve
    # Each control point gets its own random arc radius
    arc_r1 = distance * random.uniform(0.25, 0.60)
    arc_r2 = distance * random.uniform(0.20, 0.55)
    cp1_lateral = side * random.uniform(arc_r1 * 0.4, arc_r1)
    cp2_lateral = (side if same_side else -side) * random.uniform(arc_r2 * 0.3, arc_r2)
    cp1_x = start_x + dx * random.uniform(0.15, 0.45) + perp_x * cp1_lateral
    cp1_y = start_y + dy * random.uniform(0.15, 0.45) + perp_y * cp1_lateral
    cp2_x = start_x + dx * random.uniform(0.55, 0.85) + perp_x * cp2_lateral
    cp2_y = start_y + dy * random.uniform(0.55, 0.85) + perp_y * cp2_lateral

    # --- Overshoot: 40% of the time ---
    overshoot = random.random() < 0.4
    if overshoot and distance > 30:
        overshoot_amt = random.uniform(5, 20)
        final_x = target_x + (dx / distance) * overshoot_amt
        final_y = target_y + (dy / distance) * overshoot_amt
    else:
        final_x, final_y = target_x, target_y

    # --- Tremor amplitude (chaotic, not smooth) ---
    tremor_base = max(2.0, min(10, distance * 0.025))

    # --- Pick 1-2 steps where we randomly pause (human distraction) ---
    pause_at = set()
    if steps > 15:
        pause_at.add(random.randint(4, steps // 2))
        if random.random() < 0.3:
            pause_at.add(random.randint(steps // 2, steps - 3))

    for i in range(steps):
        t = (i + 1) / steps
        t_ease = t * t * (3 - 2 * t)

        # Cubic Bezier
        u = 1 - t_ease
        bx = (u**3 * start_x + 3 * u**2 * t_ease * cp1_x +
              3 * u * t_ease**2 * cp2_x + t_ease**3 * final_x)
        by = (u**3 * start_y + 3 * u**2 * t_ease * cp1_y +
              3 * u * t_ease**2 * cp2_y + t_ease**3 * final_y)

        # Chaotic tremor — varies per-step, not smooth sine wave
        tremor_scale = random.uniform(0.3, 1.5) * tremor_base
        bx += random.gauss(0, tremor_scale)
        by += random.gauss(0, tremor_scale)

        await page.mouse.move(bx, by)

        # Variable speed — some steps fast, some slow, occasional micro-stall
        if i in pause_at:
            await asyncio.sleep(random.uniform(0.08, 0.35))
        else:
            await asyncio.sleep(random.uniform(0.004, 0.025))

    # --- Overshoot correction ---
    if overshoot and distance > 30:
        await asyncio.sleep(random.uniform(0.05, 0.15))
        correction_steps = random.randint(4, 8)
        for i in range(correction_steps):
            t = (i + 1) / correction_steps
            cx = final_x + (target_x - final_x) * t + random.gauss(0, 1.5)
            cy = final_y + (target_y - final_y) * t + random.gauss(0, 1.5)
            await page.mouse.move(cx, cy)
            await asyncio.sleep(random.uniform(0.008, 0.02))

    # --- Orbit: 20% chance we circle near the target before landing ---
    if random.random() < 0.2 and distance > 50:
        orbit_r = random.uniform(8, 25)
        orbit_steps = random.randint(4, 8)
        start_angle = random.uniform(0, 2 * math.pi)
        for i in range(orbit_steps):
            angle = start_angle + (i / orbit_steps) * random.uniform(1.5, 4.0)
            ox = target_x + math.cos(angle) * orbit_r + random.gauss(0, 2)
            oy = target_y + math.sin(angle) * orbit_r + random.gauss(0, 2)
            await page.mouse.move(ox, oy)
            await asyncio.sleep(random.uniform(0.01, 0.03))
        orbit_r *= 0.3  # shrink

    # Final position
    await page.mouse.move(target_x, target_y)
    await page.evaluate(f"() => {{ window._mouseX = {target_x}; window._mouseY = {target_y}; }}")


async def human_type(page, selector: str, text: str) -> None:
    """Type text with variable speed like a human (30-150ms per keystroke).

    Includes occasional micro-pauses (200-400ms) every 5-15 characters
    to simulate thinking/reading while typing.
    """
    next_pause = random.randint(5, 15)
    chars_typed = 0

    for char in text:
        await page.type(selector, char, delay=0)
        await asyncio.sleep(_gauss_delay(0.08, 0.04, 0.02))
        chars_typed += 1

        if chars_typed >= next_pause:
            await asyncio.sleep(_gauss_delay(0.3, 0.1, 0.15))
            chars_typed = 0
            next_pause = random.randint(5, 15)


async def human_keyboard_type(page, text: str) -> None:
    """Type `text` into the CURRENTLY FOCUSED element via the page keyboard,
    with human cadence: Gaussian per-keystroke delay (~30-150ms, clustered at
    ~80ms) plus thinking micro-pauses (~150-450ms) every 5-15 characters.
    Newlines are entered as Shift+Enter so textareas get line breaks without
    submitting the form.

    Assumes the target is already focused (e.g. via `locator.fill("")` to
    clear+focus, or a prior click). Unlike `human_type`, this does NOT
    re-resolve a selector per keystroke — it types into whatever has focus,
    which is faster and avoids multi-match flakiness on the hot path.

    Why this matters: setting a field empty->full in a single event (an
    instant `locator.fill`) is a classic bot signal — form analytics and
    anti-fraud SDKs flag the missing keystroke stream. Real users type.
    """
    next_pause = random.randint(5, 15)
    chars_typed = 0
    lines = text.split("\n")
    for li, line in enumerate(lines):
        for ch in line:
            await page.keyboard.type(ch)
            await asyncio.sleep(_gauss_delay(0.08, 0.04, 0.02))
            chars_typed += 1
            if chars_typed >= next_pause:
                await asyncio.sleep(_gauss_delay(0.3, 0.1, 0.15))
                chars_typed = 0
                next_pause = random.randint(5, 15)
        if li < len(lines) - 1:
            await page.keyboard.down("Shift")
            await page.keyboard.press("Enter")
            await page.keyboard.up("Shift")


async def human_fill_locator(page, locator, value: str, max_type_chars: int = 150) -> None:
    """Human-fill a Playwright Locator that may live inside an iframe.

    Selector-string helpers (human_fill_field / human_type) call
    page.focus(selector) / page.type(selector, ...) which target the MAIN frame
    and cannot reach an element inside an iframe — so iframe fields historically
    fell back to an instant `.fill()` (a bot tell). This helper focuses + clears
    the Locator (frame-aware), then types via the page keyboard, which delivers
    keystrokes to whatever element holds focus regardless of frame.

    Short/medium values are typed key-by-key with human cadence; genuinely long
    values (cover letters) are pasted via a single fill — what a human does too.

    `locator` MUST be a Playwright Locator (e.g. frame.locator(sel) or
    root.locator(sel).first), not a CSS string.
    """
    if value and len(value) <= max_type_chars:
        await locator.click(timeout=5000)        # focus (works inside iframes)
        await locator.fill("", timeout=5000)     # clear, retains focus
        await human_keyboard_type(page, value)   # keyboard types into focused field
    else:
        await locator.fill(value, timeout=5000)  # deliberate clear, or long-form paste


async def human_click(page, selector: str, button: str = "left", click_count: int = 1) -> None:
    """Click an element with natural mouse movement and random offset.

    Moves to the element with jittery hand-tremor path, hovers briefly,
    then clicks at a slightly offset position within the bounding box.

    button: "left" (default) | "right" | "middle"; click_count: 1 (default), 2 = double-click.
    Both go through the trusted CDP mouse, so a right click fires a real `contextmenu`.
    """
    element = await page.query_selector(selector)
    if not element:
        await page.click(selector, button=button, click_count=click_count)
        return

    box = await element.bounding_box()
    if not box:
        await page.click(selector, button=button, click_count=click_count)
        return

    # Click within the element with random offset (not dead center)
    x = box["x"] + box["width"] * random.uniform(0.2, 0.8)
    y = box["y"] + box["height"] * random.uniform(0.2, 0.8)

    await human_mouse_move(page, x, y)
    await random_delay(0.1, 0.3)
    await page.mouse.click(x, y, button=button, click_count=click_count)


async def human_scroll(page, direction: str = "down") -> None:
    """Scroll gradually like a human reading a page.

    Performs 2-5 small scroll increments with pauses between them.
    """
    increments = random.randint(2, 5)
    for _ in range(increments):
        delta = random.randint(100, 300)
        if direction == "up":
            delta = -delta
        await page.mouse.wheel(0, delta)
        await random_delay(0.3, 1.0)


async def human_fill_field(page, selector: str, value: str) -> None:
    """Click a field, clear it, then type with human-like speed.

    Full human interaction: focus -> click -> small pause -> clear -> type -> blur/change.
    Dispatches focus/blur/change events that form validators listen for.
    """
    # Focus events (triggers onfocus handlers)
    await page.focus(selector)
    await page.dispatch_event(selector, "focus")
    await random_delay(0.1, 0.3)

    await human_click(page, selector)
    await random_delay(0.2, 0.5)

    # Triple-click to select all, then delete
    element = await page.query_selector(selector)
    if element:
        await element.click(click_count=3)
        await page.keyboard.press("Backspace")
        await random_delay(0.1, 0.3)

    await human_type(page, selector, value)

    # Blur/change events (triggers onblur/onchange handlers)
    await page.dispatch_event(selector, "blur")
    await page.dispatch_event(selector, "change")


async def human_fill_autocomplete(page, selector: str, value: str, pause: float = 1.5) -> bool:
    """Type into an autocomplete field and click the matching suggestion.

    Many forms (location, company name) show a dropdown of suggestions
    after typing. This types the value, waits for suggestions to appear,
    then clicks the best match.

    Uses a two-phase approach:
      Phase 1: Try known selector patterns (fast, specific)
      Phase 2: Generic scan — find ANY visible element near the input
               whose text matches what we typed (catches custom dropdowns)

    Returns True if a suggestion was clicked, False if no suggestions appeared.
    """
    await human_click(page, selector)
    await random_delay(0.2, 0.4)

    # Clear existing value
    element = await page.query_selector(selector)
    if element:
        await element.click(click_count=3)
        await page.keyboard.press("Backspace")
        await random_delay(0.1, 0.2)

    # Type the value
    await human_type(page, selector, value)

    # Wait for autocomplete suggestions to appear
    await asyncio.sleep(pause)

    # Phase 1: Known selector patterns
    suggestion_selectors = [
        "[role='listbox'] [role='option']",
        "[role='listbox'] li",
        ".autocomplete-dropdown li",
        ".suggestions li",
        ".dropdown-menu li",
        ".pac-item",  # Google Places
        "[class*='suggestion']",
        "[class*='dropdown'] [class*='item']",
        # React-select patterns
        "[class*='menu'] [class*='option']",
        "[id*='listbox'] [id*='option']",
    ]

    for sel in suggestion_selectors:
        clicked = await _try_click_suggestion(page, sel, value)
        if clicked:
            return True

    # Phase 2: Generic fallback — find ANY visible element whose text matches
    # what we typed. This catches custom dropdowns that don't use standard
    # ARIA roles or class naming. Uses page.evaluate to scan the DOM.
    clicked = await _generic_autocomplete_click(page, selector, value)
    if clicked:
        return True

    # Phase 3: Keyboard fallback — ArrowDown + Enter selects first suggestion
    # Works on React portals, shadow DOM, and custom dropdowns with no selectors
    try:
        old_val = await page.input_value(selector)
        await page.keyboard.press("ArrowDown")
        await asyncio.sleep(0.3)
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.5)
        new_val = await page.input_value(selector)
        if new_val != old_val and len(new_val) > len(old_val):
            return True
    except Exception:
        pass

    return False


# Punctuation stripped for tier-0 / tier-1 normalization.
_PUNCT_RE = re.compile(r"[.,;:!?()]")
_WS_RE = re.compile(r"\s+")


def _normalize_for_match(text: str) -> str:
    """Lower-case, strip the punctuation set ``.,;:!?()`` and collapse whitespace.

    Used for tier-0 exact compare and tier-1 starts-with compare.
    """
    if not text:
        return ""
    t = text.lower().strip()
    t = _PUNCT_RE.sub(" ", t)
    t = _WS_RE.sub(" ", t).strip()
    return t


def _match_tier(typed: str, option: str) -> tuple:
    """Classify how well ``option`` matches ``typed``.

    Returns ``(tier, secondary_score)`` where ``tier`` is one of:

    - **0** = exact (case-insensitive + trimmed + punctuation stripped from both
      before compare — stripped chars are ``.,;:!?()`` and whitespace is
      collapsed). Example: ``"LinkedIn"`` vs ``"Linkedin.com"`` — after
      normalization becomes ``"linkedin"`` vs ``"linkedin com"`` which are
      NOT equal → falls through to tier 1.
    - **1** = starts-with (normalized typed is a prefix of normalized option).
    - **2** = whole-word containment (typed appears as a complete word
      boundary inside option, regex ``\\b{escape(typed)}\\b``, case-insensitive).
    - **3** = substring (typed in option OR option in typed) — only if tier 2
      did not match.
    - **4** = word-overlap (legacy "City, ST" vs "City, ST, USA" pattern — overlap / total
      yields the secondary_score scaled by 0.90).
    - **5** = no match.

    ``secondary_score`` is used for tie-breaking inside the same tier. For
    tier 0/1/2/3 it is a length-ratio in ``[0, 1]`` — closer to 1.0 means
    typed and option are similar lengths (preferred). For tier 4 it is the
    overlap fraction × 0.90 already mapped to the 0.0-0.90 range that the
    legacy float wrapper expects. For tier 5 it is 0.0.
    """
    if not typed or not option:
        return (5, 0.0)

    n_typed = _normalize_for_match(typed)
    n_option = _normalize_for_match(option)
    if not n_typed or not n_option:
        return (5, 0.0)

    # Length-ratio: shorter denominator divided by longer → in [0, 1].
    if len(n_typed) and len(n_option):
        length_ratio = min(len(n_typed), len(n_option)) / max(len(n_typed), len(n_option))
    else:
        length_ratio = 0.0

    # Tier 0 — exact equality after normalization.
    if n_typed == n_option:
        return (0, length_ratio)

    # Tier 1 — typed is a prefix of option (normalized).
    if n_option.startswith(n_typed):
        return (1, length_ratio)

    # Tier 2 — whole-word containment. Use the original lower-cased strings
    # (with punctuation collapsed to spaces so word boundaries align with
    # human reading); regex \b handles boundaries.
    t_lower = typed.lower().strip()
    o_lower = option.lower().strip()
    try:
        if re.search(r"\b" + re.escape(t_lower) + r"\b", o_lower):
            return (2, length_ratio)
    except re.error:
        pass

    # Tier 3 — plain substring either direction. Guarded by tier-2 above.
    if t_lower in o_lower or o_lower in t_lower:
        return (3, length_ratio)

    # Tier 4 — legacy word-overlap ("City, ST" vs "City, ST, USA").
    t_words = set(t_lower.replace(",", " ").split())
    s_words = set(o_lower.replace(",", " ").split())
    if t_words and s_words:
        overlap = len(t_words & s_words)
        if overlap > 0:
            total = max(len(t_words), len(s_words))
            secondary = (overlap / total) * 0.90
            return (4, secondary)

    return (5, 0.0)


# Tier → confidence float mapping for the legacy `_text_confidence` wrapper.
# Tier 4 uses the secondary_score directly (already 0.0-0.90).
_TIER_TO_CONFIDENCE = {
    0: 1.0,
    1: 0.92,
    2: 0.85,
    3: 0.75,
    5: 0.0,
}


def _text_confidence(typed: str, suggestion: str) -> float:
    """Score how well a suggestion matches what was typed (0.0 - 1.0).

    Thin wrapper over :func:`_match_tier` — signature preserved so existing
    callers in :func:`_try_click_suggestion` and
    :func:`_generic_autocomplete_click` keep working unchanged.

    Examples:
      typed="Springfield, IL"  suggestion="Springfield, IL, USA"  → 0.92 (tier 1)
      typed="Springfield, IL"  suggestion="Springfield, MO, USA"  → ~0.60 (tier 4)
      typed="San Fran"         suggestion="San Francisco, CA"     → 0.92 (tier 1)
      typed="Illinois"         suggestion="FL"                    → 0.0   (tier 5)
    """
    tier, secondary = _match_tier(typed, suggestion)
    if tier == 4:
        return secondary
    return _TIER_TO_CONFIDENCE.get(tier, 0.0)


# Minimum confidence to auto-click a dropdown suggestion
AUTOCOMPLETE_CONFIDENCE_THRESHOLD = 0.70


async def _try_click_suggestion(page, sel: str, value: str) -> bool:
    """Try clicking a matching suggestion from a specific selector.

    Uses confidence scoring — only clicks if match is >= 70%.
    """
    try:
        options = await page.query_selector_all(sel)
        visible = [o for o in options if await o.is_visible()]
        if not visible:
            return False

        # Score all visible options
        scored = []
        for option in visible:
            text = (await option.inner_text()).strip()
            conf = _text_confidence(value, text)
            scored.append((conf, text, option))

        # Sort by confidence descending
        scored.sort(key=lambda x: -x[0])

        # Click the best match if it meets the threshold
        if scored and scored[0][0] >= AUTOCOMPLETE_CONFIDENCE_THRESHOLD:
            conf, text, option = scored[0]
            box = await option.bounding_box()
            if box:
                await human_mouse_move(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                await random_delay(0.1, 0.3)
            await option.click()
            await random_delay(0.3, 0.6)
            return True
    except Exception:
        pass
    return False


async def _generic_autocomplete_click(page, input_selector: str, value: str) -> bool:
    """Generic fallback: find any visible element near the input with matching text.

    Works by:
    1. Getting the input's bounding box
    2. Finding all visible elements positioned below the input (within 300px)
    3. Checking if any of them contain text matching what we typed
    4. Clicking the best match

    This catches custom dropdowns with no standard ARIA roles or class names.
    """
    try:
        # Get the input's position
        input_el = await page.query_selector(input_selector)
        if not input_el:
            return False
        input_box = await input_el.bounding_box()
        if not input_box:
            return False

        # Search for matching text elements near the input via JS
        value_lower = value.lower()
        candidates = await page.evaluate("""(args) => {
            const inputBox = args.inputBox;
            const searchText = args.searchText;
            const results = [];

            // Get all visible elements with text content
            const walker = document.createTreeWalker(
                document.body, NodeFilter.SHOW_ELEMENT, {
                    acceptNode: function(node) {
                        // Skip hidden, script, style
                        if (node.offsetParent === null && node.tagName !== 'BODY') return NodeFilter.FILTER_REJECT;
                        if (['SCRIPT','STYLE','INPUT','TEXTAREA','SELECT','SVG','IMG'].includes(node.tagName)) return NodeFilter.FILTER_REJECT;
                        return NodeFilter.FILTER_ACCEPT;
                    }
                }
            );

            let node;
            while (node = walker.nextNode()) {
                const text = (node.textContent || '').trim();
                if (!text || text.length > 200 || text.length < 3) continue;

                // Check if text matches what we typed
                if (!text.toLowerCase().includes(searchText) && !searchText.includes(text.toLowerCase())) continue;

                // Check position — must be below or overlapping the input
                const rect = node.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) continue;
                // Within 300px below the input, and horizontally overlapping
                const verticalOk = rect.top >= inputBox.y - 10 && rect.top <= inputBox.y + inputBox.height + 300;
                const horizontalOk = rect.left < inputBox.x + inputBox.width + 50 && rect.right > inputBox.x - 50;
                if (!verticalOk || !horizontalOk) continue;

                // Skip if it IS the input itself
                if (node === document.querySelector(args.inputSelector)) continue;

                // Score: exact match > contains > partial
                let score = 0;
                if (text.toLowerCase() === searchText) score = 100;
                else if (text.toLowerCase().includes(searchText)) score = 80;
                else if (searchText.includes(text.toLowerCase())) score = 60;

                // Prefer elements closer to the input
                const distance = rect.top - (inputBox.y + inputBox.height);
                score -= Math.max(0, distance) * 0.1;

                // Prefer smaller/more specific elements (not giant containers)
                if (rect.height < 60) score += 10;

                results.push({
                    text: text.substring(0, 100),
                    x: rect.x + rect.width / 2,
                    y: rect.y + rect.height / 2,
                    width: rect.width,
                    height: rect.height,
                    score: score,
                });
            }

            // Sort by score descending
            results.sort((a, b) => b.score - a.score);
            return results.slice(0, 5);
        }""", {
            "inputBox": {"x": input_box["x"], "y": input_box["y"],
                         "width": input_box["width"], "height": input_box["height"]},
            "searchText": value_lower,
            "inputSelector": input_selector,
        })

        if not candidates:
            return False

        # Re-score with confidence system
        best = candidates[0]
        conf = _text_confidence(value, best["text"])
        if conf < AUTOCOMPLETE_CONFIDENCE_THRESHOLD:
            return False

        await human_mouse_move(page, best["x"], best["y"])
        await random_delay(0.1, 0.3)
        await page.mouse.click(best["x"], best["y"])
        await random_delay(0.3, 0.6)
        return True

    except Exception:
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Phase-1 dropdown hardening primitives — see plan
# `.claude/plans/plan-out-the-best-concurrent-hartmanis.md`
# for the failure modes these are solving.
# ─────────────────────────────────────────────────────────────────────────────


async def _open_dropdown(root, anchor_handle) -> dict:
    """Open a dropdown trigger using a click → keyboard → JS-mousedown cascade.

    ``root`` is the page or frame_locator the anchor lives in. ``anchor_handle``
    is the resolved element (Locator or ElementHandle) for the trigger.

    Returns:
        ``{"opened": bool, "opener_via": "click" | "mousedown" |
        "keyboard_arrow" | "already_open", "listbox_selector": str | None}``

    Confirms open by checking ``aria-expanded=true`` on the anchor OR the
    presence of a ``[role=listbox]`` whose id is referenced by the anchor's
    ``aria-controls``/``aria-owns``.
    """
    async def _confirm_open() -> tuple:
        # Returns (opened: bool, listbox_selector: str | None).
        try:
            info = await anchor_handle.evaluate(
                """el => {
                    const r = { expanded: el.getAttribute('aria-expanded'),
                                controls: el.getAttribute('aria-controls') || el.getAttribute('aria-owns') };
                    return r;
                }"""
            )
        except Exception:
            info = {}
        expanded = (info.get("expanded") or "").lower() == "true"
        controls = info.get("controls") or ""
        listbox_sel = None
        if controls:
            # aria-controls may list multiple IDs; pick the first that exists.
            for cid in controls.split():
                sel = f"#{cid}"
                try:
                    found = await root.query_selector(sel) if hasattr(root, "query_selector") else None
                    if found is None and hasattr(root, "locator"):
                        # frame_locator path
                        loc = root.locator(sel)
                        if await loc.count() > 0:
                            listbox_sel = sel
                            break
                    elif found is not None:
                        listbox_sel = sel
                        break
                except Exception:
                    continue
        if not listbox_sel:
            # Ambient listbox check
            try:
                if hasattr(root, "query_selector"):
                    lb = await root.query_selector("[role=listbox]")
                    if lb is not None:
                        listbox_sel = "[role=listbox]"
                elif hasattr(root, "locator"):
                    loc = root.locator("[role=listbox]")
                    if await loc.count() > 0:
                        listbox_sel = "[role=listbox]"
            except Exception:
                pass
        # Phase 4: Google Places signal — `.pac-container` is appended to <body>
        # when Maps autocomplete is active. The input has no aria-expanded and
        # the container has no [role=listbox]; the only signal is the container
        # rendering with display: block. Without this branch _open_dropdown
        # would never confirm a Places dropdown and enumeration would never run.
        pac_visible = False
        if not listbox_sel:
            try:
                pac_visible = await anchor_handle.evaluate(
                    """() => {
                        const conts = document.querySelectorAll('.pac-container');
                        for (const pc of conts) {
                            try {
                                const cs = window.getComputedStyle(pc);
                                if (cs.display !== 'none' && cs.visibility !== 'hidden'
                                    && pc.querySelector('.pac-item')) {
                                    return true;
                                }
                            } catch (e) {}
                        }
                        return false;
                    }"""
                )
            except Exception:
                pac_visible = False
            if pac_visible:
                listbox_sel = ".pac-container"
        return (expanded or listbox_sel is not None, listbox_sel)

    # Pre-check: already open?
    opened, listbox_sel = await _confirm_open()
    if opened:
        return {"opened": True, "opener_via": "already_open", "listbox_selector": listbox_sel}

    # Strategy A — click the anchor.
    try:
        await anchor_handle.click(timeout=2000)
        await asyncio.sleep(0.15)
        opened, listbox_sel = await _confirm_open()
        if opened:
            return {"opened": True, "opener_via": "click", "listbox_selector": listbox_sel}
    except Exception:
        pass

    # Strategy B — focus + ArrowDown (combobox pattern).
    try:
        await anchor_handle.focus()
        # If it's an input with aria-expanded=false, ArrowDown commonly opens.
        # We dispatch on the element itself rather than page.keyboard so it
        # also works inside iframes / shadow roots transparently.
        await anchor_handle.press("ArrowDown")
        await asyncio.sleep(0.15)
        opened, listbox_sel = await _confirm_open()
        if opened:
            return {"opened": True, "opener_via": "keyboard_arrow", "listbox_selector": listbox_sel}
    except Exception:
        pass

    # Strategy C — synthetic mousedown + click via JS (handles react-select).
    try:
        await anchor_handle.evaluate(
            """el => {
                const opts = { bubbles: true, cancelable: true, view: window, button: 0 };
                el.dispatchEvent(new MouseEvent('mousedown', opts));
                el.dispatchEvent(new MouseEvent('mouseup', opts));
                el.dispatchEvent(new MouseEvent('click', opts));
            }"""
        )
        await asyncio.sleep(0.15)
        opened, listbox_sel = await _confirm_open()
        if opened:
            return {"opened": True, "opener_via": "mousedown", "listbox_selector": listbox_sel}
    except Exception:
        pass

    return {"opened": False, "opener_via": "click", "listbox_selector": None}


async def _enumerate_dropdown_options(root, anchor_handle, max_options: int = 200) -> list:
    """Enumerate the visible-or-virtualized options of an open dropdown.

    Walks (in order, deduplicated by element identity):

    1. ``aria-controls`` / ``aria-owns`` referent of the anchor
    2. Page-level ``[role=listbox]``
    3. ``.pac-container`` (Google Places)
    4. ``.cx-select-dropdown`` (Oracle Recruiting Cloud)
    5. If the anchor is inside a shadow root, also walks
       ``host.shadowRoot.querySelectorAll`` of the same selectors.

    **Does NOT filter by** ``is_visible()`` — virtualization is the whole
    reason this primitive exists. ``in_viewport`` is annotation only.

    Each option dict has:
    ``{text, value, in_viewport, bbox, dom_path_hash}``

    ``value`` resolution: ``dataset.value`` → ``getAttribute('data-value')`` →
    ``aria-posinset`` → text fallback.
    """
    try:
        result = await anchor_handle.evaluate(
            """(anchor, args) => {
                const maxOptions = args.maxOptions;
                const out = [];
                const seen = new Set();

                function getRoot(node) {
                    // Walk up to the document or shadow root the node belongs to.
                    let n = node;
                    while (n.parentNode) n = n.parentNode;
                    return n; // Document or ShadowRoot
                }

                function inViewport(rect) {
                    return rect.bottom > 0 && rect.right > 0
                        && rect.top < (window.innerHeight || 0)
                        && rect.left < (window.innerWidth || 0);
                }

                function pathHash(el) {
                    // Cheap, deterministic id for de-dup: tag + position chain.
                    const parts = [];
                    let n = el;
                    while (n && n.nodeType === 1 && parts.length < 8) {
                        let p = n.parentNode;
                        if (!p) { parts.push(n.tagName); break; }
                        const idx = Array.from(p.children).indexOf(n);
                        parts.push(n.tagName + ':' + idx);
                        n = p;
                    }
                    return parts.join('>');
                }

                function pushOption(el, sourceTag) {
                    if (seen.has(el)) return;
                    seen.add(el);
                    if (out.length >= maxOptions) return;
                    const rect = el.getBoundingClientRect();
                    let value = '';
                    try {
                        value = (el.dataset && el.dataset.value)
                            || el.getAttribute('data-value')
                            || el.getAttribute('aria-posinset')
                            || '';
                    } catch (e) { value = ''; }
                    const text = ((el.innerText || el.textContent) || '').trim().slice(0, 250);
                    if (!value) value = text;
                    out.push({
                        text: text,
                        value: value,
                        in_viewport: inViewport(rect),
                        bbox: { x: rect.x, y: rect.y, width: rect.width, height: rect.height },
                        dom_path_hash: pathHash(el),
                        source: sourceTag,
                    });
                }

                function walkContainer(container, sourceTag) {
                    if (!container) return;
                    // 1. role=option children
                    const opts = container.querySelectorAll('[role=option]');
                    opts.forEach(o => pushOption(o, sourceTag));
                    // 2. .pac-item (Google Places)
                    container.querySelectorAll('.pac-item').forEach(o => pushOption(o, sourceTag + ':pac'));
                    // 3. li, .item, [class*="option"] common fallbacks
                    container.querySelectorAll('li, [class*="option"], [class*="Option"], [class*="item"]')
                        .forEach(o => {
                            // Avoid grabbing wrapper li that contains nested elements with their own pushOption
                            if (o.querySelector('li, [role=option]')) return;
                            pushOption(o, sourceTag + ':fallback');
                        });
                }

                // --- 1. aria-controls / aria-owns referent
                const controlsId = (anchor.getAttribute('aria-controls') || anchor.getAttribute('aria-owns') || '').split(/\\s+/).filter(Boolean);
                const docRoot = getRoot(anchor);
                controlsId.forEach(cid => {
                    let referent = null;
                    try { referent = docRoot.getElementById ? docRoot.getElementById(cid) : null; } catch (e) {}
                    if (!referent) { try { referent = document.getElementById(cid); } catch (e) {} }
                    if (referent) walkContainer(referent, 'aria-controls');
                });

                // --- 2. Page-level [role=listbox] (closest open one)
                document.querySelectorAll('[role=listbox]').forEach(lb => walkContainer(lb, 'role=listbox'));

                // --- 3. Google Places (.pac-container is appended to <body> by
                // Maps JS, NOT a descendant of the input. One container per
                // input — only those with computed display !== 'none' are the
                // currently-open suggestion list. Filter accordingly so stale
                // containers from earlier inputs don't pollute enumeration.
                document.querySelectorAll('.pac-container').forEach(pc => {
                    try {
                        const cs = window.getComputedStyle(pc);
                        if (cs.display === 'none' || cs.visibility === 'hidden') return;
                    } catch (e) { /* if getComputedStyle fails, fall through and include */ }
                    walkContainer(pc, 'pac-container');
                });

                // --- 4. Oracle Recruiting Cloud
                document.querySelectorAll('.cx-select-dropdown, [class*="cx-select"]').forEach(c => walkContainer(c, 'oracle-cx'));

                // --- 5. Shadow-root walk: if anchor's root node is a ShadowRoot, also walk it.
                if (docRoot && docRoot.host) {
                    try {
                        docRoot.querySelectorAll && docRoot.querySelectorAll('[role=listbox], .pac-container, .cx-select-dropdown')
                            .forEach(c => walkContainer(c, 'shadow'));
                    } catch (e) {}
                }

                return out;
            }""",
            {"maxOptions": max_options},
        )
        if not isinstance(result, list):
            return []
        return result
    except Exception:
        return []


async def _scroll_listbox_for_option(
    root, anchor_handle, predicate_js: str, max_iterations: int = 8
) -> dict:
    """Scroll a virtualized listbox until ``predicate_js`` matches an option.

    ``predicate_js`` must be a stringified JS arrow function taking an option
    record (``{text, value, in_viewport, bbox, dom_path_hash}``) and returning
    truthy on match. Example:
    ``"(opt) => opt.text.toLowerCase() === 'texas'"``.

    Scroll container = the listbox itself if it scrolls, otherwise the closest
    ancestor with ``overflow-y: auto | scroll``. Each iteration advances by
    ``clientHeight * 0.8`` and waits 150ms before re-enumerating.

    Returns the matched option dict (with extra ``matched_via`` annotation),
    or ``None`` if the predicate never matched within ``max_iterations``.
    """
    # Find the scroll container handle (JS-side returns a stable selector path
    # we use to call scrollTop; if we can't get one, we return None).
    try:
        container_info = await anchor_handle.evaluate(
            """(anchor) => {
                const controlsId = (anchor.getAttribute('aria-controls') || anchor.getAttribute('aria-owns') || '').split(/\\s+/)[0];
                let lb = controlsId ? document.getElementById(controlsId) : null;
                if (!lb) lb = document.querySelector('[role=listbox]');
                if (!lb) return null;
                // Find scroll container: lb itself if scrollable else closest scrollable ancestor.
                function isScrollable(el) {
                    if (!el) return false;
                    const cs = getComputedStyle(el);
                    const oy = cs.overflowY;
                    return (oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight + 2;
                }
                let sc = lb;
                while (sc && !isScrollable(sc)) sc = sc.parentElement;
                if (!sc) sc = lb;
                // Tag with a one-shot data attribute so subsequent calls can find it.
                if (!sc.dataset.__sbScrollTag) {
                    sc.dataset.__sbScrollTag = 'sb_' + Math.random().toString(36).slice(2);
                }
                return {
                    tag: sc.dataset.__sbScrollTag,
                    clientHeight: sc.clientHeight,
                    scrollHeight: sc.scrollHeight,
                };
            }"""
        )
    except Exception:
        return None

    if not container_info:
        return None

    tag = container_info.get("tag")
    if not tag:
        return None

    iterations = 0
    last_scroll_top = -1
    while iterations < max_iterations:
        # Re-enumerate from scratch — virtualized lists swap children on scroll.
        options = await _enumerate_dropdown_options(root, anchor_handle, max_options=200)
        for opt in options:
            try:
                # Evaluate predicate in-page over a JSON-shaped option.
                hit = await anchor_handle.evaluate(
                    f"(_el, args) => ({predicate_js})(args.opt)",
                    {"opt": opt},
                )
                if hit:
                    opt = dict(opt)
                    opt["matched_via"] = "scroll_then_exact"
                    return opt
            except Exception:
                continue

        # Advance the scroll container.
        try:
            scroll_state = await anchor_handle.evaluate(
                """(anchor, args) => {
                    const sc = document.querySelector(`[data-__sb-scroll-tag="${args.tag}"]`)
                        || (function(){
                            // Browsers normalize dataset to data-* with dashes between camelCase boundaries.
                            return document.querySelector(`[data-sb-scroll-tag-_="${args.tag}"]`);
                        })()
                        || document.querySelector(`[data-__sbScrollTag="${args.tag}"]`);
                    // Robust fallback: find any element whose dataset has our tag.
                    if (!sc) {
                        const all = document.querySelectorAll('*');
                        for (const el of all) {
                            if (el.dataset && el.dataset.__sbScrollTag === args.tag) {
                                return _advance(el);
                            }
                        }
                        return null;
                    }
                    return _advance(sc);

                    function _advance(el) {
                        const step = Math.max(40, Math.floor(el.clientHeight * 0.8));
                        const before = el.scrollTop;
                        el.scrollTop = before + step;
                        return { before: before, after: el.scrollTop, max: el.scrollHeight - el.clientHeight };
                    }
                }""",
                {"tag": tag},
            )
        except Exception:
            scroll_state = None

        if not scroll_state:
            return None

        after = scroll_state.get("after", -1)
        if after == last_scroll_top:
            # Reached the bottom — nothing more to surface.
            return None
        last_scroll_top = after
        await asyncio.sleep(0.15)
        iterations += 1

    return None


async def _verify_dropdown_persisted(
    root, anchor_selector: str, expected_text: str, wait_ms: int = 800
) -> dict:
    """SASC verification that a chosen value actually stuck.

    Reads the field value at ``t=0``, ``t=wait_ms/2``, and ``t=wait_ms``.
    Also snapshots all input/select values inside the closest grouping
    container (``fieldset, [role=group], .section, [class*="section"],
    [class*="form-block"]``) and reports any that went from non-empty to
    empty during the settle window — these are cascade-wipe siblings.

    Returns:
        ``{"persisted": bool, "immediate_value": str, "settled_value": str,
        "cleared_during_settle": bool, "wiped_siblings": list[str]}``
    """
    # Reusable JS that reads the anchor's value + the section-sibling values.
    snapshot_js = """(args) => {
        const sel = args.selector;
        const anchor = sel ? document.querySelector(sel) : null;
        function getVal(el) {
            if (!el) return '';
            if ('value' in el && el.tagName !== 'BUTTON') {
                const v = el.value;
                if (v != null && v !== '') return String(v).trim();
            }
            return (el.textContent || '').trim();
        }
        const myValue = getVal(anchor);
        // Find the closest grouping container.
        let group = null;
        if (anchor) {
            group = anchor.closest('fieldset, [role=group], .section, [class*="section"], [class*="form-block"]');
        }
        const siblings = [];
        if (group) {
            const inputs = group.querySelectorAll('input, select, textarea, [role=combobox]');
            inputs.forEach(el => {
                if (el === anchor) return;
                // Compute a usable selector: prefer id, else name.
                let s = '';
                if (el.id) s = '#' + el.id;
                else if (el.name) s = `${el.tagName.toLowerCase()}[name="${el.name}"]`;
                else s = el.tagName.toLowerCase();
                siblings.push({ selector: s, value: getVal(el) });
            });
        }
        return { my_value: myValue, siblings: siblings };
    }"""

    async def _snap():
        try:
            if hasattr(root, "evaluate"):
                return await root.evaluate(snapshot_js, {"selector": anchor_selector})
            elif hasattr(root, "locator"):
                # frame_locator route — evaluate via any locator that lives in the frame
                return await root.locator("body").evaluate(snapshot_js, {"selector": anchor_selector})
        except Exception:
            return {"my_value": "", "siblings": []}
        return {"my_value": "", "siblings": []}

    t0 = await _snap()
    half = max(0.0, wait_ms / 2000.0)
    full = max(0.0, wait_ms / 1000.0)
    await asyncio.sleep(half)
    t_mid = await _snap()
    await asyncio.sleep(full - half)
    t_end = await _snap()

    immediate_value = (t0.get("my_value") or "")
    settled_value = (t_end.get("my_value") or "")
    cleared_during_settle = bool(immediate_value) and (
        not settled_value or not (t_mid.get("my_value") or "")
    )

    # Sibling cascade detection — non-empty at t0 → empty at t_end.
    sib0 = {s["selector"]: s["value"] for s in (t0.get("siblings") or [])}
    sib_end = {s["selector"]: s["value"] for s in (t_end.get("siblings") or [])}
    wiped_siblings = []
    for sel, v0 in sib0.items():
        v1 = sib_end.get(sel, "")
        if v0 and not v1:
            wiped_siblings.append(sel)

    # Persisted = settled non-empty AND contains expected_text (case-insensitive)
    exp_l = (expected_text or "").lower().strip()
    settled_l = settled_value.lower().strip()
    if exp_l:
        persisted = bool(settled_l) and (exp_l in settled_l or settled_l in exp_l)
    else:
        persisted = bool(settled_l)

    return {
        "persisted": persisted,
        "immediate_value": immediate_value,
        "settled_value": settled_value,
        "cleared_during_settle": cleared_during_settle,
        "wiped_siblings": wiped_siblings,
    }


async def _pick_option_by_tier(options: list, typed: str, match_mode: str) -> dict:
    """Choose an option from the enumerated list using the tier ladder.

    ``match_mode``:

    - ``"exact"``    → only tier 0 acceptable. Unique tier 0 = chosen.
    - ``"starts_with"`` → tiers 0-1 acceptable. Unique tier 0 wins; else
      unique tier 1.
    - ``"substring"`` → tiers 0-3 acceptable. Lowest-tier-unique wins.
    - ``"auto"``     → tier 0 unique → pick; else tier 1 unique → pick; else
      tier 2 or 3 unique AND ``len(typed) >= 4`` → pick; else ambiguous.
      Tier 4 NEVER auto-picks (returned as ambiguous if it's the only signal).

    Tie-break inside the same tier: prefer the option with ``secondary_score``
    closest to 1.0 (i.e. the most length-matched candidate). If still tied,
    treat as ambiguous and return all tied candidates.

    Returns:
        ``{"chosen": opt | None,
           "ambiguous": list[opt],
           "all_scored": list[tuple]}``
        where each ``all_scored`` tuple is ``(tier, secondary, opt)``.
    """
    all_scored = []
    for opt in options:
        text = (opt.get("text") or "").strip()
        if not text:
            continue
        tier, secondary = _match_tier(typed, text)
        all_scored.append((tier, secondary, opt))

    # Group by tier.
    by_tier = {}
    for tier, secondary, opt in all_scored:
        by_tier.setdefault(tier, []).append((secondary, opt))

    def _pick_unique(candidates: list) -> tuple:
        """Return (chosen | None, ambiguous_list)."""
        if not candidates:
            return (None, [])
        if len(candidates) == 1:
            return (candidates[0][1], [])
        # Multiple at same tier — prefer highest secondary (closest length).
        candidates_sorted = sorted(candidates, key=lambda c: -c[0])
        top_score = candidates_sorted[0][0]
        top = [c for c in candidates_sorted if abs(c[0] - top_score) < 1e-9]
        if len(top) == 1:
            return (top[0][1], [])
        # Still tied — ambiguous.
        return (None, [c[1] for c in top])

    chosen = None
    ambiguous = []

    if match_mode == "exact":
        chosen, ambiguous = _pick_unique(by_tier.get(0, []))
    elif match_mode == "starts_with":
        chosen, ambiguous = _pick_unique(by_tier.get(0, []))
        if not chosen and not ambiguous:
            chosen, ambiguous = _pick_unique(by_tier.get(1, []))
    elif match_mode == "substring":
        for t in (0, 1, 2, 3):
            chosen, ambiguous = _pick_unique(by_tier.get(t, []))
            if chosen or ambiguous:
                break
    else:  # auto
        # Tier 0
        chosen, ambiguous = _pick_unique(by_tier.get(0, []))
        if not chosen and not ambiguous:
            # Tier 1
            chosen, ambiguous = _pick_unique(by_tier.get(1, []))
        if not chosen and not ambiguous and len(typed) >= 4:
            # Tier 2
            chosen, ambiguous = _pick_unique(by_tier.get(2, []))
            if not chosen and not ambiguous:
                # Tier 3
                chosen, ambiguous = _pick_unique(by_tier.get(3, []))
        # Tier 4 never auto-picks — but surface as ambiguous if it's all we have.
        if not chosen and not ambiguous and 4 in by_tier and by_tier[4]:
            ambiguous = [c[1] for c in by_tier[4]]

    return {
        "chosen": chosen,
        "ambiguous": ambiguous,
        "all_scored": all_scored,
    }


async def _handle_native_select(
    page,
    root,
    anchor_handle,
    anchor_selector: str,
    value: str,
    match_mode: str = "auto",
    enumerate_only: bool = False,
    verify_after_ms: int = 800,
    max_options: int = 200,
) -> dict:
    """Native ``<select>`` short-circuit for ``pick_from_dropdown_internal``.

    Phase 5 fix for the 2026-05-21 Foxconn FII JazzHR failure: ``_open_dropdown``
    confirms only via ``aria-expanded`` / ``[role=listbox]`` / ``.pac-container``,
    none of which apply to OS-rendered native ``<select>`` popups (Chromium
    renders these OUTSIDE the DOM, invisible to CDP).

    However, ``<option>`` children ALWAYS live in the DOM, and Playwright's
    ``selectOption()`` underneath is just ``el.value = X; dispatchEvent('change')``.
    So we enumerate options directly from the DOM, tier-pick on top, then run a
    3-strategy cascade (human_select_option → playwright select_option →
    JS native setter) to make the change stick.

    Mirrors ``pick_from_dropdown_internal``'s 13-key return contract exactly.
    ``opener_via`` is always ``"native_select"`` for this branch (a new value
    in the enum — non-breaking add per Phase 5 plan).

    Note: ``anchor_handle`` is duck-typed (ElementHandle | Locator); we only
    use ``.evaluate(...)`` which works on both.
    """
    out = {
        "filled": False,
        "persisted": False,
        "matched_via": "none",
        "chosen_text": "",
        "chosen_value": "",
        "final_value": "",
        "opener_via": "native_select",
        "all_options": [],
        "ambiguous_matches": [],
        "wiped_siblings": [],
        "cleared_during_settle": False,
        "error": None,
    }

    # 1. Enumerate all <option> children directly from the DOM.
    enum_js = """(el, max) => {
        if (!el || el.tagName !== 'SELECT') return null;
        const opts = [];
        const total = Math.min(el.options.length, max);
        for (let i = 0; i < total; i++) {
            const o = el.options[i];
            const t = ((o.text || o.label || '') + '').trim();
            if (!t && !o.value) continue;
            opts.push({
                text: t,
                value: o.value || '',
                in_viewport: true,
                bbox: null,
                dom_path_hash: 'opt-' + i,
                source: 'native_select',
                disabled: !!o.disabled,
            });
        }
        return opts;
    }"""
    try:
        options = await anchor_handle.evaluate(enum_js, max_options)
    except Exception as e:
        out["error"] = f"native_enumerate_exception: {e}"
        return out

    if options is None:
        # Safety guard tripped — element is not actually a <select>.
        out["error"] = "not_a_select_after_detection"
        return out

    out["all_options"] = options

    # 2. Early return on enumerate_only — keep disabled options visible so the
    #    caller can see the full picture.
    if enumerate_only:
        return out

    # 3. Filter disabled options before tier-pick (but keep them in all_options
    #    for transparency — the caller may want to know they exist).
    picker_options = [o for o in options if not o.get("disabled")]
    if not picker_options:
        out["error"] = "no_enabled_options"
        return out

    # 4. Tier-pick.
    pick = await _pick_option_by_tier(picker_options, value, match_mode)
    chosen = pick.get("chosen")
    ambiguous = pick.get("ambiguous") or []

    if chosen is None:
        out["ambiguous_matches"] = [str((a.get("text") or "")) for a in ambiguous]
        out["error"] = "ambiguous_match" if ambiguous else "no_match"
        return out

    chosen_text = (chosen.get("text") or "").strip()
    chosen_value = (chosen.get("value") or "").strip()
    out["chosen_text"] = chosen_text
    out["chosen_value"] = chosen_value

    # 5. Derive matched_via from the chosen option's tier in all_scored. The
    #    first element of all_scored corresponds to the first option in
    #    picker_options; we need to find the entry that matches `chosen` to
    #    read its tier.
    chosen_tier = None
    for tier, _sec, opt in (pick.get("all_scored") or []):
        if opt is chosen:
            chosen_tier = tier
            break
    if chosen_tier is None:
        # Fallback: recompute against chosen_text directly.
        chosen_tier, _ = _match_tier(value, chosen_text)
    tier_to_matched_via = {0: "exact", 1: "starts_with", 2: "substring", 3: "substring"}
    out["matched_via"] = tier_to_matched_via.get(chosen_tier, "substring")
    # Note: tier 4 won't auto-pick under any match_mode in _pick_option_by_tier,
    # so we don't expect to see it here. If we do, the substring mapping is the
    # safest fallback (caller learns SOMETHING matched, just not exactly).

    # 6. 3-strategy selection cascade. Track which strategy worked internally
    #    (NOT exposed via the contract — opener_via stays "native_select").
    via = None
    target_value = chosen_value or chosen_text

    # Strategy A: human_select_option (click + Playwright select — most realistic)
    try:
        await human_select_option(page, anchor_selector, target_value)
        try:
            cur = await anchor_handle.evaluate("el => el.value")
        except Exception:
            cur = None
        if cur is not None and (cur == chosen_value or cur == chosen_text):
            via = "human_select_option"
    except Exception:
        pass

    # Strategy B: Playwright select_option — try by value, then by label
    if via is None:
        try:
            await page.locator(anchor_selector).select_option(value=chosen_value, timeout=5000)
            try:
                cur = await anchor_handle.evaluate("el => el.value")
            except Exception:
                cur = None
            if cur == chosen_value:
                via = "playwright_select_value"
        except Exception:
            pass
    if via is None:
        try:
            await page.locator(anchor_selector).select_option(label=chosen_text, timeout=5000)
            try:
                cur = await anchor_handle.evaluate("el => el.value")
            except Exception:
                cur = None
            if cur:  # any non-empty value = label match took effect
                via = "playwright_select_label"
        except Exception:
            pass

    # Strategy C: JS native setter (most stubborn — bypasses overlays/handlers)
    if via is None:
        try:
            js = """([sel, val, txt]) => {
                const el = document.querySelector(sel);
                if (!el || el.tagName !== 'SELECT') return false;
                for (const opt of el.options) {
                    if (opt.value === val || opt.text.trim().toLowerCase() === txt.toLowerCase()) {
                        el.value = opt.value;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                        return true;
                    }
                }
                return false;
            }"""
            ok = await page.evaluate(js, [anchor_selector, chosen_value, chosen_text])
            if ok:
                try:
                    cur = await anchor_handle.evaluate("el => el.value")
                except Exception:
                    cur = None
                if cur:
                    via = "js_native_setter"
        except Exception:
            pass

    if via is None:
        out["error"] = "all_select_strategies_failed"
        return out

    out["filled"] = True

    # 7. Verify persistence — same helper Phase 1 uses for custom listboxes.
    #    _verify_dropdown_persisted already covers <select> (line ~1033:
    #    `'value' in el` is true for both inputs and selects).
    #    For native <select>, el.value returns the option's value attribute,
    #    not its visible text. Compare against chosen_value (fallback to text
    #    when value is empty, which happens on selects that omit value="").
    try:
        verify_target = chosen_value or chosen_text
        verify = await _verify_dropdown_persisted(
            root, anchor_selector, verify_target, wait_ms=verify_after_ms
        )
        out["persisted"] = verify.get("persisted", False)
        out["final_value"] = verify.get("settled_value", "")
        out["cleared_during_settle"] = verify.get("cleared_during_settle", False)
        out["wiped_siblings"] = verify.get("wiped_siblings", [])
    except Exception as e:
        out["error"] = f"verify_exception: {e}"

    return out


async def pick_from_dropdown_internal(
    page,
    root,
    anchor_handle,
    anchor_selector: str,
    value: str,
    match_mode: str = "auto",
    enumerate_only: bool = False,
    verify_after_ms: int = 800,
    max_options: int = 200,
) -> dict:
    """Pick an option from a dropdown with truthful success reporting.

    The primitive that solves the six Archrock failure modes:

    1. Wrong-option silent pick — tier ladder kills word-overlap false positives.
    2. Cascade wipe — ``_verify_dropdown_persisted`` reports ``wiped_siblings``.
    3. Virtualized listbox — ``_scroll_listbox_for_option`` re-enumerates.
    4. Post-fill verification — settle reads at t=0/half/full.
    5. No exact-match preference — ``match_mode="exact"`` forces tier 0.
    6. (react-select handled by ``_open_dropdown`` mousedown tier.)

    Return-shape contract (load-bearing — callers branch on these keys):

    ``{filled, persisted, matched_via, chosen_text, chosen_value, final_value,
       opener_via, all_options, ambiguous_matches, wiped_siblings,
       cleared_during_settle, error}``

    Note on partial success: if ``filled=True`` but ``persisted=False`` (e.g.
    React re-render wiped the value), the caller is responsible for refilling.
    """
    out = {
        "filled": False,
        "persisted": False,
        "matched_via": "none",
        "chosen_text": "",
        "chosen_value": "",
        "final_value": "",
        "opener_via": "click",
        "all_options": [],
        "ambiguous_matches": [],
        "wiped_siblings": [],
        "cleared_during_settle": False,
        "error": None,
    }

    # Phase 5: native <select> short-circuit — _open_dropdown can't confirm
    # native selects (no aria-expanded / [role=listbox]), so bypass it entirely
    # and delegate to a DOM-level handler that mirrors Playwright's selectOption.
    try:
        is_native_select = await anchor_handle.evaluate(
            "el => !!(el && el.tagName === 'SELECT')"
        )
    except Exception:
        is_native_select = False
    if is_native_select:
        return await _handle_native_select(
            page=page,
            root=root,
            anchor_handle=anchor_handle,
            anchor_selector=anchor_selector,
            value=value,
            match_mode=match_mode,
            enumerate_only=enumerate_only,
            verify_after_ms=verify_after_ms,
            max_options=max_options,
        )

    # 1. Open the dropdown.
    try:
        open_info = await _open_dropdown(root, anchor_handle)
    except Exception as e:
        out["error"] = f"open_dropdown_exception: {e}"
        return out
    out["opener_via"] = open_info.get("opener_via", "click")
    if not open_info.get("opened"):
        out["error"] = "could_not_open_dropdown"
        return out

    # 2. Enumerate options.
    try:
        options = await _enumerate_dropdown_options(root, anchor_handle, max_options=max_options)
    except Exception as e:
        out["error"] = f"enumerate_exception: {e}"
        return out
    out["all_options"] = options

    # 3. Enumerate-only short-circuit.
    if enumerate_only:
        return out

    # 4. Tier-pick.
    pick = await _pick_option_by_tier(options, value, match_mode)
    chosen = pick.get("chosen")
    ambiguous = pick.get("ambiguous") or []

    # 5. Scroll-and-rescan if nothing chosen and predicate is well-defined.
    if chosen is None and not ambiguous and options:
        try:
            # Tier-0 exact lookup via the same normalization as _match_tier.
            normalized = _normalize_for_match(value)
            predicate = (
                "(opt) => { "
                "function norm(t){ return (t||'').toLowerCase().replace(/[.,;:!?()]/g,' ').replace(/\\s+/g,' ').trim(); } "
                f"return norm(opt.text) === {repr(normalized)} || norm(opt.text).startsWith({repr(normalized)}); "
                "}"
            )
            scroll_hit = await _scroll_listbox_for_option(root, anchor_handle, predicate, max_iterations=8)
            if scroll_hit:
                chosen = scroll_hit
                out["matched_via"] = "scroll_then_exact"
        except Exception:
            pass

    # 6. Still nothing chosen → ambiguous-or-no-match return.
    if chosen is None:
        out["ambiguous_matches"] = [str((o.get("text") or "")) for o in ambiguous]
        if not ambiguous:
            out["error"] = "no_match"
        else:
            out["error"] = "ambiguous"
        return out

    chosen_text = (chosen.get("text") or "").strip()
    chosen_value = (chosen.get("value") or chosen_text).strip()
    out["chosen_text"] = chosen_text
    out["chosen_value"] = chosen_value

    # Determine matched_via if scroll did not set it.
    if out["matched_via"] == "none":
        tier, _sec = _match_tier(value, chosen_text)
        out["matched_via"] = {
            0: "exact", 1: "starts_with", 2: "substring", 3: "substring",
        }.get(tier, "none")

    # 7. Click the chosen option via bbox + human movement.
    click_succeeded = False
    try:
        bbox = chosen.get("bbox") or {}
        cx = (bbox.get("x") or 0) + (bbox.get("width") or 0) / 2
        cy = (bbox.get("y") or 0) + (bbox.get("height") or 0) / 2
        if bbox and bbox.get("width", 0) > 0 and bbox.get("height", 0) > 0:
            await human_mouse_move(page, cx, cy)
            await random_delay(0.08, 0.22)
            try:
                await page.mouse.click(cx, cy)
                click_succeeded = True
            except Exception:
                pass
    except Exception:
        pass

    # 8. Keyboard fallback if bbox click failed / option detached.
    if not click_succeeded:
        try:
            # Type the value and walk via ArrowDown until aria-activedescendant
            # text matches the chosen text.
            await page.keyboard.type(chosen_text, delay=20)
            await asyncio.sleep(0.2)
            target_norm = _normalize_for_match(chosen_text)
            for _ in range(20):
                await page.keyboard.press("ArrowDown")
                await asyncio.sleep(0.08)
                try:
                    active_text = await anchor_handle.evaluate(
                        """el => {
                            const id = el.getAttribute('aria-activedescendant');
                            if (!id) return '';
                            const opt = document.getElementById(id);
                            return opt ? (opt.innerText || opt.textContent || '').trim() : '';
                        }"""
                    )
                except Exception:
                    active_text = ""
                if active_text and _normalize_for_match(active_text) == target_norm:
                    break
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.15)
            click_succeeded = True
            out["matched_via"] = "keyboard_fallback"
        except Exception as e:
            out["error"] = f"click_and_keyboard_failed: {e}"
            return out

    out["filled"] = click_succeeded

    # 9. Verify the value persisted (and surface cascade wipes).
    try:
        verify = await _verify_dropdown_persisted(
            root, anchor_selector, chosen_text, wait_ms=verify_after_ms
        )
        out["persisted"] = verify.get("persisted", False)
        out["final_value"] = verify.get("settled_value", "")
        out["cleared_during_settle"] = verify.get("cleared_during_settle", False)
        out["wiped_siblings"] = verify.get("wiped_siblings", [])
    except Exception as e:
        out["error"] = f"verify_exception: {e}"

    return out


async def human_fill_field_with_autocomplete(
    page, selector: str, value: str, awareness, settle_ms: int = 1500
) -> bool:
    """Type into a field, then click the autocomplete dropdown if one appears.

    Uses PageAwareness.detect_autocomplete() to spot newly appeared dropdowns
    and _text_confidence() to pick the best match. Falls back to the existing
    human_fill_autocomplete() if awareness-based detection finds nothing.

    Only called for location-like fields.
    Returns True if the value stuck or a dropdown suggestion was clicked.
    """
    await human_fill_field(page, selector, value)
    await asyncio.sleep(settle_ms / 1000)

    # Try awareness-based dropdown detection first
    try:
        dd = await awareness.detect_autocomplete()
        if dd and dd.get("option_count", 0) > 0:
            # Use the existing selector-based click helpers
            # which already use _text_confidence() scoring
            suggestion_selectors = [
                "[role='listbox'] [role='option']",
                "[role='listbox'] li",
                "[class*='autocomplete'] li",
                "[class*='suggestions'] li",
                "[class*='dropdown'] [class*='item']",
                "[class*='menu'] [class*='option']",
                ".pac-item",
            ]
            for sel in suggestion_selectors:
                clicked = await _try_click_suggestion(page, sel, value)
                if clicked:
                    return True

            # Generic fallback
            clicked = await _generic_autocomplete_click(page, selector, value)
            if clicked:
                return True
    except Exception as e:
        import logging
        logging.getLogger(__name__).debug(
            "Awareness autocomplete detection failed: %s", e
        )

    # Keyboard fallback: ArrowDown + Enter selects the first suggestion
    # in most autocomplete dropdowns (React-select, Google Places, custom).
    # This works even when the dropdown renders in a portal or has no
    # standard ARIA/class selectors.
    try:
        old_val = await page.input_value(selector)
        await page.keyboard.press("ArrowDown")
        await asyncio.sleep(0.3)
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.5)
        new_val = await page.input_value(selector)
        if new_val != old_val and len(new_val) > len(old_val):
            # Suggestion was accepted (value changed and got longer)
            return True
    except Exception:
        pass

    # If nothing worked, the typed value is still in the field
    return False


async def human_select_option(page, selector: str, value: str) -> None:
    """Select a dropdown option with a human-like click-then-select pattern."""
    await human_click(page, selector)
    await random_delay(0.3, 0.8)
    await page.select_option(selector, value)
