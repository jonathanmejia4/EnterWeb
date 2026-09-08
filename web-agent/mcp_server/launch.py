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
directory and pinning the paths explicitly at every startup.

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
from pathlib import Path

# ── Resolve every path from THIS file, never from cwd or a literal ────────────
HERE = Path(__file__).resolve().parent        # <project>/web-agent/mcp_server
WEB_AGENT = HERE.parent                       # <project>/web-agent
PROJECT = WEB_AGENT.parent                    # <project>
CACHE = WEB_AGENT / ".session_cache"
PROFILE = CACHE / "chrome_profile"

# ── Guarantee the state dirs exist, so data_dir() takes the repo-relative
#    branch instead of falling through to the machine-wide shared app-data dir ─
for d in (CACHE, PROFILE):
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:                       # read-only mount, etc.
        print(f"[launch] WARNING: could not create {d}: {e}", file=sys.stderr)

# ── Pin the paths (explicit env still wins via setdefault) ───────────────────
os.environ.setdefault("ENTERJOBS_DATA_DIR", str(CACHE))
os.environ.setdefault("STEALTH_PROFILE_DIR", str(PROFILE))
os.environ.setdefault("ARSENAL_DB", str(PROJECT / "arsenal" / "arsenal.db"))
os.environ.setdefault("ARSENAL_MD", str(PROJECT / "arsenal" / "CUSTOM_FORM_ARSENAL.md"))

TARGET = HERE / "stealth_browser.py"
if not TARGET.is_file():
    print(f"[launch] FATAL: {TARGET} not found — is this workspace complete?", file=sys.stderr)
    raise SystemExit(1)

if os.environ.get("STEALTH_LAUNCH_DEBUG"):
    print(f"[launch] project={PROJECT}", file=sys.stderr)
    print(f"[launch] ENTERJOBS_DATA_DIR={os.environ['ENTERJOBS_DATA_DIR']}", file=sys.stderr)
    print(f"[launch] STEALTH_PROFILE_DIR={os.environ['STEALTH_PROFILE_DIR']}", file=sys.stderr)

# execv REPLACES this process, so the MCP stdio pipes pass straight through to
# the real server — no wrapper sitting in the middle of the protocol.
#
# Windows has no real exec: os.execv spawns a NEW process (new pid) and terminates this
# one, so the server ends up with a dead parent and a pid the MCP client never launched.
# Measured 2026-09-08: the handshake still works, but restart_browser's orphan reaper
# then sees a parent-dead server and the client reports "Connection closed". Keep this
# launcher alive as the server's parent instead: inherited stdio handles carry the
# protocol unchanged, and the exit code is forwarded.
if os.name == "nt":
    import subprocess
    try:
        raise SystemExit(subprocess.call([sys.executable, str(TARGET), *sys.argv[1:]]))
    except KeyboardInterrupt:
        raise SystemExit(130)
os.execv(sys.executable, [sys.executable, str(TARGET), *sys.argv[1:]])
