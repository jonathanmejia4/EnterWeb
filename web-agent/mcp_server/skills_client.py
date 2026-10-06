"""Skills API client + local cache for the job-search MCP.

Fetches a skill's markdown from the enterjobs Skills API per task — the moat: the
orchestration blueprint is server-served (and auth-gated), not shipped statically.
A local TTL cache means a server outage degrades to the last cached copy.

Skills can be large (the /go skill is ~86KB), which exceeds the MCP tool-result size
cap — so this tool does NOT return the body. It caches the skill to a clean .md file
and returns {name, version, source, path, length, preview}; the caller then Read()s
`path` to load the full skill (Read chunks large files fine).

Cache layout (.session_cache/skills_cache/):
  <name>.md    — the raw skill markdown (what the agent Reads)
  <name>.json  — metadata {version, fetched_at} for TTL + version checks

Phase 11 — EPHEMERAL mode (the moat's real leverage): when ENTERJOBS_EPHEMERAL_SKILLS is on
(default ON in a frozen/packaged build, OFF in dev) the fetched skill is written to a
per-PROCESS secure temp dir instead of skills_cache/, with NO .json metadata, NO TTL reuse and
NO stale-cache fallback — every run re-fetches from the server, and the temp is wiped on
process exit (atexit) plus eagerly by the runtime right after it folds the skill into the
system prompt. So a shipped install leaves no .md on disk to harvest. See `_ephemeral_on`.

Config (env, with fallbacks to the enterleads auth helpers):
  ENTERJOBS_API_URL (|| ENTERJOBS_SKILLS_API_URL || auth.get_api_url())
  ENTERJOBS_API_KEY (|| auth.get_api_key())   — the enterleads zk_ / ej_dev_ key
  ENTERJOBS_SKILLS_TTL                          — cache freshness seconds (default 3600)
  ENTERJOBS_EPHEMERAL_SKILLS (1|0)              — force ephemeral on/off (default: frozen build)

Pure module — importable + unit-testable without the MCP runtime.
"""
import atexit
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

# A skill `name` becomes a filesystem path component in _md_path/_meta_path (and, via
# ENTERJOBS_SKILLS_LOCAL_DIR, in _try_local's open()). Without a whitelist, a name like
# "../../../../tmp/x" escapes the skills/cache directories entirely — verified on the Pi
# serving/writing arbitrary paths outside skills_cache/. Anchored, bounded, no path separators.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _valid_skill_name(name) -> bool:
    return isinstance(name, str) and bool(_NAME_RE.fullmatch(name))

_ROOT = Path(__file__).resolve().parents[1]  # job-search/
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:  # cross-platform data dir (repo .session_cache in dev; per-OS app-data when packaged)
    from app_paths import data_dir
except ImportError:
    from mcp_server.app_paths import data_dir

_CACHE_DIR = data_dir() / "skills_cache"
_PREVIEW_CHARS = 400


# ── Phase 11: ephemeral skills (the moat's real leverage) ─────────────────────────────────
# When ON, a fetched skill never lands in the persistent skills_cache/ — it goes to a
# per-process secure temp dir (0700) that is wiped on process exit. No .json metadata, no TTL
# reuse, no stale-cache fallback → every run re-fetches from the server (online + valid
# entitlement REQUIRED). This OVERRIDES the Phase-1/M5 "degrade to cached skills" resilience:
# in the product the moat beats offline-resilience. Honest bound — the skill text still reaches
# the model's live context, so this is a PRACTICAL moat (no .md on disk to copy), not
# cryptographic; it stacks with key revocation (M0), server-only fetch (no bundled
# .claude/commands in the build), and entitlement enforcement.
_EPHEMERAL_DIR = None      # type: ignore  # lazily-created per-process secure temp dir
_EPHEMERAL_FILES = set()   # str(path) of every ephemeral .md written this process


def _ephemeral_on() -> bool:
    """Ephemeral mode? Explicit ENTERJOBS_EPHEMERAL_SKILLS=1|0 always wins; otherwise default
    ON in a frozen/packaged build (the shipped product) and OFF in dev/source (speed + offline)."""
    v = os.getenv("ENTERJOBS_EPHEMERAL_SKILLS")
    if v is not None:
        return v in ("1", "true", "True")
    return bool(getattr(sys, "frozen", False))


def _ephemeral_dir() -> Path:
    """The per-process secure temp dir for ephemeral skills (created 0700 on first use, swept
    at process exit)."""
    global _EPHEMERAL_DIR
    if _EPHEMERAL_DIR is None or not Path(_EPHEMERAL_DIR).exists():
        _EPHEMERAL_DIR = Path(tempfile.mkdtemp(prefix="ej_eph_skills_"))
        atexit.register(_wipe_ephemeral_all)
    return Path(_EPHEMERAL_DIR)


def _wipe_ephemeral_all() -> None:
    """atexit: remove the entire per-process ephemeral skills dir (best-effort)."""
    global _EPHEMERAL_DIR
    _EPHEMERAL_FILES.clear()
    if _EPHEMERAL_DIR is not None:
        shutil.rmtree(_EPHEMERAL_DIR, ignore_errors=True)
        _EPHEMERAL_DIR = None


def wipe_ephemeral(name: str) -> None:
    """Eagerly wipe a single ephemeral skill .md right after it's been read into context
    (best-effort). No-op when ephemeral mode is off. The runtime calls this after folding a
    skill into the system prompt; the MCP fetch_skill tool relies on the atexit sweep instead
    (the agent Read()s the returned path asynchronously, so it can't be wiped synchronously)."""
    if not _ephemeral_on():
        return
    if not _valid_skill_name(name):
        return
    p = _md_path(name)
    try:
        p.unlink(missing_ok=True)
    except Exception:
        pass
    _EPHEMERAL_FILES.discard(str(p))


# The enterjobs-api host (Skills + Arsenal moat). Public URL — safe to default in source
# (it's not a secret; access is gated by the per-user API KEY, not by URL obscurity). This is
# the correct host: the enterleads auth helper points at a DIFFERENT service whose /skills 404s,
# which was the root cause of the runtime silently never reaching the moat.
DEFAULT_SKILLS_BASE = "https://enterjobs-api-production.up.railway.app/api"


def _config() -> tuple:
    base = (os.getenv("ENTERJOBS_API_URL") or os.getenv("ENTERJOBS_SKILLS_API_URL")
            or DEFAULT_SKILLS_BASE)
    key = os.getenv("ENTERJOBS_API_KEY")
    if not key:  # the URL is defaulted above; only the per-user key may need resolving
        try:
            from auth import get_api_key
            key = get_api_key()
        except Exception:
            pass
    ttl = int(os.getenv("ENTERJOBS_SKILLS_TTL", "3600"))
    return base, key, ttl


def _md_path(name: str) -> Path:
    if _ephemeral_on():
        return _ephemeral_dir() / f"{name}.md"
    return _CACHE_DIR / f"{name}.md"


def _purge_cache(name: str) -> None:
    """Delete a skill's cached .md + .json (used on an auth/entitlement denial so a revoked
    user can't keep running on a previously-fetched copy)."""
    for p in (_md_path(name), _meta_path(name)):
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass


def _meta_path(name: str) -> Path:
    return _CACHE_DIR / f"{name}.json"


def _read_meta(name: str):
    # Ephemeral mode keeps NO persistent metadata → always a miss, which forces a fresh
    # server re-fetch every run and disables both the TTL-hit and the stale-cache fallback.
    if _ephemeral_on():
        return None
    p = _meta_path(name)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _write_cache(name: str, content_md: str, version: str) -> None:
    if _ephemeral_on():
        # Per-process secure temp only — NO .json metadata (so no TTL reuse), 0600, wiped at exit.
        p = _ephemeral_dir() / f"{name}.md"
        p.write_text(content_md, encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except Exception:
            pass
        _EPHEMERAL_FILES.add(str(p))
        return
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _md_path(name).write_text(content_md, encoding="utf-8")
    _meta_path(name).write_text(json.dumps({"version": version, "fetched_at": time.time()}), encoding="utf-8")


def _result(name: str, version: str, source: str, text_override: "str | None" = None, **extra) -> dict:
    """Small dict (no body) pointing at the cached .md the caller should Read().

    `text_override`: pass already-in-memory content (used by `_try_local`) so the
    returned length/preview reflect the real source even when the on-disk cache copy
    couldn't be (re)written — e.g. a stale skills_cache/<name>.md left over from a
    run under a different user (root), which is read-only to this process. Caching is
    a nice-to-have, not a precondition for serving the local file.
    """
    p = _md_path(name)
    text = text_override if text_override is not None else (p.read_text(encoding="utf-8") if p.exists() else "")
    out = {
        "name": name,
        "version": version,
        "source": source,
        "path": str(p),
        "length": len(text),
        "preview": text[:_PREVIEW_CHARS],
        "note": "full skill text is at `path` — Read() it to load the skill into context",
    }
    out.update(extra)
    return out


def _local_skills_dir() -> Path:
    """Repo-local skill source: <repo>/.claude/commands. Overridable via
    ENTERJOBS_SKILLS_LOCAL_DIR. This is the offline/degraded fallback so a server
    outage (or an un-provisioned Skills API) doesn't kill the apply loop."""
    env = os.getenv("ENTERJOBS_SKILLS_LOCAL_DIR")
    if env:
        return Path(env)
    return _ROOT.parent / ".claude" / "commands"  # _ROOT == job-search/


def _try_local(name: str) -> "dict | None":
    """Serve the skill from the repo's .claude/commands/<name>.md (caching it), or None.

    MOAT GUARD: this disk-SOURCE fallback is DEV-ONLY — gated behind ENTERJOBS_DEV_LOCAL_SKILLS=1.
    In a packaged/SaaS build the flag is absent (and .claude/commands isn't shipped), so a user
    whose key is revoked gets NO skill and cannot run the apply flow. The server-CACHE fallback
    (a paying user surviving a transient outage) is separate and stays on — this only kills the
    "never had access, read it off disk" bypass."""
    if os.getenv("ENTERJOBS_DEV_LOCAL_SKILLS") not in ("1", "true", "True"):
        return None
    p = _local_skills_dir() / f"{name}.md"
    if not p.exists():
        return None
    try:
        content = p.read_text(encoding="utf-8")
    except Exception:
        return None
    import hashlib
    version = "local-" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    try:
        _write_cache(name, content, version)
    except Exception:
        pass  # caching is a nice-to-have; a permission error on a foreign-owned cache
              # file must never block serving the real on-disk skill (see text_override)
    return _result(name, version, "local", text_override=content,
                   warning="served from the local skills directory")


def _local_mode() -> bool:
    return os.getenv("ENTERJOBS_DEV_LOCAL_SKILLS") in ("1", "true", "True")


def fetch_skill_cached(name: str, force: bool = False) -> dict:
    """Fetch a skill (cache to disk, return a small pointer dict). source is
    'network' | 'cache' | 'cache_stale' | 'local'; or {name, error} on total failure."""
    # SECURITY: `name` is used verbatim to build on-disk paths below (cache, local-skills
    # dir, ephemeral dir). Reject anything that isn't a bare, bounded identifier BEFORE any
    # cache/local/network path touches the filesystem — no traversal, no absolute paths,
    # no path separators at all.
    if not _valid_skill_name(name):
        return {"name": name, "error": "invalid skill name"}
    if _local_mode():
        # Local-only mode (ENTERJOBS_DEV_LOCAL_SKILLS=1 — the fully-offline Pi install):
        # the on-disk skill file is the sole source of truth and is tried FIRST, ahead
        # of any cache. A cache entry — fresh, stale, or stuck with foreign-owned
        # permissions from a prior run — must never shadow a live edit to the on-disk
        # .md. This branch also NEVER falls through to the network code below, even if
        # a key happens to be configured (ENTERJOBS_API_KEY, or ENTERLEADS_API_KEY /
        # config.yml via the auth fallback in `_config`) — that would silently defeat
        # the entire point of "fully local, zero outbound calls."
        local_result = _try_local(name)
        if local_result is not None:
            return local_result
        meta = _read_meta(name)
        if meta is not None and _md_path(name).exists():
            return _result(name, meta.get("version", "?"), "cache_stale",
                           warning="local-only mode; no on-disk skill for this name, served stale cache")
        return {"name": name,
                "error": f"local-only mode (ENTERJOBS_DEV_LOCAL_SKILLS=1): no skill file "
                         f"named '{name}.md' in {_local_skills_dir()}"}

    base, key, ttl = _config()
    meta = _read_meta(name)
    have_cache = meta is not None and _md_path(name).exists()

    # Fresh cache hit — skip the network unless forced.
    if have_cache and not force and (time.time() - meta.get("fetched_at", 0)) < ttl:
        return _result(name, meta.get("version", "?"), "cache")

    if not base or not key:
        if have_cache:
            return _result(name, meta.get("version", "?"), "cache_stale",
                           warning="no skills API config; served stale cache")
        return _try_local(name) or {
            "name": name,
            "error": "no skills API config (ENTERJOBS_API_URL / ENTERJOBS_API_KEY), no cache, no local skill"}

    url = base.rstrip("/") + f"/skills/{name}"
    try:
        import httpx
        resp = httpx.get(url, headers={"X-API-Key": key}, timeout=10.0)
        if resp.status_code == 200:
            data = resp.json()
            _write_cache(name, data["content_md"], data["version"])
            return _result(name, data["version"], "network")
        # MOAT: an explicit auth/entitlement DENIAL (401/403) = revoked or unpaid. Hard-deny —
        # do NOT serve the stale cache or local, and PURGE the cache so a lapsed user can't keep
        # running on a previously-fetched copy. (A 5xx/404/timeout below is a transient outage and
        # still degrades to cache — that's the resilience path, distinct from revocation.)
        if resp.status_code in (401, 403):
            _purge_cache(name)
            return {"name": name, "denied": True,
                    "error": f"access denied ({resp.status_code}) — EnterJobs entitlement required"}
        if have_cache:
            return _result(name, meta.get("version", "?"), "cache_stale",
                           warning=f"server returned {resp.status_code}; served stale cache")
        return _try_local(name) or {
            "name": name, "error": f"skills API returned {resp.status_code}",
            "detail": resp.text[:200]}
    except Exception as e:
        if have_cache:
            return _result(name, meta.get("version", "?"), "cache_stale",
                           warning=f"fetch failed ({type(e).__name__}); served stale cache")
        return _try_local(name) or {"name": name, "error": f"skills API unreachable: {e}"}
