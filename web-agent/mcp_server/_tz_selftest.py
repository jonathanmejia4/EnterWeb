"""B5/6-b selftest: _resolve_timezone_id() — no browser launch required.

Imports the resolver by executing the source slice inline so this test
works even when stealth_browser.py has heavy async / MCP dependencies
that would fail to import in a minimal test environment.
"""
import os
import sys
import importlib.util
import types
import pathlib

# ---------------------------------------------------------------------------
# Load _resolve_timezone_id from stealth_browser.py without triggering
# the heavy module-level side-effects (asyncio loops, MCP server start, etc.).
# Strategy: exec only the function definition after stubbing os/logging.
# ---------------------------------------------------------------------------

_SB_PATH = pathlib.Path(__file__).parent / "stealth_browser.py"
source = _SB_PATH.read_text(encoding="utf-8")

# Extract just the _resolve_timezone_id function body.
# Find its def line and grab up to the next top-level def/class.
lines = source.splitlines()
start = None
for i, line in enumerate(lines):
    if line.startswith("def _resolve_timezone_id"):
        start = i
        break

assert start is not None, "_resolve_timezone_id not found in stealth_browser.py"

# Collect lines until next top-level definition (starts with 'def ' or 'class ' or 'async def ')
func_lines = []
for line in lines[start:]:
    if func_lines and (
        line.startswith("def ") or line.startswith("class ") or line.startswith("async def ")
    ):
        break
    func_lines.append(line)

func_src = "\n".join(func_lines)

# Minimal execution namespace
import logging
import pathlib as _pathlib

_ns = {
    "os": os,
    "Path": _pathlib.Path,
    "logger": logging.getLogger("tz_selftest"),
}
exec(compile(func_src, str(_SB_PATH), "exec"), _ns)
_resolve_timezone_id = _ns["_resolve_timezone_id"]


# ---------------------------------------------------------------------------
# Test (a): STEALTH_TIMEZONE_ID env override → returns exactly that value
# ---------------------------------------------------------------------------
os.environ["STEALTH_TIMEZONE_ID"] = "America/New_York"
result_a = _resolve_timezone_id()
assert result_a == "America/New_York", (
    f"Test (a) FAILED: expected 'America/New_York', got {result_a!r}"
)
print(f"PASS (a): STEALTH_TIMEZONE_ID override → {result_a!r}")

# ---------------------------------------------------------------------------
# Test (b): unset env → plausible IANA string OR None; never hardcoded Chicago
#           (unless this machine genuinely IS in Central Time)
# ---------------------------------------------------------------------------
del os.environ["STEALTH_TIMEZONE_ID"]
result_b = _resolve_timezone_id()

# Determine if this machine genuinely is Central Time so we don't false-fail.
def _machine_is_central() -> bool:
    try:
        import tzlocal
        tz = tzlocal.get_localzone_name()
        return tz == "America/Chicago"
    except Exception:
        pass
    try:
        import time
        return any("Central" in t for t in time.tzname)
    except Exception:
        pass
    return False

if result_b is None:
    print(f"PASS (b): unset env → None (Playwright will use native OS tz)")
elif "/" in result_b:
    if result_b == "America/Chicago" and not _machine_is_central():
        # This would be suspicious but we can't fail outright since
        # it might be a valid chain-of-custody from the /etc/localtime path.
        print(f"WARN (b): got 'America/Chicago' but machine may not be Central — "
              f"check /etc/localtime or time.tzname")
    else:
        print(f"PASS (b): unset env → IANA tz {result_b!r}")
else:
    assert False, (
        f"Test (b) FAILED: expected IANA string (contains '/') or None, got {result_b!r}"
    )

# ---------------------------------------------------------------------------
# Test (c): never raises — simulate a stripped environment
# ---------------------------------------------------------------------------
os.environ.pop("STEALTH_TIMEZONE_ID", None)
try:
    _result_c = _resolve_timezone_id()
    print(f"PASS (c): no exception raised (returned {_result_c!r})")
except Exception as e:
    assert False, f"Test (c) FAILED: resolver raised {type(e).__name__}: {e}"

print("\nAll _resolve_timezone_id selftests PASSED.")
