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
       Windows %APPDATA%\EnterJobs   (fallback ~/AppData/Roaming/EnterJobs)
       Linux   $XDG_CONFIG_HOME/EnterJobs  (fallback ~/.config/EnterJobs)
"""
import os
import sys
from pathlib import Path

_APP_NAME = "EnterJobs"
_REPO_JOB_SEARCH = Path(__file__).resolve().parents[1]  # job-search/
_REPO_SESSION_CACHE = _REPO_JOB_SEARCH / ".session_cache"


def _platform_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / _APP_NAME
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / _APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / _APP_NAME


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
