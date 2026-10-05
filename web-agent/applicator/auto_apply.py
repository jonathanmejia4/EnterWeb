"""
Auto-Apply Engine — fills and submits job application forms.

Orchestrates: ATS detection → browser launch → form fill → screenshot → submit.

Uses the existing anti-detection stack:
  - browser_compat.py (Camoufox/Patchright/Playwright cascade)
  - browser_pool.py (singleton pool with BrowserForge fingerprints)
  - mysterium_proxy.py (residential IP routing)

NEVER auto-submits without user approval. Always screenshots first.
NEVER fabricates answers. All grounded in profile_answers.yml.
Rate limited to 10 applications per day via .apply_log.json.
"""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time

import yaml
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Timeout exceptions for bounded navigation waits. The default Chromium engine
# here is Patchright, and patchright._impl._errors.TimeoutError is NOT a subclass
# of playwright's TimeoutError (issubclass == False) — they only share
# builtins.Exception. Catching just one class lets the other propagate uncaught
# on the exact slow/flaky/SPA pages these bounded waits exist to survive. So we
# collect EVERY available engine's TimeoutError into a tuple and catch the tuple.
# Fall back to a sentinel if none is importable so a missing dep can never crash
# navigation.
_NAV_TIMEOUTS: tuple = ()
for _tmod in ("patchright.async_api", "playwright.async_api"):
    try:  # pragma: no cover - import resolution
        _mod = __import__(_tmod, fromlist=["TimeoutError"])
        _te = getattr(_mod, "TimeoutError", None)
        if isinstance(_te, type) and _te not in _NAV_TIMEOUTS:
            _NAV_TIMEOUTS += (_te,)
    except Exception:  # pragma: no cover
        pass
if not _NAV_TIMEOUTS:  # pragma: no cover - neither engine importable
    class _NavTimeoutSentinel(Exception):
        """Fallback when no engine is available; bounded waits degrade safely."""
    _NAV_TIMEOUTS = (_NavTimeoutSentinel,)
# Backwards-compatible alias (some call sites / tests may reference it). Bound to
# the playwright class when present, else the first available timeout type.
PlaywrightTimeout = _NAV_TIMEOUTS[-1]

# --- Path setup ---
_APPLICATOR_DIR = Path(__file__).parent
_JOB_SEARCH_DIR = _APPLICATOR_DIR.parent
_RESUME_BUILDER_DIR = _JOB_SEARCH_DIR / "resume-builder"

# Add job-search root so cross-directory imports resolve
if str(_JOB_SEARCH_DIR) not in sys.path:
    sys.path.insert(0, str(_JOB_SEARCH_DIR))

# Add resume-builder/ so _render_browser.py (R0 helper) is importable
if str(_RESUME_BUILDER_DIR) not in sys.path:
    sys.path.insert(0, str(_RESUME_BUILDER_DIR))

# R0 render-browser helper — shared channel-fallback ladder (chrome → msedge → bundled).
# Imported at module level so py_compile + import checks pass without a live Playwright.
try:
    from _render_browser import launch_render_browser as _launch_render_browser_sync
    _HAS_RENDER_BROWSER = True
except ImportError:
    _launch_render_browser_sync = None  # type: ignore[assignment]
    _HAS_RENDER_BROWSER = False


async def _launch_render_browser_async(p, **opts):
    """Async shim: drives the R0 launch_render_browser channel ladder with await.

    R0's launch_render_browser() uses the synchronous Playwright API
    (p.chromium.launch without await); auto_apply.py uses async_playwright where
    every launch is a coroutine.  This shim replicates the same fallback order
    (preferred-channel → msedge → bundled Chromium) using ``await``, and falls
    back gracefully to bare ``p.chromium.launch`` when R0 is unavailable.

    Preserved: the apply-flow page.pdf() submit path is unchanged — this function
    only affects the standalone PDF-render path inside ``_generate_resume_pdf``.
    """
    import os

    _CHANNEL_TIMEOUT_MS = int(os.getenv("RESUME_RENDER_CHANNEL_TIMEOUT_MS", "12000"))

    def _preferred():
        raw = os.getenv("RESUME_RENDER_CHANNEL", "chrome").strip().lower()
        return None if raw in ("", "none", "0", "false") else raw

    launch_kwargs = {"headless": True}
    launch_kwargs.update(opts)
    preferred = _preferred()
    errors = []

    if preferred:
        try:
            kw = dict(launch_kwargs, channel=preferred, timeout=_CHANNEL_TIMEOUT_MS)
            browser = await p.chromium.launch(**kw)
            logger.debug("_launch_render_browser_async: launched channel=%s", preferred)
            return browser
        except Exception as exc:
            errors.append(f"channel={preferred}: {exc}")
            logger.debug("_launch_render_browser_async: %s — trying msedge", errors[-1])

    if preferred != "msedge":
        try:
            kw = dict(launch_kwargs, channel="msedge", timeout=_CHANNEL_TIMEOUT_MS)
            browser = await p.chromium.launch(**kw)
            logger.debug("_launch_render_browser_async: launched channel=msedge")
            return browser
        except Exception as exc:
            errors.append(f"channel=msedge: {exc}")
            logger.debug("_launch_render_browser_async: %s — trying bundled", errors[-1])

    # Strategy 3: first-run ensure_browser() → bundled Chromium
    try:
        from _render_browser import _load_browser_setup
        bs = _load_browser_setup()
        if bs is not None:
            try:
                bs.ensure_browser()
            except Exception as exc:
                logger.warning("_launch_render_browser_async: ensure_browser() failed: %s", exc)
                errors.append(f"ensure_browser: {exc}")
    except ImportError:
        pass

    kw = dict(launch_kwargs)
    kw.setdefault("timeout", _CHANNEL_TIMEOUT_MS * 2)
    browser = await p.chromium.launch(**kw)
    logger.debug("_launch_render_browser_async: launched bundled chromium")
    return browser

def _per_user_path(name: str):
    """profile_dir()/<name> (repo in dev, app-data when packaged), with repo fallback."""
    try:
        import sys as _s
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import profile_path
        return profile_path(name)
    except Exception:
        return _JOB_SEARCH_DIR / name


def _apply_log_path():
    """.apply_log.json under profile_dir() (repo in dev, app-data when packaged), with repo fallback."""
    try:
        import sys as _s
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import apply_log_path
        return apply_log_path()
    except Exception:
        return _JOB_SEARCH_DIR / ".apply_log.json"


APPLY_LOG_PATH = _apply_log_path()


def get_max_daily() -> int:
    """Read max_per_day from preferences.yml at call time (SSOT). Fallback: 50."""
    path = _per_user_path("preferences.yml")
    if not path.exists():
        return 50
    try:
        with open(path, encoding="utf-8") as f:
            prefs = yaml.safe_load(f) or {}
        return prefs.get("auto_apply", {}).get("max_per_day", 50)
    except (OSError, yaml.YAMLError):
        return 50


def _load_apply_log() -> list:
    """Load the application log (list of ISO timestamps)."""
    if not APPLY_LOG_PATH.exists():
        return []
    try:
        with open(APPLY_LOG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return []


def _save_apply_log(log: list) -> None:
    """Save the application log."""
    try:
        with open(APPLY_LOG_PATH, "w", encoding="utf-8") as f:
            json.dump(log, f, indent=2)
    except OSError as e:
        logger.error("Failed to save apply log: %s. Continuing.", e)


def check_rate_limit() -> tuple[bool, int]:
    """Check if we've hit the daily application limit.

    Phase 3 (max-of-both): counts today's applications in BOTH jobsearch.db
    and .apply_log.json, then takes the max so we never under-count if one
    store is missing rows. Guards the rate limit against single-store drift.

    Returns (allowed, remaining_today).
    """
    # Use LOCAL date so the count agrees with the driver's sleep-resume logic.
    today_local = datetime.now().date().isoformat()
    # The DAO still stores UTC timestamps; compare against UTC date for the DAO
    # count (consistent with how submitted_at is written), but use the local date
    # for the legacy .apply_log.json count which is also written in UTC — the
    # driver's aa_applycount_today already counts by local-midnight epoch so we
    # mirror that here by counting entries whose UTC timestamp falls on or after
    # today's local midnight (approximated as: startswith today_local, which is
    # exact when the host TZ offset is ≤ UTC and conservative otherwise — the
    # safer direction is to never under-count).
    today = today_local  # single SSOT for both counts; matches local-day basis

    # DAO count
    dao_count = 0
    try:
        from db import store
        conn = store.get_db()
        try:
            row = conn.execute(
                """SELECT COUNT(*) FROM applications
                   WHERE status = 'applied'
                     AND substr(submitted_at, 1, 10) = ?""",
                (today,),
            ).fetchone()
            dao_count = int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception as e:
        logger.warning("DAO rate-limit read failed: %s", e)

    # Legacy count (local-day basis — mirrors aa_applycount_today in common.sh)
    legacy_count = 0
    try:
        log = _load_apply_log()

        def _get_ts(entry):
            if isinstance(entry, dict):
                return entry.get("timestamp", "")
            return str(entry)

        legacy_count = sum(1 for e in log if _get_ts(e).startswith(today))
    except Exception as e:
        logger.warning("Legacy apply_log read failed: %s", e)

    today_count = max(dao_count, legacy_count)
    remaining = get_max_daily() - today_count
    return remaining > 0, max(0, remaining)


def record_application(url: str = "", company: str = "", role: str = "", mirror: bool = True) -> None:
    """Record a submitted application in the log AND dedup ledger.

    Writes to both .apply_log.json (rate limiting) and .dedup_ledger.db (dedup).

    Args:
        mirror: When True (default), also invokes record_applied() to mirror the row into
                the dedup ledger — preserving today's behaviour for all callers that don't
                pass mirror.  When False, SKIP the record_applied() call and perform ONLY
                the JSON rate-limit-log append.  Use mirror=False when the caller has
                already invoked record_applied() itself (e.g. the stealth-browser MCP tool)
                to avoid a second INSERT that doubles applications counts.
    """
    # Write to dedup ledger (authoritative source for dedup) — skipped when mirror=False
    # because the caller has already mirrored the rich row via record_applied().
    if mirror:
        try:
            from evaluator.dedup_filter import record_applied
            record_applied(url, company=company, role=role)
        except Exception as e:
            logger.warning("Failed to write to dedup ledger: %s", e)

    # Write to JSON log (used for rate limiting)
    log = _load_apply_log()
    log.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "url": url,
    })
    _save_apply_log(log)


def detect_role_type(title: str, description: str = "") -> str:
    """Guess the best resume role type from job title/description.

    Keyword matching comes first (fast, deterministic).  When no keyword fires,
    two non-eng rungs are tried before the bare "software" fallback:

    Rung A — role_filter.classify_family: reads the profile's role_preferences.yml
              to classify the JD into a family (engineering / sales / ops / …).
              Non-engineering families surface a persona tag directly, so the
              caller gets a correct persona even for ops/sales/marketing roles
              where "software" would produce the wrong resume.

    Rung B — persona-by-preferred-tag: scan the loaded personas for one whose
              preferred_tags overlap the JD text; return the persona's first tag
              that is also a VALID resume role.  Catches non-standard domain
              personas (hvac, automation, robotics, electronics) not covered by
              the keyword list above.
    """
    text = (title + " " + description).lower()
    if any(k in text for k in ["ai", "machine learning", "ml ", "nlp", "llm"]):
        return "ai"
    if any(k in text for k in ["backend", "api", "server"]):
        return "backend"
    if any(k in text for k in ["full stack", "fullstack", "full-stack"]):
        return "fullstack"
    if any(k in text for k in ["devops", "infra", "platform", "sre", "reliability"]):
        return "devops"
    if any(k in text for k in ["data", "analytics", "pipeline"]):
        return "data"
    if any(k in text for k in ["mechanical", "cad", "robot", "hardware"]):
        return "mechanical"

    # Rung A — role_filter family classification (non-engineering profiles)
    try:
        _rf_mod = str(_JOB_SEARCH_DIR / "applicator")
        if _rf_mod not in sys.path:
            sys.path.insert(0, _rf_mod)
        # role_filter lives in job-search/applicator/ or job-search/
        import importlib
        _role_filter = None
        for _pkg in ("role_filter",):
            try:
                _role_filter = importlib.import_module(_pkg)
                break
            except ImportError:
                pass
        if _role_filter is None:
            _jsr = str(_JOB_SEARCH_DIR)
            if _jsr not in sys.path:
                sys.path.insert(0, _jsr)
            _role_filter = importlib.import_module("role_filter")
        _family = getattr(_role_filter, "classify_family", None)
        if callable(_family):
            fam = _family(title)   # classify_family takes title only (single arg)
            # Map known non-eng families to their closest VALID resume role.
            # Engineering family falls through to the persona-tag rung below.
            _FAMILY_TO_ROLE = {
                "sales": "software",          # closest generic; persona tag wins
                "marketing": "software",
                "operations": "software",
                "finance": "software",
                "hr": "software",
                "design": "software",
                "product": "fullstack",
                "robotics": "mechanical",
                "automation": "mechanical",
                "hvac": "mechanical",
                "electronics": "mechanical",
            }
            if fam and fam.lower() in _FAMILY_TO_ROLE:
                logger.debug("detect_role_type: classify_family=%r → %s", fam,
                             _FAMILY_TO_ROLE[fam.lower()])
                return _FAMILY_TO_ROLE[fam.lower()]
    except Exception as _e:
        logger.debug("detect_role_type: classify_family rung failed (%s)", _e)

    # Rung B — persona preferred_tags overlap with JD text
    try:
        _rb = str(_JOB_SEARCH_DIR / "resume-builder")
        if _rb not in sys.path:
            sys.path.insert(0, _rb)
        import personas as _personas_mod
        _VALID = {
            "ai", "backend", "fullstack", "devops", "data",
            "mechanical", "software", "default",
        }
        _words = set(text.split())
        for _p in _personas_mod.load_personas().values():
            for _tag in (_p.preferred_tags or []):
                if _tag in _words or _tag in text:
                    if _tag in _VALID:
                        logger.debug(
                            "detect_role_type: persona=%r tag=%r matched JD text",
                            _p.id, _tag,
                        )
                        return _tag
                    # Non-eng tag matched (e.g. 'sales', 'marketing') — the persona
                    # is a real match but the tag isn't a buildable resume role.
                    # Return the best valid role from this persona's preferred_tags,
                    # or "default", rather than falling through to "software".
                    _best = next(
                        (t for t in (_p.preferred_tags or []) if t in _VALID),
                        "default",
                    )
                    logger.debug(
                        "detect_role_type: persona=%r non-eng tag=%r matched JD text; "
                        "resolved to %r via persona preferred_tags",
                        _p.id, _tag, _best,
                    )
                    return _best
    except Exception as _e:
        logger.debug("detect_role_type: persona-tag rung failed (%s)", _e)

    return "software"


def _find_weasyprint() -> Optional[str]:
    """Locate the weasyprint binary. Returns path or None."""
    # Check PATH first
    found = shutil.which("weasyprint")
    if found:
        return found
    # Known install location (pip install --user on macOS)
    candidate = Path.home() / "Library" / "Python" / "3.9" / "bin" / "weasyprint"
    if candidate.exists():
        return str(candidate)
    return None


# Role keyword → persona_id mapping. Picks the closest persona from
# personas.yml for a given role hint. Used by generate_resume_pdf so /go,
# /apply, /auto-apply, /autopilot, /resume — anything that invokes the
# resume builder — automatically uses the new persona-driven path with
# Layer 2 cross-domain fill + new schema + quality warnings.
_ROLE_TO_PERSONA = {
    "ai": "ai_systems_engineer",
    "backend": "backend_api_engineer",
    "fullstack": "fullstack_software_engineer",
    "software": "fullstack_software_engineer",  # generic → fullstack
    "data": "data_scraping_engineer",
    "devops": "fullstack_software_engineer",  # no devops persona — fullstack closest
    "mechanical": "mechanical_design_cad",
    "robotics": "robotics_engineer",
    "hvac": "hvac_design_engineer",
    "automation": "automation_engineer",
    "electronics": "electrical_design_engineer",
    "electrical": "electrical_design_engineer",
    "founder": "founder_engineer",
    "default": "fullstack_software_engineer",
}


def _first_persona_id() -> "str | None":
    """The candidate's PRIMARY persona — the first id in their personas.yml. Domain-agnostic
    fallback so a non-engineering profile (sales/ops/finance) never gets a hardcoded
    'fullstack_software_engineer' that doesn't exist in its personas.yml."""
    try:
        import sys as _sys
        from pathlib import Path as _P
        rb = str(_P(__file__).resolve().parent.parent / "resume-builder")
        if rb not in _sys.path:
            _sys.path.insert(0, rb)
        import personas as _p
        ids = list(_p.load_personas().keys())
        return ids[0] if ids else None
    except Exception:
        return None


def _resolve_persona(role: str) -> str:
    """Map a role keyword to a persona_id. Profile-portable: prefer the keyword map, but if the
    mapped persona isn't in THIS candidate's personas.yml (e.g. a sales/ops profile has no
    'fullstack_software_engineer'), fall back to the profile's FIRST persona — never force an
    engineering persona that doesn't exist for the candidate."""
    mapped = _ROLE_TO_PERSONA.get((role or "").lower(), _ROLE_TO_PERSONA["default"])
    try:
        import sys as _sys
        from pathlib import Path as _P
        rb = str(_P(__file__).resolve().parent.parent / "resume-builder")
        if rb not in _sys.path:
            _sys.path.insert(0, rb)
        import personas as _p
        available = set(_p.load_personas().keys())
        if mapped in available:
            return mapped
        first = _first_persona_id()
        return first or mapped
    except Exception:
        return mapped


def _config_resume_pages() -> int:
    """Read the user's saved résumé page-count preference (`resume_pages`) from config.yml.
    Returns 1 or 2, or 0 when unset/unreadable — callers fall back to the historical 2-page budget.
    Resolves the SAME config.yml as the MCP `set_resume_pages` writer (profile_dir()/config.yml)."""
    try:
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in sys.path:
            sys.path.insert(0, _m)
        from app_paths import profile_dir as _profile_dir
        cfg_path = _profile_dir() / "config.yml"
    except Exception:
        cfg_path = _JOB_SEARCH_DIR / "config.yml"
    try:
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        v = cfg.get("resume_pages")
        if isinstance(v, bool):   # bool is an int subclass — reject True/False
            return 0
        if isinstance(v, int) and v in (1, 2):
            return v
    except Exception:
        pass
    return 0


def generate_resume_pdf(company: str, role: str = "fullstack", jd_text: Optional[str] = None,
                        max_bullets: int = 0, max_experience: int = 0,
                        max_projects: int = 0, layout: str = "",
                        max_pages: int = 0) -> Optional[str]:
    """Generate a targeted resume PDF for a specific company/role.

    Runs generate_resume.py to create HTML, then Playwright/weasyprint to PDF.
    Returns path to PDF, or None on failure. Never raises.

    **Routing logic (as of Phase 6 — new builder is default):**
      1. Map `role` to a persona_id via _ROLE_TO_PERSONA (e.g., "ai" → ai_systems_engineer).
      2. Always invoke generate_resume.py with `--persona-override <persona_id>` —
         this activates the new builder (Layer 2 cross-domain fill, new schema,
         warnings.json sidecar). The old `--role` legacy mode is no longer used.
      3. If jd_text is provided, also pass `--jd-file <temp>`. Note: the bullet
         rewriter subagent does NOT run from this subprocess path; callers that
         want full JD-tailored bullets should use the `/tailor-resume` skill
         (which orchestrates the rewriter subagent in Claude Code's main loop).
         The --jd-file here is currently a no-op for persona-override mode
         (kept for forward-compat when persona-override grows JD-aware support).

    Args:
        company: Company name (used for output filename)
        role: Role tag (e.g. 'fullstack', 'ai', 'backend') — mapped to persona
        jd_text: Optional job description text (reserved for future JD-aware path).
        max_bullets: If >0, cap bullets per entry (--max-bullets). Else CLI default.
        max_experience: If >0, cap EXPERIENCE entries (--max-experience). Else page-budget.
        max_projects: If >0, cap PROJECT entries (--max-projects). Else page-budget.
        layout: If non-empty, force a résumé layout slug (--layout). Else CLI default.
        max_pages: If >0, page budget (--max-pages). Else the user's saved config
                   `resume_pages` (1/2) if set, otherwise the historical "2".
    """
    import tempfile
    try:
        resume_dir = _JOB_SEARCH_DIR / "resume-builder"
        # generate_resume.py writes HTML to profile_dir()/resume-builder/output (its OUTPUT_DIR) — the
        # WRITABLE per-user dir, NOT this read-only bundle resume_dir. Glob the SAME dir or html_path is
        # never found and resume gen falsely reports failure on EVERY packaged install. Dev: identical.
        try:
            import sys as _s
            _m = str(_JOB_SEARCH_DIR / "mcp_server")
            if _m not in _s.path:
                _s.path.insert(0, _m)
            from app_paths import profile_dir as _profile_dir
            output_dir = _profile_dir() / "resume-builder" / "output"
        except Exception:
            output_dir = resume_dir / "output"
        output_dir.mkdir(parents=True, exist_ok=True)

        # Resolve persona for the role so we always use the new builder.
        persona_id = _resolve_persona(role)

        # Output filename uses the persona's role-for-pick (matches what
        # generate_resume.py writes in persona-override mode).
        slug = company.lower().replace(" ", "_")

        # generate_resume.py writes to <slug>_<role_for_pick>.html where
        # role_for_pick = first preferred_tag in VALID_ROLES. We can't know
        # role_for_pick without loading the persona, so we'll glob for the
        # output after the run instead of pre-computing the path.
        html_path = None  # discovered after subprocess run
        pdf_path = None

        # Build base command args — use --persona-override for the new builder.
        # Frozen-safe invocation: in the packaged app `sys.executable` is the sidecar binary and
        # generate_resume.py isn't a runnable file on disk, so re-invoke the binary with its
        # `resume` subcommand (sidecar_entry runpy's the bundled script). In dev, run it directly.
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "resume"]
        else:
            cmd = [sys.executable, str(resume_dir / "generate_resume.py")]
        cmd += ["--persona-override", persona_id, "--company", slug]
        # Page budget: explicit max_pages knob wins; else the user's saved config `resume_pages`;
        # else the historical hardcoded "2" (byte-identical to the pre-change invocation when unset).
        _pages = max_pages if max_pages > 0 else _config_resume_pages()
        cmd += ["--max-pages", str(_pages) if _pages > 0 else "2"]
        # Layout-aware knobs — appended ONLY when non-default so a no-knob call
        # stays byte-identical to the pre-change invocation. The receiving CLI
        # flags all already exist in generate_resume.py.
        if max_bullets > 0:
            cmd += ["--max-bullets", str(max_bullets)]
        if max_experience > 0:
            cmd += ["--max-experience", str(max_experience)]
        if max_projects > 0:
            cmd += ["--max-projects", str(max_projects)]
        if layout != "":
            cmd += ["--layout", layout]

        # If JD text provided, also pass --jd-file (reserved for forward compat)
        _jd_tmp = None
        if jd_text:
            _jd_tmp = tempfile.NamedTemporaryFile(
                mode="w", suffix=".txt", delete=False, encoding="utf-8"
            )
            _jd_tmp.write(jd_text)
            _jd_tmp.flush()
            _jd_tmp.close()
            cmd += ["--jd-file", _jd_tmp.name]

        # Generate HTML
        # FIELD FIX (2026-07-02): harden + bound the frozen self-spawn. Packaged, this re-invokes
        # the sidecar exe from a frozen process — the exact class that wedged capture-style (180s,
        # 4/4) and tailor-menu (1500s) on packaged Windows; un-bounded, it hangs FOREVER when hit
        # via the MCP generate_resume tool. Strip inherited PyInstaller bootloader state (+ fresh-
        # instance reset), never inherit the caller's stdin (the MCP<->Electron pipe), and cap at
        # 600s — a timeout surfaces as the existing failed-generation path, never an unbounded hang.
        _env = {k: v for k, v in os.environ.items()
                if not (k.startswith("_PYI_") or k.startswith("_MEIPASS"))}
        _env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        try:
            result = subprocess.run(
                cmd,
                capture_output=True, text=True,
                cwd=str(_JOB_SEARCH_DIR),
                stdin=subprocess.DEVNULL, env=_env, timeout=600,
            )
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(
                cmd, 124, stdout="", stderr="resume generation timed out after 600s")

        # Clean up temp JD file
        if _jd_tmp:
            try:
                Path(_jd_tmp.name).unlink(missing_ok=True)
            except Exception:
                pass

        # Locate the HTML output. generate_resume.py in --persona-override mode
        # names the file <slug>_<role_for_pick>.html where role_for_pick is the
        # first preferred_tag in VALID_ROLES from the persona. Glob for it.
        html_candidates = sorted(output_dir.glob(f"{slug}_*.html"),
                                 key=lambda p: p.stat().st_mtime, reverse=True)
        # Filter out warnings.json sidecars
        html_candidates = [p for p in html_candidates if not p.name.endswith(".warnings.json")]
        if html_candidates:
            html_path = html_candidates[0]
            pdf_path = html_path.with_suffix(".pdf")

        if result.returncode != 0 or not html_path or not html_path.exists():
            logger.warning("Resume HTML generation failed (persona=%s): %s",
                          persona_id, result.stderr[:200])
            return None

        # Quality-warning surfacing: log any warnings from the sidecar so the
        # calling agent (Claude in /go etc.) sees them in subprocess stderr too.
        sidecar = html_path.with_suffix(".warnings.json")
        if sidecar.exists():
            try:
                import json as _json
                data = _json.loads(sidecar.read_text(encoding="utf-8"))
                for w in data.get("warnings", []):
                    logger.info("[resume-quality] %s [%s] %s",
                               w.get("severity", "?").upper(),
                               w.get("code", ""),
                               w.get("message", "")[:200])
            except Exception:
                pass

        # Strategy 1: Playwright Chromium PDF (PRIMARY — matches auto_tighten measurement engine).
        # Honors `break-inside: avoid` correctly, prevents mid-entry page splits.
        try:
            from playwright.async_api import async_playwright

            async def _render():
                async with async_playwright() as p:
                    browser = await _launch_render_browser_async(p, headless=True, timeout=10_000)
                    page = await browser.new_page()
                    await page.goto(html_path.resolve().as_uri(), wait_until="networkidle", timeout=15_000)
                    # NB: do NOT pass prefer_css_page_size=True or explicit margins.
                    # auto_tighten measures pages at 816x1056 viewport (Chromium default Letter).
                    # Adding @page margins via CSS shrinks content area and produces 2 pages
                    # when measurement said 1. Letting Chromium use its default Letter page
                    # keeps the rendered page count aligned with the measurement.
                    await page.pdf(
                        path=str(pdf_path),
                        format="Letter",
                        print_background=True,
                    )
                    await browser.close()

            asyncio.run(_render())
            if pdf_path.exists():
                logger.info("Resume PDF generated (Playwright): %s (%dKB)",
                            pdf_path, pdf_path.stat().st_size // 1024)
                return str(pdf_path)
        except Exception as pw_exc:
            logger.warning("Playwright PDF render failed, falling back: %s", pw_exc)

        # Strategy 2: weasyprint binary (FALLBACK — different break-rule semantics than Chromium).
        weasyprint_bin = _find_weasyprint()
        if weasyprint_bin:
            result = subprocess.run(
                [weasyprint_bin, str(html_path), str(pdf_path)],
                capture_output=True, text=True,
            )
            if result.returncode == 0 and pdf_path.exists():
                logger.info("Resume PDF generated (weasyprint fallback): %s (%dKB)",
                            pdf_path, pdf_path.stat().st_size // 1024)
                return str(pdf_path)
            logger.warning("weasyprint failed: %s", result.stderr[:200])
        else:
            logger.info("weasyprint not found")

        # Strategy 3: return HTML path — caller converts via active browser context.
        logger.info("Returning HTML for caller-driven PDF conversion: %s", html_path)
        return str(html_path)
    except Exception as e:
        logger.warning("Resume PDF generation failed: %s", e)
        return None


async def _convert_html_to_pdf_via_browser(context, html_path: str) -> Optional[str]:
    """Convert an HTML resume to PDF using a Playwright browser page.

    Opens the HTML file in a new tab, prints to PDF, closes the tab.
    Returns the PDF path on success, None on failure.
    """
    pdf_path = html_path.replace(".html", ".pdf")
    try:
        pdf_page = await context.new_page()
        await pdf_page.goto(Path(html_path).resolve().as_uri(), wait_until="networkidle", timeout=15_000)
        await pdf_page.pdf(path=pdf_path, format="Letter", print_background=True)
        await pdf_page.close()
        if Path(pdf_path).exists():
            logger.info("Resume PDF generated (Playwright): %s (%dKB)",
                        pdf_path, Path(pdf_path).stat().st_size // 1024)
            return pdf_path
    except Exception as e:
        logger.warning("Playwright PDF conversion failed: %s", e)
        try:
            await pdf_page.close()
        except Exception:
            pass
    return None


async def auto_apply(
    url: str,
    resume_pdf: str,
    cover_letter_pdf: Optional[str] = None,
    profile: Optional[dict] = None,
    company_name: str = "",
    role_title: str = "",
    dossier: str = "",
    evaluation_summary: str = "",
    # Portfolio context for richer custom-question answers
    interview_stories: str = "",
    system_architecture: str = "",
    project_stats: str = "",
    code_highlights: str = "",
) -> dict:
    """Fill a job application form and return it for user approval.

    This function:
    1. Detects the ATS platform
    2. Launches an anti-detect browser via the existing pool
    3. Navigates to the URL
    4. Fills all form fields (standard + quick + custom)
    5. Uploads resume (and cover letter if provided)
    6. Screenshots the completed form
    7. Returns the result for user review — does NOT submit

    Returns:
        {
            "screenshot": str,          # Path to screenshot
            "fields_filled": int,       # Number of fields filled
            "questions": list,          # Custom questions found
            "direct_answers": dict,     # {id: answer} — already filled into the form
            "llm_pending": dict,        # {id: {"question": q, "prompt": str}} — need Claude
            "adapter": str,             # ATS platform name
            "page": page,              # Playwright page (for submit)
            "context": context,        # Browser context (for cleanup)
            "adapter_instance": adapter, # Adapter (for submit)
            "ready_to_submit": bool,
        }

    After calling this, check llm_pending. If non-empty, generate answers with
    Claude using each entry's "prompt", then call fill_llm_answers() to complete
    the form before presenting the screenshot to the user.
    """
    from applicator.form_adapters import get_adapter
    from applicator.human_behavior import human_scroll, random_delay
    from applicator.question_answerer import answer_question, load_config, load_profile_answers

    # Load profile if not provided
    if profile is None:
        profile = load_profile_answers()

    config_profile = load_config()

    # Split name into first/last for form filling
    full_name = config_profile.get("name", "")
    name_parts = full_name.split(maxsplit=1)
    form_profile = {
        "first_name": name_parts[0] if name_parts else "",
        "last_name": name_parts[1] if len(name_parts) > 1 else "",
        "email": config_profile.get("email", ""),
        "phone": config_profile.get("phone", ""),
        "location": config_profile.get("location", ""),
        "linkedin": config_profile.get("linkedin", ""),
        "github": config_profile.get("github", ""),
        "website": config_profile.get("website", ""),
    }

    # 1. Detect ATS platform
    adapter = get_adapter(url)
    logger.info("Detected ATS: %s (requires_login=%s)", adapter.platform, adapter.requires_login)

    # 2. Launch browser via pool's persistent context API
    # (persistent = context survives across fill → review → submit/cancel steps;
    #  includes lazy start, disconnect recovery, fingerprint, stealth, geo)
    from anti_detection.browser_pool import BrowserPool

    pool = await BrowserPool.get()
    context = await pool.create_persistent_context()
    page = await context.new_page()
    page.set_default_timeout(30_000)

    # 2b. If resume_pdf is actually HTML (weasyprint failed), convert via Playwright
    if resume_pdf and resume_pdf.endswith(".html"):
        converted = await _convert_html_to_pdf_via_browser(context, resume_pdf)
        if converted:
            resume_pdf = converted
        else:
            logger.warning("Playwright PDF conversion also failed — will upload HTML as-is")

    try:
        # 3. Navigate with human-like behavior
        logger.info("Navigating to %s", url)
        # Bounded navigation: 'networkidle' can hang the full 60s ceiling on
        # ad/tracker-heavy pages that never go quiet. Fail forward instead —
        # wait for DOM, then briefly for the form to appear (the only thing we
        # actually need), swallowing the timeout so a slow/flaky link proceeds.
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        try:
            await page.wait_for_selector(
                "form, input[type=file], button, input, textarea",
                timeout=8_000,
            )
        except _NAV_TIMEOUTS:
            # Form not detected yet — give late SPA hydration one short, bounded
            # nudge toward network quiet, but never block on it.
            logger.debug("Form not visible after DOM ready; bounded networkidle nudge")
            try:
                await page.wait_for_load_state("networkidle", timeout=8_000)
            except _NAV_TIMEOUTS:
                logger.debug("networkidle did not settle within bound; proceeding")
        await random_delay(2, 4)

        # Scroll down to see the form, like a human reading
        await human_scroll(page)
        await random_delay(1, 2)

        # 3a. Scrape JD text while we can still see the job posting
        # (before clicking Apply, which may cover the page with a modal)
        jd_text = ""
        try:
            jd_text = await page.evaluate("""() => {
                const main = document.querySelector('main, article, [role="main"]') || document.body;
                const clone = main.cloneNode(true);
                clone.querySelectorAll('nav, footer, header, script, style, [role="navigation"]').forEach(el => el.remove());
                return clone.textContent.replace(/\\s+/g, ' ').trim().substring(0, 5000);
            }""")
            logger.info("Scraped JD text: %d chars", len(jd_text))
        except Exception as e:
            logger.debug("JD scrape failed (non-fatal): %s", e)
        # Merge with caller-provided dossier (caller's context takes priority)
        if jd_text and not dossier:
            dossier = jd_text
        elif jd_text and dossier:
            dossier = dossier + "\n\n--- Job Description ---\n" + jd_text

        # 3b. Page Awareness — perceive before acting
        # All awareness code is wrapped in try/except so failures never break
        # the existing happy path.
        pa = None  # PageAwareness instance, used later for dismiss_overlays + location
        try:
            from applicator.page_awareness import PageAwareness

            pa = PageAwareness(page)
            snap = await pa.snapshot()
            logger.info(
                "Page awareness: type=%s, inputs=%d, modals=%d, buttons=%d",
                snap.page_type, len(snap.inputs), len(snap.modals), len(snap.buttons),
            )

            # Decision 1: refuse to fill an auth page
            if snap.page_type == "auth":
                raise RuntimeError(
                    f"Landed on auth page ({page.url}) — will not fill credentials"
                )

            # Decision 1.5: refuse to fill a listing/board page. The filter
            # sidebar on a directory (e.g., workatastartup.com/companies) has
            # many inputs that map_fields would happily treat as application
            # fields, producing a garbage submission against the wrong URL.
            if snap.page_type == "listing":
                raise RuntimeError(
                    f"Landed on listing/board page ({page.url}) — not an "
                    f"application form. Pick a single posting URL, or run "
                    f"/autopilot to extract and evaluate listings first."
                )

            # Decision 2: job-posting page with no visible form → click Apply
            if (
                snap.page_type == "job_posting"
                and not any(m.get("has_form") for m in snap.modals)
                and len(snap.inputs) < 3
            ):
                btn = await pa.find_apply_button()
                if btn:
                    opened = await pa.click_and_verify(btn, expect="modal_opens")
                    if not opened:
                        # Re-check — maybe it navigated to an auth page or board
                        snap = await pa.snapshot()
                        if snap.page_type == "auth":
                            raise RuntimeError(
                                "Apply button landed on auth page — will not fill credentials"
                            )
                        if snap.page_type == "listing":
                            raise RuntimeError(
                                "Apply button landed on listing/board page — "
                                "no application form available to fill"
                            )
                        logger.info(
                            "Apply click didn't open modal; continuing with current page "
                            "(inputs=%d)", len(snap.inputs),
                        )
        except RuntimeError:
            raise  # auth-page errors propagate
        except Exception as e:
            logger.warning("Page awareness failed (non-fatal): %s", e)

        # Decision 3: modal-aware dismiss_overlays
        await adapter.dismiss_overlays(page, awareness=pa)

        # 4. Map form fields
        fields = await adapter.map_fields(page)
        logger.info("Mapped %d fields", len(fields))

        # 5. Fill standard fields (no LLM)
        await adapter.fill_standard(page, form_profile)
        await random_delay(0.5, 1.5)

        # Post-step snapshot: verify standard fields filled
        if pa:
            try:
                snap = await pa.snapshot()
                filled = [i for i in snap.inputs if i.get("value")]
                logger.info("Post fill_standard: %d/%d inputs have values", len(filled), len(snap.inputs))
            except Exception:
                pass

        # 5b. Autocomplete location fill — uses awareness to detect dropdown
        if pa and form_profile.get("location"):
            try:
                snap = await pa.snapshot()
                loc_field = next(
                    (i for i in snap.inputs
                     if "location" in (i.get("label", "").lower())),
                    None,
                )
                if loc_field and loc_field.get("selector"):
                    from applicator.human_behavior import human_fill_field_with_autocomplete
                    await human_fill_field_with_autocomplete(
                        page, loc_field["selector"],
                        form_profile["location"], pa,
                    )
                    await random_delay(0.5, 1.0)
            except Exception as e:
                logger.debug("Autocomplete location fill failed (non-fatal): %s", e)

        # 5c. Phone fallback — vision adapter misses phone in country-code combos.
        # Uses query_selector_all to skip country-code inputs (short values
        # like "+1") and find the actual phone number field.
        if form_profile.get("phone"):
            for _sel in ['input[placeholder*="Phone" i]', 'input[type="tel"]', 'input[name*="phone" i]']:
                _phone_done = False
                try:
                    _elements = await page.query_selector_all(_sel)
                    for _el in _elements:
                        if not await _el.is_visible():
                            continue
                        _val = (await _el.input_value()).strip()
                        _digits = "".join(c for c in _val if c.isdigit())
                        if _val and len(_digits) < 7:
                            continue  # Country code or partial — skip
                        if _val:
                            _phone_done = True
                            break
                        # Empty and visible — fill it
                        await _el.click()
                        await random_delay(0.2, 0.4)
                        await _el.fill("")
                        await _el.type(form_profile["phone"], delay=80)
                        await _el.evaluate("el => el.dispatchEvent(new Event('blur'))")
                        logger.info("Phone filled via fallback: %s", _sel)
                        _phone_done = True
                        break
                except Exception:
                    continue
                if _phone_done:
                    break

        # 6. Fill quick answers (no LLM)
        quick_answers = profile.get("quick_answers", {})
        await adapter.fill_quick_answers(page, quick_answers)
        await random_delay(0.5, 1.0)

        # Post-step snapshot: verify quick answers filled
        if pa:
            try:
                snap = await pa.snapshot()
                filled = [i for i in snap.inputs if i.get("value")]
                logger.info("Post fill_quick: %d/%d inputs have values", len(filled), len(snap.inputs))
            except Exception:
                pass

        # 7. Upload resume
        if os.path.exists(resume_pdf):
            await adapter.upload_resume(page, resume_pdf)
            await random_delay(1, 3)
        else:
            logger.warning("Resume PDF not found: %s", resume_pdf)

        # Post-step snapshot: verify upload registered
        if pa:
            try:
                snap = await pa.snapshot()
                logger.info("Post upload_resume: inputs=%d, modals=%d", len(snap.inputs), len(snap.modals))
            except Exception:
                pass

        # 8. Upload cover letter (if provided and field exists)
        if cover_letter_pdf and os.path.exists(cover_letter_pdf):
            await adapter.upload_cover_letter(page, cover_letter_pdf)
            await random_delay(1, 2)

        # 9. Get custom questions
        questions = await adapter.get_custom_questions(page)
        logger.info("Found %d custom questions", len(questions))

        # 10. Answer custom questions — separate direct answers from LLM-needed
        direct_answers = {}    # Ready to fill into the form
        llm_pending = {}       # Need Claude to generate — returned to caller
        for q in questions:
            result = await answer_question(
                question=q,
                profile=profile,
                company_name=company_name,
                role_title=role_title,
                dossier=dossier,
                evaluation_summary=evaluation_summary,
                interview_stories=interview_stories,
                system_architecture=system_architecture,
                project_stats=project_stats,
                code_highlights=code_highlights,
            )
            if result.needs_llm:
                # Do NOT fill the prompt text into the form.
                # Return it to the caller (slash command) for Claude to answer.
                llm_pending[q["id"]] = {
                    "question": q,
                    "prompt": result.prompt,
                }
                logger.info("Question needs LLM: %s", q["text"][:50])
            else:
                direct_answers[q["id"]] = result.answer
            await random_delay(1, 3)  # thinking pause

        # Fill only direct answers into the form (factual + learned)
        if direct_answers:
            await adapter.fill_custom_answers(page, direct_answers)
            await random_delay(0.5, 1.0)

        # 11. Solve CAPTCHA if present (after all fields filled)
        try:
            from anti_detection.captcha_solver import CaptchaSolver
            solver = CaptchaSolver()
            captcha_solved = await solver.solve_on_page(page)
            if captcha_solved:
                logger.info("CAPTCHA solved successfully")
                await random_delay(1, 2)
        except Exception as e:
            logger.warning("CAPTCHA solving failed (non-fatal): %s", e)

        # 12. Screenshot the completed form (LLM fields still empty)
        await human_scroll(page, direction="up")  # scroll back to top
        await random_delay(0.5, 1.0)
        screenshot_path = await adapter.screenshot(page)

        return {
            "url": url,
            "company_name": company_name,
            "role_title": role_title,
            "screenshot": screenshot_path,
            "resume_pdf": resume_pdf,
            "cover_letter_pdf": cover_letter_pdf,
            "fields_filled": len(fields),
            "questions": questions,
            "direct_answers": direct_answers,
            "llm_pending": llm_pending,
            "adapter": adapter.platform,
            "page": page,
            "context": context,
            "pool": pool,
            "adapter_instance": adapter,
            "ready_to_submit": len(llm_pending) == 0,
        }

    except Exception as e:
        logger.error("Auto-apply failed: %s", e)
        try:
            await context.close()
        except Exception:
            pass
        pool.release_persistent_context()
        raise


async def fill_llm_answers(result: dict, llm_answers: dict) -> str:
    """Fill LLM-generated answers into the form and re-screenshot.

    Called by the slash command after Claude generates answers for the
    llm_pending questions. This is a separate step because the LLM
    answers are generated in the conversation context, not in Python.

    Args:
        result: The dict returned by auto_apply()
        llm_answers: {question_id: answer_text} — Claude's generated answers

    Returns:
        Path to the updated screenshot.
    """
    page = result["page"]
    adapter = result["adapter_instance"]

    from applicator.human_behavior import human_scroll, random_delay

    # Verify every pending question has a non-empty answer
    pending = result.get("llm_pending", {})
    missing = [
        qid for qid in pending
        if not llm_answers.get(qid, "").strip()
    ]
    if missing:
        missing_texts = [
            pending[qid]["question"]["text"] for qid in missing
        ]
        raise RuntimeError(
            f"Cannot fill LLM answers — {len(missing)} question(s) have no "
            f"answer provided: {missing_texts}"
        )

    # Fill the LLM answers into the form
    await adapter.fill_custom_answers(page, llm_answers)
    await random_delay(0.5, 1.0)

    # Snapshot pre-LLM answers for answer learning (before merge overwrites them)
    if "original_answers" not in result:
        result["original_answers"] = dict(result["direct_answers"])

    # Merge into the result's answers for answer learning
    result["direct_answers"].update(llm_answers)
    result["llm_pending"] = {}
    result["ready_to_submit"] = True

    # Re-screenshot with all fields filled
    await human_scroll(page, direction="up")
    await random_delay(0.5, 1.0)
    screenshot_path = await adapter.screenshot(page)
    result["screenshot"] = screenshot_path

    return screenshot_path


async def confirm_submit(result: dict) -> dict:
    """Submit the form after user approval.

    Called ONLY after the user reviews the screenshot and confirms.
    Refuses to submit if LLM-pending questions haven't been answered.
    """
    if result.get("llm_pending"):
        unanswered = [
            entry["question"]["text"]
            for entry in result["llm_pending"].values()
        ]
        raise RuntimeError(
            f"Cannot submit — {len(unanswered)} custom question(s) still need "
            f"LLM-generated answers. Call fill_llm_answers() first. "
            f"Unanswered: {unanswered}"
        )

    if not result.get("ready_to_submit"):
        raise RuntimeError(
            "Cannot submit — form is not ready. Ensure all LLM-pending "
            "questions are answered via fill_llm_answers() before submitting."
        )

    page = result["page"]
    adapter = result["adapter_instance"]

    adapter._enforce_https(page)

    # Capture the BASELINE before we submit. We compare against THIS, not
    # against `fields_filled`, because many forms have optional inputs we
    # didn't fill and confirmation pages often have residual widgets (search
    # bar, chat, email subscribe) that make a fixed threshold unreliable.
    _VISIBLE_INPUTS_JS = """() => {
        const inputs = document.querySelectorAll('input:not([type=hidden]), textarea, select');
        return Array.from(inputs).filter(el => el.offsetParent !== null).length;
    }"""
    try:
        pre_submit_visible = await page.evaluate(_VISIBLE_INPUTS_JS)
    except Exception:
        pre_submit_visible = 0
    pre_submit_url = page.url

    # Capture Apply-button state BEFORE submit. On YC's logged-in Reach-Out
    # flow the success signal is NOT a popup — the hero Apply button transitions
    # from "Apply" (enabled) to "Applied" (disabled). This is a reliable,
    # immediate signal that works whether or not a confirmation modal renders.
    _APPLY_BUTTON_STATE_JS = """() => {
        const matches = [];
        document.querySelectorAll('button, a[role="button"]').forEach(el => {
            if (el.offsetParent === null) return;
            if (el.closest('nav, header, [role="navigation"]')) return;
            const text = (el.innerText || el.textContent || '').trim();
            const lower = text.toLowerCase();
            // Both pre- and post-submit states we care about
            const isApplyLike = lower === 'apply' || lower === 'apply now' ||
                                lower.startsWith('apply now ') || lower === 'apply to role' ||
                                lower.startsWith('apply to role') || lower === 'applied';
            if (isApplyLike) {
                matches.push({
                    text,
                    lower,
                    disabled: el.disabled || el.getAttribute('aria-disabled') === 'true',
                });
            }
        });
        return matches;
    }"""
    try:
        pre_submit_apply_buttons = await page.evaluate(_APPLY_BUTTON_STATE_JS)
    except Exception:
        pre_submit_apply_buttons = []
    # Did we have any non-nav "Apply"-state button before submit?
    _APPLY_STATES = ("apply", "apply now", "apply to role")
    def _is_apply_state(lower: str) -> bool:
        return lower in _APPLY_STATES or lower.startswith(("apply now ", "apply to role"))
    # Count-based snapshot so we can do a DIFF post-submit. Presence-based
    # checks false-positive when a page has an 'Applied' badge on a sibling
    # job pre-submit, or when the page already has 'Apply' buttons for other
    # listings. Diff ensures the transition actually moved the needle.
    pre_apply_count = sum(
        1 for b in pre_submit_apply_buttons if _is_apply_state(b["lower"])
    )
    pre_applied_count = sum(
        1 for b in pre_submit_apply_buttons if b["lower"] == "applied"
    )
    had_apply_button = pre_apply_count > 0

    # ── Pre-submit audit: identify the candidate submit button BEFORE clicking
    # and refuse to proceed if the top candidate is dangerous (Close, Cancel,
    # in nav). We log all candidates with scores so a post-mortem can diagnose
    # what went wrong if the click ends up on the wrong element.
    _SUBMIT_CANDIDATES_JS = """() => {
        // SAFE_TEXTS covers both submit-style ('submit', 'send') and apply-
        // style ('apply', 'apply now') button labels. We need apply-style
        // entries explicitly because otherwise a nav 'Apply' button wouldn't
        // score as a candidate at all, which would let the 'all candidates
        // in nav' hard gate silently pass — defeating its purpose.
        const SAFE_TEXTS = [
            'submit', 'send', 'send message', 'submit application',
            'send application', 'submit my application', 'send my application',
            'apply', 'apply now', 'apply to this job', 'apply for this job',
            'complete application', 'finish application',
            'finish & submit', 'finish and submit',
        ];
        const BLOCKED_TEXTS = [
            'close', 'cancel', 'back', 'skip', 'later', 'dismiss',
            'exit', 'no thanks', 'previous', 'save and exit', 'save for later',
        ];
        const scored = [];
        document.querySelectorAll(
            'button, a[role="button"], input[type="submit"], input[type="button"]'
        ).forEach(el => {
            if (el.offsetParent === null) return;
            if (el.disabled) return;
            const rect = el.getBoundingClientRect();
            if (rect.width < 10 || rect.height < 10) return;
            const text = (el.innerText || el.value || el.textContent || '').toLowerCase().trim();
            if (!text) return;
            if (BLOCKED_TEXTS.some(b => text === b || text.startsWith(b + ' ') || text.startsWith(b + ','))) return;
            let score = 0;
            for (const t of SAFE_TEXTS) {
                if (text === t) { score = 100; break; }
                if (text.includes(t)) { score = Math.max(score, 60); }
            }
            if (score === 0) return;
            if (el.type === 'submit') score += 20;
            if (el.closest('form')) score += 10;
            if (el.closest('[role="dialog"], .modal, [aria-modal="true"], .ReactModal__Content')) score += 20;
            if (el.closest('nav, header, [role="navigation"]')) score -= 50;
            if (rect.top > window.innerHeight * 0.4) score += 10;
            scored.push({
                text,
                score,
                x: Math.round(rect.left + rect.width / 2),
                y: Math.round(rect.top + rect.height / 2),
                width: Math.round(rect.width),
                height: Math.round(rect.height),
                tag: el.tagName.toLowerCase(),
                type: el.type || '',
                in_nav: !!el.closest('nav, header, [role="navigation"]'),
                in_modal: !!el.closest('[role="dialog"], .modal, [aria-modal="true"], .ReactModal__Content'),
                in_form: !!el.closest('form'),
            });
        });
        scored.sort((a, b) => b.score - a.score);
        return scored.slice(0, 5);
    }"""
    try:
        submit_candidates = await page.evaluate(_SUBMIT_CANDIDATES_JS)
    except Exception:
        submit_candidates = []

    audit = {
        "pre_submit_url": pre_submit_url,
        "pre_submit_visible": pre_submit_visible,
        "submit_candidates": submit_candidates,
        "winner": submit_candidates[0] if submit_candidates else None,
        "click_fired": False,
        "post_click_state": None,
        "popup_detected": False,
        "popup_text": "",
        "final_verdict": "unknown",
    }
    logger.info("Submit pre-check: %d candidates found", len(submit_candidates))
    for c in submit_candidates:
        logger.info(
            "  candidate score=%d text=%r at (%d,%d) in_modal=%s in_nav=%s in_form=%s",
            c["score"], c["text"], c["x"], c["y"],
            c["in_modal"], c["in_nav"], c["in_form"],
        )

    # Pre-check balances safety vs false-rejects:
    #  - NO candidates at all:  warn and proceed. Adapter may use platform-
    #    specific selectors our text-scorer doesn't know about (Greenhouse,
    #    Lever, Ashby have their own #submit-button etc.), or the button may
    #    be icon-only / non-English.
    #  - At least one candidate OUTSIDE nav: proceed; adapter has a legit
    #    target available. If it picks the wrong one, the post-submit popup
    #    check is the final gate.
    #  - ALL candidates inside nav (hard gate): refuse. There is no form-
    #    scoped submit button visible. Clicking any of these navigates away
    #    without submitting, and on non-YC the modal closing could look like
    #    a successful submission via input-drop.
    winner = audit["winner"]
    non_nav_candidates = [c for c in submit_candidates if not c["in_nav"]]
    if not submit_candidates:
        logger.warning(
            "Submit pre-check: no text-matched candidate found. Adapter may "
            "still locate the submit button via platform-specific selectors."
        )
    elif not non_nav_candidates:
        # All candidates are in the top nav — no form submit button visible.
        raise RuntimeError(
            f"Submit pre-check: all {len(submit_candidates)} submit-text "
            f"candidate(s) are in navigation "
            f"({', '.join(repr(c['text']) for c in submit_candidates[:3])}). "
            f"No valid form submit button visible — refusing to proceed. "
            f"The application form may not be open, or the user is logged out."
        )
    else:
        logger.info(
            "Submit target likely: %r at (%d,%d) score=%d — delegating to adapter.submit()",
            non_nav_candidates[0]["text"], non_nav_candidates[0]["x"],
            non_nav_candidates[0]["y"], non_nav_candidates[0]["score"],
        )
        if winner and winner["in_nav"]:
            # Top-scored is in nav but at least one non-nav exists. Note
            # this discrepancy; the adapter will usually prefer the in-form
            # one via its selectors. If it doesn't, the popup gate catches it.
            logger.warning(
                "Top text-matched candidate is in nav (%r); expecting adapter "
                "to pick non-nav candidate %r instead",
                winner["text"], non_nav_candidates[0]["text"],
            )

    await adapter.submit(page)
    audit["click_fired"] = True

    from applicator.human_behavior import random_delay
    await random_delay(2, 4)

    # Post-click state check: did the click actually register? A real click on
    # a submit button usually triggers some observable change: the button
    # disables itself / shows a spinner / form becomes aria-busy / request
    # in-flight. If NONE of these happen, the click likely hit a no-op.
    _POST_CLICK_STATE_JS = """() => {
        const disabledVisible = Array.from(
            document.querySelectorAll('button:disabled, input:disabled')
        ).filter(el => el.offsetParent !== null).length;
        const busy = document.querySelectorAll('[aria-busy="true"]').length;
        const spinners = Array.from(document.querySelectorAll(
            '.spinner, [class*="spinner"], [class*="loading"], .loader, [class*="loader"]'
        )).filter(el => el.offsetParent !== null).length;
        return {
            disabled_visible: disabledVisible,
            aria_busy_count: busy,
            spinner_count: spinners,
        };
    }"""
    try:
        audit["post_click_state"] = await page.evaluate(_POST_CLICK_STATE_JS)
    except Exception as exc:
        audit["post_click_state"] = {"error": str(exc)}
    logger.info("Submit post-click state: %s", audit["post_click_state"])

    # ── Extra verification: poll for a success popup/modal ─────────────────
    # This is the definitive signal on YC and many ATS platforms. A real
    # submit triggers a network POST → server responds → client renders a
    # confirmation modal. Without this modal, the form may have just closed
    # from validation error / JS quirk with NO actual submission.
    # Poll up to ~10s because the modal can take a few seconds to render
    # after the network round-trip.
    is_yc_domain = "ycombinator.com" in pre_submit_url or "workatastartup.com" in pre_submit_url
    success_popup_found = False
    success_popup_text = ""
    # Keywords that reliably indicate a real submission confirmation popup.
    # Kept as full phrases so we don't match unrelated page copy.
    _POPUP_PHRASES = [
        "thank you for applying",
        "application has been received",
        "your application to",          # "Your application to {company} has been received"
        "application was received",
        "application was sent",
        "we've received your application",
        "we have received your application",
        "application submitted successfully",
        "successfully submitted your application",
        "thanks for applying",
        "thanks for your application",
    ]
    # Buttons that appear in post-submit modals
    _POPUP_BUTTON_TEXTS = [
        "finish your profile",   # YC / WorkAtAStartup
        "view other jobs",
        "browse more jobs",
    ]
    _POPUP_PROBE_JS = """(phrases, buttonTexts) => {
        // Return ALL matches (not first) so the Python side can diff as sets.
        // For dialogs, return a signature per success-carrying dialog (sorted
        // joined phrases) so a same-count dialog SWAP — e.g. a widget with
        // phrase X closes while a confirmation modal with phrase Y opens —
        // still produces a detectable diff at the signature-set level.
        const lcText = (document.body && document.body.innerText || '').toLowerCase();
        const matchedPhrases = phrases.filter(p => lcText.includes(p));

        const dialogs = document.querySelectorAll(
            '[role="dialog"], [aria-modal="true"], .modal, .modal-dialog, .popup, .ReactModal__Content'
        );
        const dialogSignatures = [];   // one entry per visible success-carrying dialog
        let firstDialogText = '';
        for (const d of dialogs) {
            if (d.offsetParent === null) continue;
            const t = (d.innerText || '').toLowerCase();
            const matches = phrases.filter(p => t.includes(p));
            if (matches.length > 0) {
                // Signature = sorted-joined success phrases this dialog contains.
                // Stable across dynamic content (timestamps, counts) because
                // it depends only on which phrase family the dialog matches.
                const sig = matches.slice().sort().join('|');
                dialogSignatures.push(sig);
                if (!firstDialogText) firstDialogText = t.slice(0, 500);
            }
        }

        // Collect ALL matching button texts (not first). Use a Set to de-dupe.
        const matchedButtonsSet = new Set();
        document.querySelectorAll('a, button, [role="button"]').forEach(el => {
            if (el.offsetParent === null) return;
            const bt = (el.innerText || el.textContent || '').toLowerCase().trim();
            for (const b of buttonTexts) {
                if (bt === b || bt.startsWith(b)) {
                    matchedButtonsSet.add(b);
                    break;
                }
            }
        });

        return {
            matched_phrases: matchedPhrases,
            dialog_signatures: dialogSignatures,
            first_dialog_text: firstDialogText,
            matched_buttons: Array.from(matchedButtonsSet),
        };
    }"""
    # Track apply-button transition as a parallel success signal. Start of loop
    # captures pre-state; each poll re-checks. Transition "Apply" → "Applied"
    # is sufficient to confirm submission on YC's Reach-Out flow (no popup).
    apply_button_transitioned = False
    audit["apply_buttons_pre"] = pre_submit_apply_buttons

    # Diff-baseline: snapshot which popup phrases/buttons/dialogs already
    # exist on the page BEFORE submit. Only matches that are NEW after
    # submit count as success signals. Use full sets of matches (not
    # first-match) so a pre-existing phrase doesn't mask a newly-appearing
    # different phrase in the same family.
    try:
        pre_popup = await page.evaluate(
            _POPUP_PROBE_JS, [_POPUP_PHRASES, _POPUP_BUTTON_TEXTS]
        )
    except Exception:
        pre_popup = None
    from collections import Counter
    pre_popup_phrases = set((pre_popup or {}).get("matched_phrases") or [])
    pre_popup_buttons = set((pre_popup or {}).get("matched_buttons") or [])
    # Counter (not set) because the same signature can legitimately appear in
    # multiple dialogs. We need to detect both "new kind of signature" and
    # "extra copy of an existing signature" as success signals.
    pre_dialog_sig_counter = Counter((pre_popup or {}).get("dialog_signatures") or [])
    audit["popup_pre"] = {
        "phrases": sorted(pre_popup_phrases),
        "buttons": sorted(pre_popup_buttons),
        "dialog_signatures": dict(pre_dialog_sig_counter),
    }
    # Snapshot body text keyword presence pre-submit too, so the later
    # `has_success_text` check in the main decision block can diff against it.
    _BODY_TEXT_JS = (
        "() => (document.body && document.body.innerText || '').toLowerCase().slice(0, 3000)"
    )
    _SUCCESS_KEYWORDS = [
        "thank you", "thanks for applying", "application received",
        "application submitted", "we received your", "we'll be in touch",
        "we will be in touch", "successfully submitted", "application complete",
        "we've received", "you've successfully applied", "application has been received",
        "your application was sent", "submission received",
    ]
    try:
        pre_page_text = await page.evaluate(_BODY_TEXT_JS)
    except Exception:
        pre_page_text = ""
    pre_success_keywords = {k for k in _SUCCESS_KEYWORDS if k in pre_page_text}
    audit["pre_success_keywords"] = list(pre_success_keywords)
    if pre_success_keywords:
        logger.warning(
            "Pre-submit body already contains success-keywords: %s — will "
            "require NEW keyword match post-submit",
            sorted(pre_success_keywords),
        )
    if pre_popup_phrases or pre_popup_buttons or pre_dialog_sig_counter:
        logger.warning(
            "Pre-submit already contains popup-like signals — will require NEW "
            "matches post-submit. phrases=%s buttons=%s dialog_sigs=%s",
            sorted(pre_popup_phrases), sorted(pre_popup_buttons),
            dict(pre_dialog_sig_counter),
        )

    # Poll up to 10s (every 1s)
    for _attempt in range(10):
        try:
            probe = await page.evaluate(
                _POPUP_PROBE_JS, [_POPUP_PHRASES, _POPUP_BUTTON_TEXTS]
            )
        except Exception:
            probe = None

        if probe:
            # Diff: accept ONLY signals that weren't present pre-submit.
            post_phrases = set(probe.get("matched_phrases") or [])
            post_buttons = set(probe.get("matched_buttons") or [])
            post_dialog_sig_counter = Counter(
                probe.get("dialog_signatures") or []
            )
            new_phrases = post_phrases - pre_popup_phrases
            new_buttons = post_buttons - pre_popup_buttons
            # Multiset diff: captures BOTH (a) a brand-new signature, and
            # (b) an extra occurrence of an existing signature. Handles the
            # same-count dialog-replacement case: pre {"A": 1}, post {"B": 1}
            # → diff = {"B": 1} → new signature detected.
            new_dialog_sig_counter = post_dialog_sig_counter - pre_dialog_sig_counter
            dialog_new = bool(new_dialog_sig_counter)

            if dialog_new or new_buttons:
                success_popup_found = True
                if dialog_new:
                    success_popup_text = (
                        probe.get("first_dialog_text")
                        or f"new_dialog_sigs:{dict(new_dialog_sig_counter)}"
                    )
                else:
                    success_popup_text = f"button:{sorted(new_buttons)}"
                audit["popup_detected"] = True
                audit["popup_text"] = success_popup_text[:500]
                audit["popup_new"] = {
                    "phrases": sorted(new_phrases),
                    "buttons": sorted(new_buttons),
                    "new_dialog_signatures": dict(new_dialog_sig_counter),
                }
                logger.info(
                    "New success popup detected (new_dialog_sigs=%s, new_buttons=%s)",
                    dict(new_dialog_sig_counter),
                    sorted(new_buttons),
                )
                break
            if new_phrases and not is_yc_domain:
                # On non-YC domains, a new body phrase match is also acceptable.
                success_popup_found = True
                success_popup_text = f"phrase:{sorted(new_phrases)}"
                audit["popup_detected"] = True
                audit["popup_text"] = success_popup_text
                audit["popup_new"] = {
                    "phrases": sorted(new_phrases),
                    "buttons": sorted(new_buttons),
                    "new_dialog_signatures": {},
                }
                logger.info(
                    "New success phrases detected (non-YC): %s",
                    sorted(new_phrases),
                )
                break

        # Apply-button transition probe (parallel to popup probe). Use count-
        # based diff so a page with 'Applied' badges on sibling jobs doesn't
        # produce a false positive — we require apply-count to DROP and
        # applied-count to INCREASE.
        if had_apply_button:
            try:
                post_apply = await page.evaluate(_APPLY_BUTTON_STATE_JS)
            except Exception:
                post_apply = []
            post_apply_count = sum(
                1 for b in post_apply if _is_apply_state(b["lower"])
            )
            post_applied_count = sum(
                1 for b in post_apply if b["lower"] == "applied"
            )
            apply_dropped = post_apply_count < pre_apply_count
            applied_increased = post_applied_count > pre_applied_count
            if apply_dropped and applied_increased:
                apply_button_transitioned = True
                audit["apply_buttons_post"] = post_apply
                audit["apply_counts"] = {
                    "pre_apply": pre_apply_count,
                    "pre_applied": pre_applied_count,
                    "post_apply": post_apply_count,
                    "post_applied": post_applied_count,
                }
                logger.info(
                    "Apply→Applied transition: apply %d→%d, applied %d→%d",
                    pre_apply_count, post_apply_count,
                    pre_applied_count, post_applied_count,
                )
                break
        import asyncio as _asyncio
        await _asyncio.sleep(1)
    if not apply_button_transitioned and had_apply_button:
        # Capture final state even if it didn't transition, for audit.
        try:
            audit["apply_buttons_post"] = await page.evaluate(_APPLY_BUTTON_STATE_JS)
        except Exception:
            audit["apply_buttons_post"] = []

    # Multi-signal submission verification. A real submit typically shows AT
    # LEAST ONE of:
    #   (a) Success text ("thank you", "application received", etc.)
    #   (b) URL changed to a confirmation page (navigation / redirect)
    #   (c) Visible-input count dropped dramatically vs baseline (form gone)
    #   (d) Page/context navigated and evaluate throws
    # We require (a) OR (d) OR ((b OR c) with input drop).
    # For YC domains, we REQUIRE `success_popup_found` (the "Thank you for
    # applying" modal). Input-drop is not enough on YC — the form modal can
    # close from a JS error with no actual submission.
    submission_confirmed = False
    post_submit_visible = pre_submit_visible  # default so logs aren't misleading
    try:
        post_submit_visible = await page.evaluate(_VISIBLE_INPUTS_JS)
        post_submit_url = page.url
        page_text = await page.evaluate(
            "() => (document.body && document.body.innerText || '').toLowerCase().slice(0, 3000)"
        )

        # Diff against pre-submit snapshot: only NEW keywords count as a
        # success signal. A job description that mentions "thank you for..."
        # should not constantly trigger has_success_text=True.
        post_success_keywords = {k for k in _SUCCESS_KEYWORDS if k in page_text}
        new_success_keywords = post_success_keywords - pre_success_keywords
        has_success_text = bool(new_success_keywords)
        if has_success_text:
            logger.info("New success keywords appeared: %s", sorted(new_success_keywords))

        url_changed = post_submit_url != pre_submit_url
        # Input-drop ratio vs baseline; guards div-by-zero.
        if pre_submit_visible > 0:
            input_drop_ratio = (pre_submit_visible - post_submit_visible) / pre_submit_visible
        else:
            input_drop_ratio = 0.0
        big_input_drop = input_drop_ratio >= 0.7

        # Strongest signal: explicit success popup detected in the poll above.
        if success_popup_found:
            submission_confirmed = True
            audit["final_verdict"] = "popup_confirmed"
        elif apply_button_transitioned:
            # YC's Reach-Out flow doesn't show a popup — success signal is
            # the hero button flipping from "Apply" to "Applied".
            submission_confirmed = True
            audit["final_verdict"] = "apply_button_transition"
        elif is_yc_domain:
            # YC domain without EITHER signal (popup or Apply→Applied) is a
            # failure. The form modal can close silently on JS errors without
            # a real submission happening.
            audit["final_verdict"] = "yc_no_confirmation"
            logger.error(
                "YC submit failed: no popup AND no Apply→Applied transition. "
                "inputs %d→%d (drop %.0f%%), url_changed=%s, has_success_text=%s, "
                "had_apply_button=%s",
                pre_submit_visible, post_submit_visible,
                input_drop_ratio * 100, url_changed, has_success_text,
                had_apply_button,
            )
        elif has_success_text:
            submission_confirmed = True
            audit["final_verdict"] = "success_text"
        elif url_changed and post_submit_visible < pre_submit_visible:
            # URL changed AND some inputs are gone — navigated to a different page.
            # Further require the new URL to look confirmation-ish OR be a
            # cross-origin redirect (common with Greenhouse/Lever → employer
            # site). If URL just changed to /login or similar, that's a failure.
            post_url_lower = post_submit_url.lower()
            success_url_patterns = [
                "thank", "success", "applied", "received",
                "confirmation", "submitted", "complete",
            ]
            if any(p in post_url_lower for p in success_url_patterns):
                submission_confirmed = True
                audit["final_verdict"] = "url_changed_to_success_path"
            else:
                audit["final_verdict"] = "url_changed_no_success_path"
                logger.error(
                    "URL changed to %s but not a success-looking path — FAILED",
                    post_submit_url,
                )
        elif big_input_drop:
            # 70%+ of inputs vanished in-place. Dangerous alone: a Close/
            # Cancel button could close the modal and produce the same drop
            # with NO actual submission. Require at least one corroborating
            # signal.
            if has_success_text or url_changed:
                submission_confirmed = True
                audit["final_verdict"] = "big_input_drop_corroborated"
            else:
                audit["final_verdict"] = "big_input_drop_uncorroborated"
                logger.error(
                    "Input drop %.0f%% but no success text and no URL change — "
                    "likely a modal close, not a submission. FAILED.",
                    input_drop_ratio * 100,
                )
        else:
            audit["final_verdict"] = "no_signals"
            logger.error(
                "Submit failed: no success signals. "
                "inputs %d→%d (drop %.0f%%), url_changed=%s, has_success_text=%s",
                pre_submit_visible, post_submit_visible,
                input_drop_ratio * 100, url_changed, has_success_text,
            )
    except Exception as exc:
        # Any exception here used to be treated as success ("page navigated
        # away"), but that's a false-positive risk: the exception may be a
        # transient JS eval error, a frame detach unrelated to submission,
        # or the browser/context being closed for reasons other than a
        # successful submit. Never auto-record in the exception path. Instead,
        # try the URL-only signal (page.url doesn't require evaluate) and
        # require BOTH navigation AND a success-looking path before confirming.
        logger.warning(
            "Post-submit evaluate failed: %s (%s) — falling back to URL-only signal",
            exc, type(exc).__name__,
        )
        try:
            nav_url = page.url
        except Exception:
            # Context truly unreadable — can't confirm anything. Refuse to
            # record, operator can re-run or verify manually.
            logger.error(
                "Post-submit: page.url unreadable — treating as FAILED to "
                "avoid false-positive application record"
            )
            nav_url = None

        if apply_button_transitioned:
            # Button transition was already detected in the polling loop; even
            # though evaluate failed now, we have our success signal.
            submission_confirmed = True
            audit["final_verdict"] = "apply_button_transition_eval_error"
        elif is_yc_domain:
            # YC's two success signals (popup + Apply→Applied transition)
            # already had 10s to fire. If neither did and eval now throws,
            # that's a failure.
            audit["final_verdict"] = "yc_eval_error_no_confirmation"
            logger.error(
                "YC post-submit eval failed and no popup / Apply→Applied "
                "detected — treating as FAILED to avoid false-positive record"
            )
        elif nav_url and nav_url != pre_submit_url:
            url_lower = nav_url.lower()
            success_url_patterns = [
                "thank", "success", "applied", "received",
                "confirmation", "submitted", "complete",
            ]
            if any(p in url_lower for p in success_url_patterns):
                logger.info(
                    "Submission confirmed via URL signal despite eval error: %s",
                    nav_url,
                )
                submission_confirmed = True
                audit["final_verdict"] = "url_pattern_fallback"
            else:
                audit["final_verdict"] = "url_changed_no_pattern"
                logger.error(
                    "URL changed to %s but no success pattern matched — "
                    "treating as FAILED (will not record)", nav_url,
                )
        else:
            audit["final_verdict"] = "eval_error_no_nav"
        # else: same URL or unreadable → submission_confirmed stays False

    # Screenshot the confirmation page (best-effort — page may be closed or
    # navigated if we took the exception path above).
    try:
        confirmation_screenshot = await adapter.screenshot_confirmation(page)
    except Exception as exc:
        logger.warning("Could not screenshot confirmation: %s", exc)
        confirmation_screenshot = None

    if not submission_confirmed:
        # Clean up without recording — submission failed
        context = result["context"]
        try:
            await context.close()
        except Exception:
            pass
        pool = result.get("pool")
        if pool:
            pool.release_persistent_context()
        return {
            "submitted": False,
            "error": (
                "No submission-confirmation popup detected (expected 'Thank you for "
                "applying' or similar). Submission likely failed due to validation "
                "error, unsolved CAPTCHA, or silent JS error. Application NOT recorded."
            ),
            "confirmation_screenshot": confirmation_screenshot,
            "audit": audit,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    # Record the application ONLY after confirmed success
    record_application(
        url=result.get("url", ""),
        company=result.get("company_name", ""),
        role=result.get("role_title", ""),
    )
    logger.info("Application recorded — verdict: %s", audit["final_verdict"])

    # Phase-2 DAO enrichment: patch verdict + screenshots + register artifacts
    # onto the application row that record_application() just created via the
    # DAO mirror in dedup_filter.record_applied. Non-fatal — never aborts.
    try:
        sys.path.insert(0, str(_JOB_SEARCH_DIR))
        from db import store
        app = store.get_application_by_url(result.get("url", ""))
        if app:
            store.update_application(
                app["id"],
                verdict=audit.get("final_verdict"),
                verdict_detail=json.dumps(audit, default=str)[:8000],
                screenshot_post=confirmation_screenshot or None,
            )
            # Also stash the pre-submit screenshot path (column screenshot_pre)
            if result.get("screenshot"):
                conn = store.get_db()
                try:
                    conn.execute(
                        "UPDATE applications SET screenshot_pre=? WHERE id=?",
                        (result["screenshot"], app["id"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
            # Register the artifacts: resume, cover letter, screenshots
            for kind, key in [
                ("resume", "resume_pdf"),
                ("cover_letter", "cover_letter_pdf"),
                ("screenshot", "screenshot"),
            ]:
                path_val = result.get(key)
                if path_val:
                    store.register_artifact(
                        kind=kind, path=path_val,
                        application_id=app["id"],
                        company_id=app["company_id"],
                    )
            if confirmation_screenshot:
                store.register_artifact(
                    kind="screenshot", path=confirmation_screenshot,
                    application_id=app["id"], company_id=app["company_id"],
                    metadata={"phase": "post_submit"},
                )
        # Phase 4: DB is now authoritative — regenerate applications.md from it
        store.regenerate_tracker_md()
    except Exception as e:
        logger.warning("DAO verdict enrichment failed (non-fatal): %s", e)

    # Learn from user edits (non-fatal — never abort a submitted application)
    try:
        from applicator.answer_learning import learn_from_edits
        original = result.get("original_answers", {})
        submitted = result.get("direct_answers", {})
        if original and submitted:
            learn_from_edits(
                original, submitted,
                result.get("questions", []),
                result.get("company_name", ""),
                result.get("role_title", ""),
            )
    except Exception as e:
        logger.warning("Answer learning failed (non-fatal): %s", e)

    # Clean up
    context = result["context"]
    try:
        await context.close()
    except Exception:
        pass
    pool = result.get("pool")
    if pool:
        pool.release_persistent_context()

    return {
        "submitted": True,
        "confirmation_screenshot": confirmation_screenshot,
        "audit": audit,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def cancel_apply(result: dict) -> None:
    """Clean up browser resources when user cancels."""
    context = result.get("context")
    if context:
        try:
            await context.close()
        except Exception:
            pass
    pool = result.get("pool")
    if pool:
        pool.release_persistent_context()
    logger.info("Application cancelled — browser closed")
