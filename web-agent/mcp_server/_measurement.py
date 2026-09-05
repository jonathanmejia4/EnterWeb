"""Per-tool measurement for stealth-browser MCP.

Env-gated decorator. When MEASURE_APPLY=1 is set, every call to a decorated
@mcp.tool() appends one JSON line to job-search/.measurements/apply_{session}.jsonl
with byte counts, token estimates, wall-clock, and pass/fail.

When the env var is unset, measure_tool returns the function unchanged — zero
runtime cost in production.

Activation:
    MEASURE_APPLY=1                     # enable logging
    MEASURE_SESSION=yc_firstrun         # optional; else UTC timestamp

The decorator stacks INSIDE @mcp.tool() so the outer FastMCP registration is
unchanged. functools.wraps preserves __wrapped__, which inspect.signature
follows — so FastMCP's schema generation still sees the original signature.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger("stealth-browser.measure")

# ── Session state — captured on first call, cached for module lifetime ──
_ENABLED = os.environ.get("MEASURE_APPLY", "").strip() in ("1", "true", "True", "yes")
_SESSION_ID = os.environ.get("MEASURE_SESSION", "").strip()
_LOG_PATH: Path | None = None


def _get_log_path() -> Path:
    """Resolve the JSONL log path on first use, cache it afterward."""
    global _LOG_PATH, _SESSION_ID
    if _LOG_PATH is not None:
        return _LOG_PATH
    if not _SESSION_ID:
        _SESSION_ID = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    # job-search/.measurements/ — sibling of mcp_server/
    mcp_dir = Path(__file__).parent
    job_search_dir = mcp_dir.parent
    meas_dir = job_search_dir / ".measurements"
    meas_dir.mkdir(exist_ok=True)
    _LOG_PATH = meas_dir / f"apply_{_SESSION_ID}.jsonl"
    return _LOG_PATH


def _summarize_args(kwargs: dict) -> dict:
    """Compact representation of args — scalars pass through, collections become placeholders."""
    out = {}
    for k, v in kwargs.items():
        if isinstance(v, bool) or v is None:
            out[k] = v
        elif isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str):
            out[k] = v if len(v) < 80 else v[:77] + "..."
        elif isinstance(v, (list, tuple)):
            out[k] = f"<{type(v).__name__} len={len(v)}>"
        elif isinstance(v, dict):
            out[k] = f"<dict keys={len(v)}>"
        else:
            out[k] = f"<{type(v).__name__}>"
    return out


def _byte_size(obj) -> int:
    """JSON-serialize for byte count. Returns -1 on serialization failure."""
    try:
        payload = json.dumps(obj, default=str, ensure_ascii=False)
        return len(payload.encode("utf-8"))
    except Exception:
        return -1


def _append(entry: dict) -> None:
    """Append one JSON line. Never raises — logging must not break tool calls."""
    try:
        path = _get_log_path()
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str, ensure_ascii=False) + "\n")
    except Exception as e:
        # Last-resort stderr so we still notice if logging is broken
        logger.warning("measurement log write failed: %s", e)


def measure_tool(func):
    """Wrap an async MCP tool function to log per-call size + timing.

    Intended usage (in stealth_browser.py):

        @mcp.tool()         # outer: FastMCP registration
        @measure_tool       # inner: measurement, runs on every invocation
        async def foo(...):
            ...

    No-op when MEASURE_APPLY env var is not set.
    """
    if not _ENABLED:
        return func

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        t0 = time.perf_counter()
        result = None
        ok = True
        err = None
        try:
            result = await func(*args, **kwargs)
            return result
        except Exception as e:
            ok = False
            err = f"{type(e).__name__}: {e}"
            raise
        finally:
            t1 = time.perf_counter()
            bytes_in = _byte_size(kwargs) if kwargs else 0
            bytes_out = _byte_size(result) if result is not None else 0

            entry = {
                "ts": round(time.time(), 3),
                "tool": func.__name__,
                "args": _summarize_args(kwargs),
                "bytes_in": bytes_in,
                "bytes_out": bytes_out,
                "est_tokens_in": bytes_in // 4 if bytes_in > 0 else 0,
                "est_tokens_out": bytes_out // 4 if bytes_out > 0 else 0,
                "ms": round((t1 - t0) * 1000, 1),
                "ok": ok,
                "error": err,
            }

            # Special case: take_screenshot returns a file path string.
            # Claude will subsequently Read the PNG — the MCP return byte count
            # dramatically understates the real context cost. Log the PNG size
            # so the analysis script can estimate image tokens separately.
            if func.__name__ == "take_screenshot" and ok and isinstance(result, str):
                try:
                    if os.path.exists(result):
                        entry["file_bytes"] = os.path.getsize(result)
                except Exception:
                    pass

            _append(entry)

    return wrapper
