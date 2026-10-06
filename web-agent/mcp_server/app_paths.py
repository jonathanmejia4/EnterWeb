"""Cross-platform data/cache directory resolution for the enterjobs runtime + the
stealth-browser MCP.

In the dev repo, mutable state has always lived in `job-search/.session_cache/`
(cookies, fingerprint, skills cache, arsenal outbox, tabs). A packaged desktop/CLI
install has no repo dir to write into, so it must use a per-OS app-data directory
instead. This module is the single source of truth for that base path.

Resolution order (first match wins):
  1. ENTERJOBS_DATA_DIR env var — explicit override. The packaged CLI sets this on
     first run; tests set it for isolation.
  2. The repo's existing `job-search/.session_cache/` — if it already exists, keep
     using it (dev backward-compat: your cookies/login are not disturbed).
  3. Per-OS app-data dir (packaged install with no repo cache):
       macOS   ~/Library/Application Support/EnterJobs
       Windows %APPDATA%/EnterJobs   (fallback ~/AppData/Roaming/EnterJobs)
       Linux   $XDG_CONFIG_HOME/EnterJobs  (fallback ~/.config/EnterJobs)
"""
import os
import re
import sys
from datetime import date
from pathlib import Path

_APP_NAME = "EnterJobs"
_REPO_JOB_SEARCH = Path(__file__).resolve().parents[1]  # job-search/
_REPO_SESSION_CACHE = _REPO_JOB_SEARCH / ".session_cache"
_REPO_DB = _REPO_JOB_SEARCH / "jobsearch.db"

# The per-OS app-data rule lives in the host layer (web-agent/hosts), which is
# the only place in web-agent/ allowed to name an OS. This module is imported
# both as `app_paths` and as `mcp_server.app_paths`, so put web-agent on the
# path before importing it.
if str(_REPO_JOB_SEARCH) not in sys.path:
    sys.path.insert(0, str(_REPO_JOB_SEARCH))
from hosts import resolve as _resolve_host

_host = _resolve_host()


def _platform_data_dir() -> Path:
    """Per-OS app-data dir. (host: ~/Library/Application Support on macOS,
    %APPDATA% on Windows, $XDG_CONFIG_HOME on Linux.)"""
    return _host.platform_data_dir(_APP_NAME)


def data_dir() -> Path:
    """The base writable directory for all enterjobs runtime state (the cache root)."""
    override = os.environ.get("ENTERJOBS_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if _REPO_SESSION_CACHE.exists():
        return _REPO_SESSION_CACHE
    return _platform_data_dir()


def cache_dir(*parts: str) -> Path:
    """data_dir()/<parts...> as a DIRECTORY, created if missing. Use for subdirs
    like cache_dir('skills_cache') or cache_dir('arsenal_outbox')."""
    d = data_dir().joinpath(*parts)
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    """Resolve the SQLite path (the single source of truth; db.store delegates here):

      1. JOBSEARCH_DB env  → explicit override (the developer flag — point anywhere).
      2. repo jobsearch.db EXISTS → use it (the owner's existing DB; never disrupted, no flag needed).
      3. else (fresh / packaged product install — no repo DB) → per-user app-data
         (data_dir()/jobsearch.db), so every install gets its OWN DB, auto-created.

    Packaging excludes *.db, so a shipped app hits case 3 → a clean per-user DB; the dev hits case 2
    (or sets JOBSEARCH_DB). Same schema either way.

    D1 (ENTERJOBS_DB_PATH_GUARD, default-on): if the resolved path falls under profile_dir()
    (the field bug — on some Windows packaged installs db_path() resolved into the profile subdir
    instead of the canonical data_dir root), warn loudly and self-correct to data_dir()/jobsearch.db.
    Guard is skipped only when ENTERJOBS_DB_PATH_GUARD=0 (explicit opt-out)."""
    import logging as _logging
    _db_logger = _logging.getLogger(__name__)

    override = os.environ.get("JOBSEARCH_DB")
    if override:
        candidate = Path(override)
    elif _REPO_DB.exists():
        candidate = _REPO_DB
    else:
        candidate = data_dir() / "jobsearch.db"

    # D1 guard: detect profile/-subdir resolution and self-correct.
    # Default-ON; bypass only with explicit ENTERJOBS_DB_PATH_GUARD=0.
    _guard_on = os.environ.get("ENTERJOBS_DB_PATH_GUARD", "1") not in ("0", "false", "False", "")
    if _guard_on:
        try:
            _pd = profile_dir()
            # Check if the resolved path is under profile_dir — that's the wrong subtree.
            # (is_relative_to is Python 3.9+; use try/except for 3.8 compat)
            try:
                candidate.relative_to(_pd)
                _is_under_profile = True
            except ValueError:
                _is_under_profile = False

            if _is_under_profile:
                _corrected = data_dir() / "jobsearch.db"
                _db_logger.warning(
                    "D1 db-path-guard: db resolved under profile/ (%s) — "
                    "self-correcting to canonical data_dir path (%s). "
                    "Root cause: ENTERJOBS_DATA_DIR not pinned before MCP subprocess spawn "
                    "(fixed in agent_runtime._mcp_env). Set ENTERJOBS_DB_PATH_GUARD=0 to suppress.",
                    candidate, _corrected,
                )
                print(
                    f"[enterjobs-db] WARNING D1: db path was under profile/ ({candidate}) — "
                    f"self-corrected to {_corrected}",
                    flush=True,
                )
                return _corrected
        except Exception:
            pass  # guard failure is never fatal — return candidate as resolved

    return candidate


def screenshots_dir() -> Path:
    """Writable per-user screenshots dir (created if missing) under data_dir() — repo
    .session_cache in dev, app-data when packaged."""
    d = data_dir() / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def tailor_progress_path() -> Path:
    """Absolute path of the per-run resume-tailor progress JSONL file.

    SHARED CONTRACT (resume_tailor.py appends one JSON line per finished candidate,
    main.js is the SOLE authority for the value and sets it via env BEFORE spawn,
    stealth_browser.py passes it through into the tailor-menu child env):

      1. ENTERJOBS_TAILOR_PROGRESS env → trust it VERBATIM (the runtime never
         second-guesses the path main.js chose; this is the packaged/IPC path).
      2. else (dev/CLI — env UNSET) → fall back to this resolver:
         data_dir()/tailor_runs/<pid>.jsonl, creating the tailor_runs dir.
    """
    override = os.environ.get("ENTERJOBS_TAILOR_PROGRESS")
    if override:
        return Path(override)
    d = data_dir() / "tailor_runs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{os.getpid()}.jsonl"


def tailor_result_path() -> Path:
    """Absolute path of the per-run resume-tailor RESULT JSON (the final scored-menu
    payload), sibling to the progress JSONL.

      1. ENTERJOBS_TAILOR_RESULT env → trust it VERBATIM (main.js authority).
      2. else (dev/CLI) → data_dir()/tailor_runs/<pid>.result.json, creating the dir.
    """
    override = os.environ.get("ENTERJOBS_TAILOR_RESULT")
    if override:
        return Path(override)
    d = data_dir() / "tailor_runs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{os.getpid()}.result.json"


# ── Per-user PROFILE root — user-OWNED data, distinct from the cache root AND from code ──────
#
# DATA-ISOLATION CONTRACT (so an app UPDATE never destroys the user's stuff):
#   • CODE lives read-only in the app bundle (resolved via Path(__file__)). An update REPLACES it.
#   • USER DATA lives OUTSIDE the bundle and is NEVER touched by an update:
#       - the SQLite DB + caches → data_dir() (cookies, skills_cache, arsenal, chrome_profile, db)
#       - the profile the user edits / setup-profile writes → profile_dir() (below)
#   electron-updater (Squirrel.Mac / NSIS / AppImage) only swaps the bundle, so anything under
#   data_dir()/profile_dir() survives every update.
#
# Profile files: config.yml, preferences.yml, profile_answers.yml, VERIFIED_FACTS.md,
# role_preferences.yml, geo_allowlist.yml, personas.yml, voice/, portfolio/,
# resume-builder/profile_data.yml — everything setup-profile / setup-from-resume create or edit.
def profile_dir() -> Path:
    """The per-user profile root.
      1. ENTERJOBS_PROFILE_DIR env → explicit (the packaged runtime sets this to a writable app-data
         path; tests set it for isolation).
      2. repo job-search dir if it already holds a config.yml → dev/owner, undisturbed.
      3. else per-OS app-data /EnterJobs/profile (packaged install — writable + update-safe).
    """
    override = os.environ.get("ENTERJOBS_PROFILE_DIR")
    if override:
        return Path(override).expanduser()
    if (_REPO_JOB_SEARCH / "config.yml").exists():
        return _REPO_JOB_SEARCH
    return _platform_data_dir() / "profile"


def profile_path(*parts: str) -> Path:
    """The canonical absolute location of a per-user data file: profile_dir()/<parts...>.

    Use this instead of repo-relative paths (`Path(__file__).parent.parent / "config.yml"`) for the
    user-owned files — config.yml, preferences.yml, profile_answers.yml, role_preferences.yml,
    geo_allowlist.yml, VERIFIED_FACTS.md. In dev profile_dir() == the repo job-search dir, so this
    resolves identically; in the packaged app it points at the writable per-user profile (the repo
    dir doesn't exist), which is why repo-relative reads silently fail on installs."""
    return profile_dir().joinpath(*parts)


def apply_queue_path() -> Path:
    """The review/apply queue file (.apply_queue.json) under profile_dir() — repo in dev, app-data
    when packaged. Read/written by the dedup filter, the loop intelligence, /review-queue, and the
    digest sender; repo-relative would split the queue across a nonexistent dir on installs."""
    return profile_dir() / ".apply_queue.json"


def applications_md_path() -> Path:
    """The applications tracker markdown (tracker/applications.md) under profile_dir() — repo in
    dev, app-data when packaged. Read/written by the tracker; repo-relative would point at a
    nonexistent dir on installs."""
    return profile_dir() / "tracker" / "applications.md"


def apply_log_path() -> Path:
    """The apply-log JSON (.apply_log.json) under profile_dir() — repo in dev, app-data when
    packaged."""
    return profile_dir() / ".apply_log.json"


def pipeline_data_dir() -> Path:
    """The scanner pipeline data dir (scanner/data) under profile_dir() — repo in dev, app-data
    when packaged."""
    return profile_dir() / "scanner" / "data"


def config_path() -> Path:
    """The canonical config.yml location (profile_dir()/config.yml) — repo in dev, app-data when
    packaged."""
    return profile_path("config.yml")


def user_layouts_dir() -> Path:
    """Writable per-user résumé-layout dir (created if missing).

    The bundled `resume-builder/layouts/` ships read-only inside the app bundle, so a packaged
    install CANNOT write the user's captured "Exact" replica or the synthesized "Combined" CSS
    there. Those user-specific layouts live HERE instead, and generate_resume's `--layout`
    resolution searches this dir BEFORE the bundled layouts/. In dev (repo profile) this resolves
    under job-search/, so behavior is identical. Survives app updates (under profile_dir())."""
    d = profile_dir() / "resume-builder" / "layouts"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ── Per-APPLICATION run-dir — canonical disk handoff between v2 apply nodes ──────────────────
#
# EnterJobs v2 decomposes the monolithic apply skill into callable nodes that hand off artifacts
# through DISK using a canonical per-application run-dir with FIXED file names (instead of each
# node choosing its own slugged/timestamped path and threading it through stdout). run_key()
# derives the stable app_key from (company, date); run_dir() resolves+creates the dir; and
# run_artifact() returns a fixed leaf path inside it. Mirrors the tailor_*_path() idiom above:
# an env override wins, else a resolver under the cache root (data_dir()).

# The exact set of allowed fixed leaf names an apply run hands off between nodes.
RUN_ARTIFACTS = frozenset({
    "jd.txt",
    "resume.pdf",
    "resume.docx",
    "cover.md",
    "cover.pdf",
    "cover.critic.json",
    "evaluation.md",
    "recruiter.json",
})


def _slugify(text: str) -> str:
    """lowercase, collapse every run of non-alphanumerics to a single '-', strip leading/trailing
    '-'. Used to turn a company name into a filesystem-safe app_key stem."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def run_key(company: str, date: str | None = None) -> str:
    """Return a stable per-application `app_key` = `<company-slug>_<YYYY-MM-DD>`.

    The company is slugified (lowercase, non-alphanumeric → single '-', trimmed). If `date` is
    None, today's LOCAL date is used. This key is the stable handle every v2 apply node uses to
    resolve the shared run-dir, so the same (company, date) always maps to the same directory."""
    day = date if date else _today_str()
    return f"{_slugify(company)}_{day}"


def _today_str() -> str:
    """Today's local date as YYYY-MM-DD."""
    return date.today().isoformat()


def run_dir(app_key: str) -> Path:
    """The per-application run-dir (created if missing; idempotent — safe to call repeatedly).

      1. ENTERJOBS_RUN_DIR env → use `<override>/<app_key>` (the packaged/IPC path main.js chose).
      2. else → cache_dir('runs', app_key), i.e. data_dir()/runs/<app_key> (repo .session_cache
         in dev, app-data when packaged).
    """
    override = os.environ.get("ENTERJOBS_RUN_DIR")
    if override:
        d = Path(override).expanduser() / app_key
        d.mkdir(parents=True, exist_ok=True)
        return d
    return cache_dir("runs", app_key)


def run_artifact(app_key: str, name: str) -> Path:
    """Return run_dir(app_key)/<name> for a FIXED leaf name (see RUN_ARTIFACTS).

    `name` must be one of the canonical RUN_ARTIFACTS leaf names; a ValueError is raised otherwise
    so a typo'd handoff filename fails loudly instead of silently splitting the run across two
    files. Creates the run-dir as a side effect (via run_dir)."""
    if name not in RUN_ARTIFACTS:
        raise ValueError(
            f"unknown run artifact {name!r}; allowed names: {sorted(RUN_ARTIFACTS)}"
        )
    return run_dir(app_key) / name
