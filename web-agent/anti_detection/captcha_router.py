"""
Smart CAPTCHA router — detects type + challenge, dispatches to specialist solver.

Tier 3: hcaptcha-challenger (Gemini-powered MLLM, handles all hCaptcha types)
Tier 4: ONNX model factory for image grids (local inference, no API cost)
Tier 5: Capsolver API with residential proxy (paid fallback)

All solvers operate on the caller's Playwright page — anti-detection stays intact.
"""

import asyncio
import logging
import os
from typing import Optional

# Force Agg backend BEFORE hcaptcha_challenger imports matplotlib.pyplot.
# On macOS Retina, the default "macosx" backend renders at 2x DPI, causing
# create_coordinate_grid() to crash: "cannot reshape array of size 16000000
# into shape (1000,1000,4)" because the buffer is 2000x2000 not 1000x1000.
# Degrades gracefully: if matplotlib isn't installed, Tier 3 (hcaptcha-
# challenger) also isn't installed — prepare_hcaptcha_agent() will skip it
# and Tiers 4-5 still work.
try:
    import matplotlib
    matplotlib.use("Agg")
except ImportError:
    pass

logger = logging.getLogger(__name__)


async def detect_captcha_type(page) -> Optional[dict]:
    """Enhanced CAPTCHA detection — returns provider + challenge type + selectors.

    Returns:
        {
            provider: "hcaptcha" | "recaptcha" | "turnstile" | None,
            challenge: "checkbox" | "image_grid" | "drag" | "canvas" | "audio" | None,
            sitekey: str,
            iframe_selector: str,        # checkbox iframe
            challenge_iframe: str | None  # challenge iframe (after checkbox click)
        }
    or None if no CAPTCHA detected.
    """
    result = await page.evaluate("""() => {
        const out = {provider: null, sitekey: null, challenge: null,
                     iframe_selector: null, challenge_iframe: null};

        // ── hCaptcha ──
        // div with data-sitekey
        const hDiv = document.querySelector(
            '.h-captcha[data-sitekey], [data-sitekey][data-hcaptcha-widget-id], div[data-sitekey]'
        );
        if (hDiv) {
            const key = hDiv.getAttribute('data-sitekey');
            if (key) {
                out.provider = 'hcaptcha';
                out.sitekey = key;
                out.iframe_selector = 'iframe[title="Widget containing checkbox for hCaptcha security challenge"]';
                out.challenge_iframe = 'iframe[title="hCaptcha challenge"]';
            }
        }
        // hCaptcha via iframe src
        if (!out.provider) {
            const hframe = document.querySelector('iframe[src*="hcaptcha.com"]');
            if (hframe) {
                const src = hframe.src || '';
                const match = src.match(/sitekey=([a-f0-9-]+)/i);
                if (match) {
                    out.provider = 'hcaptcha';
                    out.sitekey = match[1];
                    out.iframe_selector = 'iframe[title="Widget containing checkbox for hCaptcha security challenge"]';
                    out.challenge_iframe = 'iframe[title="hCaptcha challenge"]';
                } else {
                    const parent = hframe.closest('[data-sitekey]');
                    if (parent) {
                        out.provider = 'hcaptcha';
                        out.sitekey = parent.getAttribute('data-sitekey');
                        out.iframe_selector = 'iframe[title="Widget containing checkbox for hCaptcha security challenge"]';
                        out.challenge_iframe = 'iframe[title="hCaptcha challenge"]';
                    }
                }
            }
        }

        // ── reCAPTCHA ──
        if (!out.provider) {
            const recaptcha = document.querySelector('.g-recaptcha[data-sitekey]');
            if (recaptcha) {
                out.provider = 'recaptcha';
                out.sitekey = recaptcha.getAttribute('data-sitekey');
                out.iframe_selector = 'iframe[src*="recaptcha"]';
            }
            if (!out.provider) {
                const rframe = document.querySelector('iframe[src*="recaptcha"]');
                if (rframe) {
                    out.provider = 'recaptcha';
                    out.iframe_selector = 'iframe[src*="recaptcha"]';
                }
            }
        }

        // ── Turnstile ──
        if (!out.provider) {
            const turnstile = document.querySelector('.cf-turnstile[data-sitekey]');
            if (turnstile) {
                out.provider = 'turnstile';
                out.sitekey = turnstile.getAttribute('data-sitekey');
                out.iframe_selector = 'iframe[src*="turnstile"]';
            }
        }

        if (!out.provider) return null;

        // ── Detect challenge type (if challenge iframe is visible) ──
        if (out.challenge_iframe) {
            const challengeFrame = document.querySelector(out.challenge_iframe);
            if (challengeFrame) {
                out.challenge = 'active';  // challenge is showing
            } else {
                out.challenge = 'checkbox';  // only checkbox visible
            }
        }

        return out;
    }""")

    if not result:
        return None

    # If we can see the challenge iframe, try to determine its type
    if result.get("challenge") == "active" and result.get("challenge_iframe"):
        challenge_type = await _detect_challenge_subtype(page, result["challenge_iframe"])
        if challenge_type:
            result["challenge"] = challenge_type

    return result


async def _detect_challenge_subtype(page, iframe_selector: str) -> Optional[str]:
    """Inspect the challenge iframe to determine challenge subtype."""
    try:
        iframe_el = await page.query_selector(iframe_selector)
        if not iframe_el:
            return None
        frame = await iframe_el.content_frame()
        if not frame:
            return None

        subtype = await frame.evaluate("""() => {
            // Canvas-based (puzzle, jigsaw, shape matching)
            const canvas = document.querySelector('canvas');
            if (canvas) return 'canvas';

            // Image grid (task-image tiles)
            const taskImages = document.querySelectorAll('.task-image');
            if (taskImages.length >= 4) return 'image_grid';

            // Drag elements
            const draggables = document.querySelectorAll('[draggable="true"]');
            if (draggables.length > 0) return 'drag';

            // Audio challenge
            const audioBtn = document.querySelector('.audio-button, [aria-label*="audio"]');
            if (audioBtn) return 'audio';

            return null;
        }""")
        return subtype
    except Exception:
        return None


def prepare_hcaptcha_agent(page):
    """Create an hcaptcha-challenger AgentV and register its response listener.

    MUST be called BEFORE clicking the hCaptcha checkbox — AgentV.__init__
    registers page.on("response", _task_handler) to intercept the challenge
    payload that hCaptcha sends when the challenge appears. If the listener
    isn't registered before the checkbox click, the payload is missed and
    wait_for_challenge() hangs or fails.

    Returns (agent, config) or (None, None) if unavailable.
    """
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    if not gemini_key:
        logger.info("Skipping hcaptcha-challenger: no GEMINI_API_KEY")
        return None, None

    try:
        from hcaptcha_challenger import AgentV, AgentConfig
        from pathlib import Path

        cache_dir = Path(__file__).parent.parent / "captcha_cookies" / ".hc_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        config = AgentConfig(
            GEMINI_API_KEY=gemini_key,
            cache_dir=cache_dir / "cache",
            challenge_dir=cache_dir / "challenge",
            captcha_response_dir=cache_dir / "response",
            EXECUTION_TIMEOUT=90,
            RESPONSE_TIMEOUT=30,
            RETRY_ON_FAILURE=True,
            MAX_CRUMB_COUNT=3,
            # Use flash instead of default pro — 30x higher free-tier RPD
            # (1500/day vs 50/day). Pro accuracy is overkill for hCaptcha.
            IMAGE_CLASSIFIER_MODEL="gemini-2.5-flash",
            SPATIAL_PATH_REASONER_MODEL="gemini-2.5-flash",
            SPATIAL_POINT_REASONER_MODEL="gemini-2.5-flash",
            CHALLENGE_CLASSIFIER_MODEL="gemini-2.5-flash",
        )

        # __init__ registers page.on("response", agent._task_handler)
        agent = AgentV(page=page, agent_config=config)
        logger.info("hcaptcha-challenger agent registered (listening for challenge payload)")
        return agent, config
    except ImportError:
        logger.info("Skipping hcaptcha-challenger: package not installed "
                    "(install with `pip install -e .[captcha]` to enable Tier 3)")
        return None, None
    except Exception as e:
        import traceback
        logger.error("Failed to prepare hcaptcha-challenger: %s\n%s", e, traceback.format_exc())
        return None, None


async def execute_hcaptcha_agent(agent, challenge_already_open: bool = False) -> dict:
    """Run wait_for_challenge() on a previously prepared AgentV.

    Call this AFTER the checkbox click triggered a challenge (Tier 2 didn't auto-pass).
    The agent's response listener has already been catching payloads since prepare().

    If challenge_already_open=True, the challenge was visible BEFORE we registered
    the listener, so the /getcaptcha/ payload was already sent and missed.
    Pre-populate the payload queue with None so _review_challenge_type() skips
    the 30-second wait and immediately falls back to visual (Gemini) detection.

    Returns: {solved: bool, solver: str, detail: str}
    """
    from hcaptcha_challenger.models import ChallengeSignal

    if challenge_already_open:
        # The /getcaptcha/ response was sent before our listener existed.
        # _review_challenge_type() waits 30s on _captcha_payload_queue.get().
        # Pre-populate with None so it instantly falls through to the visual
        # fallback (robotic_arm.check_challenge_type) — no 30s waste.
        agent._captcha_payload_queue.put_nowait(None)
        logger.info("Challenge already open — using visual fallback (skipping payload wait)")

    # Wait for the challenge iframe to exist before the agent tries to interact
    try:
        page = agent.page
        await page.wait_for_selector(
            'iframe[title="hCaptcha challenge"]',
            state="attached",
            timeout=10_000,
        )
        logger.info("Challenge iframe found — proceeding with agent")
    except Exception as e:
        logger.info("Challenge iframe not found after 10s: %s", e)

    try:
        signal = await agent.wait_for_challenge()

        if signal == ChallengeSignal.SUCCESS:
            return {"solved": True, "solver": "hcaptcha_challenger",
                    "detail": "Gemini vision solved challenge"}
        else:
            return {"solved": False, "solver": "hcaptcha_challenger",
                    "detail": f"signal={signal}"}
    except Exception as e:
        return {"solved": False, "solver": "hcaptcha_challenger",
                "detail": str(e)}


def cleanup_hcaptcha_agent(page, agent):
    """Remove the response listener to avoid leaking handlers."""
    if agent:
        try:
            page.remove_listener("response", agent._task_handler)
        except Exception:
            pass


async def solve_with_router(page, captcha_info: dict) -> dict:
    """Try non-hcaptcha-challenger solvers (Tiers 4-5).

    hcaptcha-challenger (Tier 3) is handled separately in solve_captcha()
    because it needs its listener registered before the checkbox click.

    Returns: {solved: bool, solver: str | None, detail: str}
    """
    # ── Tier 4: ONNX classifier for image grids ──
    # Stub — activated when models are downloaded to captcha_models/
    # For now, falls through to Capsolver.

    # ── Tier 5: Capsolver API (all types, paid fallback) ──
    try:
        from anti_detection.captcha_solver import CaptchaSolver
        solver = CaptchaSolver()
        solved = await solver.solve_on_page(page)
        if solved:
            return {"solved": True, "solver": "capsolver", "detail": "token injected"}
    except Exception as e:
        logger.info("Capsolver failed: %s", e)

    return {"solved": False, "solver": None, "detail": "all router tiers exhausted"}
