"""Cover letter MD → PDF renderer.

Wraps a Markdown cover letter body in minimal HTML (Calibri/Arial, 7.5in
max-width, 0.5in margins, 11pt font, 1.4 line-height — matches what hiring
managers expect for a professional cover letter PDF) and renders to PDF
via Playwright Chromium.

Used by `/cover-letter` Step 6 so that the saved cover letter is available
in BOTH `.md` (canonical text source, registered in jobsearch.db) AND
`.pdf` (upload-ready artifact for ATS forms that expect a file upload —
auto_apply.py's `cover_letter_pdf` parameter only accepts PDFs).

Usage:
    python3 -m applicator.cover_letter_render <md_path> [pdf_path]
    # or:
    from applicator.cover_letter_render import render_cover_letter_pdf
    pdf_path = render_cover_letter_pdf(md_path)
"""

from __future__ import annotations

import asyncio
import html as _html
import logging
import sys
from pathlib import Path
from typing import Any, Optional

# ── _render_browser import (R0 helper — channel=chrome → msedge → bundled) ──
# resume-builder/ is a sibling of applicator/ (both under job-search/).
_RB_DIR = str(Path(__file__).resolve().parent.parent / "resume-builder")
if _RB_DIR not in sys.path:
    sys.path.insert(0, _RB_DIR)
try:
    from _render_browser import launch_render_browser as _launch_render_browser  # type: ignore
    _HAS_RENDER_BROWSER = True
except ImportError:
    _HAS_RENDER_BROWSER = False

logger = logging.getLogger(__name__)


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8">
<title>Cover Letter</title>
<style>
@page {{ size: letter; margin: 0.5in 0.5in 0.5in 0.5in; }}
* {{ box-sizing: border-box; }}
body {{
  font-family: 'Calibri', 'Segoe UI', Arial, sans-serif;
  font-size: 11pt;
  line-height: 1.45;
  color: #1a1a1a;
  max-width: 7.5in;
  margin: 0 auto;
  padding: 0;
}}
p {{ margin: 0 0 9pt 0; }}
p:last-child {{ margin-bottom: 0; }}
</style>
</head><body>
{body}
</body></html>"""


def _load_profile_for_signature(md_path: Path) -> Optional[dict]:
    """Look for `job-search/config.yml` in the standard locations and return
    the `profile` dict. Returns None if config.yml is missing or unreadable.
    Used as the safety-net signature source when the MD has none.

    Search order:
    1. Walk upward from md_path looking for `job-search/config.yml` or
       `config.yml` (when the immediate parent is already named `job-search`).
    2. Walk upward from CWD with the same logic.
    3. Walk upward from THIS file's location with the same logic.
    """
    try:
        import yaml  # type: ignore
    except ImportError:
        return None

    def _try_load(p: Path) -> Optional[dict]:
        try:
            with p.open(encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            return data.get("profile") or None
        except Exception:
            return None

    # Packaged-app first: the user's config.yml lives in profile_dir() (no job-search dir on disk).
    try:
        import sys as _s
        _m = str(Path(__file__).resolve().parent.parent / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import profile_path
        _cfg = profile_path("config.yml")
        if _cfg.exists():
            profile = _try_load(_cfg)
            if profile:
                return profile
    except Exception:
        pass

    seen = set()
    search_starts = [md_path.parent, Path.cwd(), Path(__file__).parent]
    for start in search_starts:
        for parent in [start, *start.parents]:
            key = str(parent)
            if key in seen:
                continue
            seen.add(key)
            candidate = parent / "job-search" / "config.yml"
            if candidate.exists():
                profile = _try_load(candidate)
                if profile:
                    return profile
            if parent.name == "job-search" and (parent / "config.yml").exists():
                profile = _try_load(parent / "config.yml")
                if profile:
                    return profile
    return None


def _build_signature_block(profile: dict) -> str:
    """Canonical signature per writing-style-guide.md Lesson 16.

    Order: name → email → phone → LinkedIn (short form) → GitHub (short form)
    → portfolio_url. Lines for missing fields are silently omitted.
    """
    def _strip_url_prefix(url: str) -> str:
        if not url:
            return ""
        u = url.strip()
        for prefix in ("https://", "http://"):
            if u.startswith(prefix):
                u = u[len(prefix):]
        if u.startswith("www."):
            u = u[4:]
        return u.rstrip("/")

    lines = []
    for key in ("name", "email", "phone"):
        v = (profile.get(key) or "").strip()
        if v:
            lines.append(v)
    for key in ("linkedin", "github", "portfolio_url", "website"):
        v = _strip_url_prefix(profile.get(key) or "")
        if v and v not in lines:
            lines.append(v)
    return "\n".join(lines)


def _ensure_signature(md: str, profile: Optional[dict]) -> str:
    """Append canonical signature block if the MD does not already contain
    the profile email. Detection is conservative: presence of the profile
    email anywhere in the MD is treated as "signature is intentional, leave
    it alone." Returns the (possibly modified) MD body.
    """
    if not profile:
        return md
    email = (profile.get("email") or "").strip().lower()
    if email and email in md.lower():
        return md  # signature (or at least the email) is already present
    block = _build_signature_block(profile)
    if not block:
        return md
    return md.rstrip() + "\n\n" + block + "\n"


def _md_to_html_body(md: str) -> str:
    """Convert MD cover letter prose to HTML paragraphs.

    Cover letters from `/cover-letter` are plain prose (Connected-Fragment
    Technical Prose style — no markdown formatting beyond paragraph breaks).
    Treat blank-line-separated blocks as <p> elements; preserve line breaks
    within a paragraph as <br>.

    Escape any user-provided text to prevent injection if a JD contained
    raw HTML.
    """
    # Strip BOM and normalize line endings
    md = md.replace("\r\n", "\n").replace("\r", "\n").strip()
    # Split on blank lines for paragraphs
    paragraphs = [p.strip() for p in md.split("\n\n") if p.strip()]
    escaped_paragraphs = []
    for p in paragraphs:
        escaped = _html.escape(p)
        # Preserve intentional line breaks within a paragraph as <br>
        escaped = escaped.replace("\n", "<br>\n")
        escaped_paragraphs.append(f"<p>{escaped}</p>")
    return "\n".join(escaped_paragraphs)


async def _launch_browser_for_render(p: Any) -> Any:
    """Launch the best available browser for cover-letter PDF rendering.

    Mirrors the R0 ``launch_render_browser`` channel ladder but uses the
    *async* Playwright API (``await p.chromium.launch(...)``), which the
    sync helper cannot drive from inside an async context.

    Fallback order: channel=RESUME_RENDER_CHANNEL (default "chrome") →
    channel="msedge" → bundled Chromium (ensure_browser() first if available).
    Falls back to bare ``p.chromium.launch()`` when the helper module could
    not be imported, preserving the original behavior.
    """
    import os as _os

    # Honour the same env var the R0 helper uses.
    preferred = _os.getenv("RESUME_RENDER_CHANNEL", "chrome").strip().lower()
    if preferred in ("", "none", "0", "false"):
        preferred = None

    channel_timeout = int(_os.getenv("RESUME_RENDER_CHANNEL_TIMEOUT_MS", "12000"))

    if not _HAS_RENDER_BROWSER:
        # Original bare path — unchanged capability.
        return await p.chromium.launch(headless=True, timeout=10_000)

    errors: list[str] = []

    # Strategy 1: preferred channel (default "chrome")
    if preferred:
        try:
            return await p.chromium.launch(
                headless=True, channel=preferred, timeout=channel_timeout
            )
        except Exception as exc:
            errors.append(f"channel={preferred}: {exc}")
            logger.debug("_launch_browser_for_render: %s — trying msedge", errors[-1])

    # Strategy 2: msedge
    if preferred != "msedge":
        try:
            return await p.chromium.launch(
                headless=True, channel="msedge", timeout=channel_timeout
            )
        except Exception as exc:
            errors.append(f"channel=msedge: {exc}")
            logger.debug("_launch_browser_for_render: %s — trying bundled chromium", errors[-1])

    # Strategy 3: ensure_browser() then bundled Chromium
    try:
        _launch_render_browser  # noqa: B018 — confirms R0 imported; use its ensure_browser side-channel
        # Re-use browser_setup via the already-imported module's internal loader.
        import importlib as _imp
        _rbb = _imp.import_module("_render_browser")
        bs = _rbb._load_browser_setup()  # type: ignore[attr-defined]
        if bs is not None:
            try:
                bs.ensure_browser()
            except Exception as exc:
                logger.warning("_launch_browser_for_render: ensure_browser() failed: %s", exc)
    except Exception:
        pass

    try:
        return await p.chromium.launch(headless=True, timeout=channel_timeout * 2)
    except Exception as exc:
        errors.append(f"chromium: {exc}")

    raise RuntimeError(
        "_launch_browser_for_render: all launch strategies failed.\n"
        + "\n".join(f"  • {e}" for e in errors)
    )


async def _render(html_path: Path, pdf_path: Path, timeout_ms: int = 15_000) -> None:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        from patchright.async_api import async_playwright  # type: ignore

    async with async_playwright() as p:
        browser = await _launch_browser_for_render(p)
        page = await browser.new_page()
        await page.emulate_media(media="print")
        await page.goto(html_path.resolve().as_uri(),
                        wait_until="networkidle", timeout=timeout_ms)
        await page.pdf(path=str(pdf_path), format="Letter", print_background=True)
        await browser.close()


def render_cover_letter_pdf(md_path: str | Path, pdf_path: Optional[str | Path] = None) -> Optional[str]:
    """Render a cover letter MD file to PDF.

    Returns the absolute PDF path on success, or None on failure. Never
    raises — the apply flow should continue with MD-only fallback if PDF
    rendering fails (the cover letter is still saved + registered).

    Args:
        md_path: Path to the cover letter .md file (canonical source)
        pdf_path: Optional explicit PDF output path. Defaults to the same
                  directory + same stem with .pdf extension.
    """
    md_path = Path(md_path)
    if not md_path.exists():
        logger.warning("Cover letter MD not found: %s", md_path)
        return None

    if pdf_path is None:
        pdf_path = md_path.with_suffix(".pdf")
    else:
        pdf_path = Path(pdf_path)

    try:
        md_content = md_path.read_text(encoding="utf-8")
    except Exception as exc:
        logger.warning("Failed to read MD: %s — %s", md_path, exc)
        return None

    # Safety-net: inject canonical signature block if the MD lacks one.
    # Source of truth is job-search/config.yml `profile:` section per
    # writing-style-guide.md Lesson 16. The /cover-letter skill is supposed
    # to include the block during drafting; this is the belt-and-suspenders
    # layer that catches drafts that forgot it.
    profile = _load_profile_for_signature(md_path)
    md_content = _ensure_signature(md_content, profile)

    body_html = _md_to_html_body(md_content)
    full_html = _HTML_TEMPLATE.format(body=body_html)

    # Stage the HTML in a temp file so Playwright can navigate to it.
    # Place it next to the PDF so any debug runs can inspect the source.
    html_staging = pdf_path.with_suffix(".html")
    try:
        html_staging.write_text(full_html, encoding="utf-8")
    except Exception as exc:
        logger.warning("Failed to stage HTML for cover letter PDF: %s", exc)
        return None

    try:
        asyncio.run(_render(html_staging, pdf_path))
    except Exception as exc:
        logger.warning("Playwright cover letter PDF render failed: %s", exc)
        return None
    finally:
        # Clean up the staging HTML; the PDF is the deliverable
        try:
            html_staging.unlink(missing_ok=True)
        except Exception:
            pass

    if not pdf_path.exists():
        logger.warning("Cover letter PDF was not produced at %s", pdf_path)
        return None

    return str(pdf_path.resolve())


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: python3 -m applicator.cover_letter_render <md_path> [pdf_path]",
              file=sys.stderr)
        return 2
    md_path = argv[1]
    pdf_path = argv[2] if len(argv) >= 3 else None
    result = render_cover_letter_pdf(md_path, pdf_path)
    if result is None:
        print("FAILED: cover letter PDF not produced", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
