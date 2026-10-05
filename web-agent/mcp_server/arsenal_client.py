"""Arsenal API client for the job-search MCP.

Two halves of the network-effect flywheel:
  • query_arsenal   — read verified techniques when stuck (advisory hints).
  • append_arsenal  — submit a learning after reflection (lands in the review queue).
  • record_attempt  — feed the ε-greedy bandit which technique worked.

Resilient by design: a server outage NEVER blocks the loop.
  - query degrades to {entries: [], warning} → the agent falls back to its own ladders.
  - append/attempt queue to a local outbox (.session_cache/arsenal_outbox/) so learnings
    aren't lost; a later flush can retry them.

Config (env, with fallbacks to the enterleads auth helpers):
  ENTERJOBS_API_URL (|| ENTERJOBS_SKILLS_API_URL || auth.get_api_url())
  ENTERJOBS_API_KEY (|| auth.get_api_key())   — the enterleads zk_ key
"""
import json
import os
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]  # job-search/
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:  # cross-platform data dir (repo .session_cache in dev; per-OS app-data when packaged)
    from app_paths import data_dir
except ImportError:
    from mcp_server.app_paths import data_dir

_OUTBOX = data_dir() / "arsenal_outbox"


def _local_on() -> bool:
    """This project runs an ON-DEVICE arsenal (real local SQLite), not the served API.
    Set ARSENAL_LOCAL=1 in .mcp.json. When on, all three calls delegate to the local
    backend so the agent learns on this machine, independent of any server."""
    return os.getenv("ARSENAL_LOCAL", "").strip().lower() in ("1", "true", "yes", "on")


def _config() -> tuple:
    base = os.getenv("ENTERJOBS_API_URL") or os.getenv("ENTERJOBS_SKILLS_API_URL")
    key = os.getenv("ENTERJOBS_API_KEY")
    if not base or not key:
        try:
            from auth import get_api_url, get_api_key
            base = base or get_api_url()
            key = key or get_api_key()
        except Exception:
            pass
    return base, key


def _outbox_write(kind: str, payload: dict) -> None:
    _OUTBOX.mkdir(parents=True, exist_ok=True)
    (_OUTBOX / f"{int(time.time() * 1000)}_{kind}.json").write_text(
        json.dumps({"kind": kind, "payload": payload, "queued_at": time.time()}),
        encoding="utf-8",
    )


def query_arsenal(category: str, portal_type: str = None, limit: int = 10) -> dict:
    """Verified techniques for (category[, portal_type]), bandit-ranked. Never raises."""
    if _local_on():
        from mcp_server._local_arsenal import query_arsenal as _lq
        return _lq(category, portal_type, limit)
    base, key = _config()
    if not base or not key:
        return {"entries": [], "count": 0, "warning": "no arsenal API config"}
    try:
        import httpx
        params = {"category": category, "limit": limit}
        if portal_type:
            params["portal_type"] = portal_type
        r = httpx.get(base.rstrip("/") + "/arsenal/query", params=params,
                      headers={"X-API-Key": key}, timeout=10.0)
        if r.status_code == 200:
            return r.json()
        return {"entries": [], "count": 0, "warning": f"arsenal query returned {r.status_code}"}
    except Exception as e:
        return {"entries": [], "count": 0,
                "warning": f"arsenal unreachable ({type(e).__name__}); proceeding without hints"}


def append_arsenal(category: str, problem: str, technique: str, portal_type: str = None,
                   payload_json: dict = None, self_confidence: float = None) -> dict:
    """Submit a learning to the review queue. On outage, queue to the local outbox."""
    if _local_on():
        from mcp_server._local_arsenal import append_arsenal as _la
        return _la(category, problem, technique, portal_type, payload_json, self_confidence)
    base, key = _config()
    body = {"category": category, "problem": problem, "technique": technique}
    if portal_type:
        body["portal_type"] = portal_type
    if payload_json is not None:
        body["payload_json"] = payload_json
    if self_confidence is not None:
        body["self_confidence"] = self_confidence
    if not base or not key:
        _outbox_write("append", body)
        return {"status": "queued_local", "warning": "no arsenal API config; saved to outbox"}
    try:
        import httpx
        r = httpx.post(base.rstrip("/") + "/arsenal/append", json=body,
                       headers={"X-API-Key": key}, timeout=10.0)
        if r.status_code == 200:
            return r.json()
        _outbox_write("append", body)
        return {"status": "queued_local", "warning": f"append returned {r.status_code}; saved to outbox"}
    except Exception as e:
        _outbox_write("append", body)
        return {"status": "queued_local",
                "warning": f"arsenal unreachable ({type(e).__name__}); saved to outbox"}


def record_attempt(arm_key: str, succeeded: bool, contributed_to_success: bool = False,
                   runtime_seconds: float = None, failure_reason: str = None,
                   category: str = None, portal_type: str = None) -> dict:
    """Feed the bandit which technique worked. Best-effort; outage → outbox."""
    if _local_on():
        from mcp_server._local_arsenal import record_attempt as _lr
        return _lr(arm_key, succeeded, contributed_to_success, runtime_seconds,
                   failure_reason, category, portal_type)
    base, key = _config()
    body = {"arm_key": arm_key, "succeeded": succeeded,
            "contributed_to_success": contributed_to_success}
    if runtime_seconds is not None:
        body["runtime_seconds"] = runtime_seconds
    if failure_reason:
        body["failure_reason"] = failure_reason
    if category:
        body["category"] = category
    if portal_type:
        body["portal_type"] = portal_type
    if not base or not key:
        _outbox_write("attempt", body)
        return {"status": "queued_local", "warning": "no arsenal API config; saved to outbox"}
    try:
        import httpx
        r = httpx.post(base.rstrip("/") + "/arsenal/attempt", json=body,
                       headers={"X-API-Key": key}, timeout=10.0)
        if r.status_code == 200:
            return r.json()
        _outbox_write("attempt", body)
        return {"status": "queued_local", "warning": f"attempt returned {r.status_code}; saved to outbox"}
    except Exception as e:
        _outbox_write("attempt", body)
        return {"status": "queued_local",
                "warning": f"arsenal unreachable ({type(e).__name__}); saved to outbox"}
