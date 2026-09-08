#!/usr/bin/env python3.11
"""Self-locating launcher for the stealth-browser MCP server.

WHY THIS EXISTS — copy-safety.
------------------------------
Every path the browser needs (Chrome profile, cookie + fingerprint snapshots,
the local arsenal DB) is derived from **THIS FILE'S OWN LOCATION**, never from a
hardcoded absolute path in `.mcp.json`.

Consequence: you can copy, move, rename, or duplicate this whole workspace and
the copy automatically gets its **own isolated browser state** — its own cookies,
its own logins, its own Chrome profile lock — with **zero config edits**. Two
copies can run agents simultaneously without colliding.

Without this launcher the isolation depends on `<web-agent>/.session_cache/`
merely EXISTING (see `app_paths.py:data_dir()`), because if it is missing the
code silently falls back to the machine-wide
`~/Library/Application Support/EnterJobs`, where every workspace would then
share one cookie jar. A copy made with `rsync --exclude='.session_cache'`
(a reasonable thing to do — that directory holds a multi-hundred-MB Chrome
profile) would hit exactly that trap. This launcher closes it by recreating the
directory and pinning the paths explicitly at every startup — the resolution and
the four `setdefault` calls live in `_pins.apply_pins()`, which `doctor.py` also
calls (with `create=False`) so a bare CLI run diagnoses the same pinned state.

Overriding: each variable uses `setdefault`, so anything explicitly set in
`.mcp.json` env (or the shell) still wins. The self-relative values are only the
default.

Wiring — in `.mcp.json`, point at this file instead of `stealth_browser.py`:

    "command": "python3.11",
    "args": ["web-agent/mcp_server/launch.py"]

A relative path is preferred (Claude Code runs stdio MCP servers with cwd set to
the project root, so it resolves correctly and the config file itself stays
copy-safe). An absolute path also works — this launcher self-locates either way.
"""

import os
import sys

# The pinning below is SHARED with `mcp_server/doctor.py` so a bare CLI run
# diagnoses the same pinned state this launcher hands the server. `_pins` holds
# the path resolution and the four setdefault calls; the launcher passes
# create=True (make the dirs, exactly as before), the doctor passes create=False
# (a diagnostic must not create the directory it is diagnosing).
try:
    from _pins import HERE, WEB_AGENT, PROJECT, apply_pins   # run as a script
except ImportError:                                          # imported as a module
    from mcp_server._pins import HERE, WEB_AGENT, PROJECT, apply_pins

# Guarantee the state dirs exist, then pin the paths (explicit env still wins
# via setdefault) — see _pins.apply_pins.
apply_pins(create=True)

TARGET = HERE / "stealth_browser.py"
if not TARGET.is_file():
    print(f"[launch] FATAL: {TARGET} not found — is this workspace complete?", file=sys.stderr)
    raise SystemExit(1)

if os.environ.get("STEALTH_LAUNCH_DEBUG"):
    print(f"[launch] project={PROJECT}", file=sys.stderr)
    print(f"[launch] ENTERJOBS_DATA_DIR={os.environ['ENTERJOBS_DATA_DIR']}", file=sys.stderr)
    print(f"[launch] STEALTH_PROFILE_DIR={os.environ['STEALTH_PROFILE_DIR']}", file=sys.stderr)

# Hand this process over to the real server. The host layer owns HOW:
#   POSIX   — execv REPLACES this process, so the MCP stdio pipes pass straight
#             through to the real server, with no wrapper sitting in the middle
#             of the protocol.
#   Windows — there is no real exec (os.execv spawns a NEW pid and terminates
#             this one, leaving the server parentless and restart_browser's
#             orphan reaper dropping the connection), so the launcher stays
#             alive as the server's parent and forwards the exit code.
# See web-agent/hosts/windows.py: WindowsHost.spawn_server (measured 2026-09-08).
if str(WEB_AGENT) not in sys.path:
    sys.path.insert(0, str(WEB_AGENT))
from hosts import resolve as _resolve_host

_resolve_host().spawn_server([sys.executable, str(TARGET), *sys.argv[1:]])
