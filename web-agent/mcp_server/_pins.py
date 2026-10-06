"""mcp_server._pins — the launcher's path pinning, in ONE place both the
launcher and the doctor can call.

WHY THIS EXISTS
---------------
Every path the browser needs (Chrome profile, cookie + fingerprint snapshots,
the local arsenal DB) is derived from THIS FILE'S OWN LOCATION, never from a
hardcoded absolute path in `.mcp.json` — that is what makes a copied workspace
get its own isolated browser state with zero config edits (the full argument
lives in launch.py's docstring, which this module serves).

The pinning used to live in launch.py alone, and that made a bare CLI run
diagnose a DIFFERENT machine than the server actually uses: without
`ENTERJOBS_DATA_DIR` set, `app_paths.data_dir()` falls through to the
machine-wide app-data dir whenever `<web-agent>/.session_cache/` happens not to
exist.  `python mcp_server/doctor.py` would then report on a state directory the
server would never touch.  Both callers now share this function.

THE `create` FLAG IS THE WHOLE POINT OF THE SPLIT
-------------------------------------------------
    apply_pins(create=True)    the LAUNCHER: makes the dirs, then pins them —
                               byte-identical to what launch.py always did.
    apply_pins(create=False)   the DOCTOR: pins the same paths and creates
                               NOTHING.

A diagnostic that creates `<web-agent>/.session_cache/` would change its own
verdict between run 1 and run 2 (an existing cache dir flips `data_dir()` from
the machine-wide dir to the repo dir), so the doctor senses the pinned state
without materialising it — see preflight.state_dir, which reports
`state_dir_unpinned` rather than quietly fixing it.

`setdefault` throughout: anything already set in `.mcp.json` env or the shell
still wins, on both paths.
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

#: the four environment variables apply_pins() sets (via setdefault), in order.
PINNED_VARS = ("ENTERJOBS_DATA_DIR", "STEALTH_PROFILE_DIR", "ARSENAL_DB", "ARSENAL_MD")


def pinned_values() -> dict:
    """What the four variables WOULD be set to, without touching the environment."""
    return {
        "ENTERJOBS_DATA_DIR": str(CACHE),
        "STEALTH_PROFILE_DIR": str(PROFILE),
        "ARSENAL_DB": str(PROJECT / "arsenal" / "arsenal.db"),
        "ARSENAL_MD": str(PROJECT / "arsenal" / "CUSTOM_FORM_ARSENAL.md"),
    }


def apply_pins(create: bool = True, environ=None) -> dict:
    """Pin the self-relative paths into `environ` (default os.environ).

    create=True  — first guarantee CACHE and PROFILE exist, so `data_dir()` takes
                   the repo-relative branch instead of falling through to the
                   machine-wide shared app-data dir.  This is the launcher's
                   behaviour, unchanged: the same two mkdirs, the same
                   `[launch] WARNING:` line on a read-only mount, then the same
                   four `setdefault` calls in the same order.
    create=False — pin only.  Creates nothing, writes nothing, probes nothing.

    Returns a record: {"created": [...], "pinned": [...], "values": {...}} where
    `pinned` names the variables THIS call set (a variable already present in the
    environment is left alone and is not listed).
    """
    env = os.environ if environ is None else environ
    created = []
    if create:
        for d in (CACHE, PROFILE):
            try:
                d.mkdir(parents=True, exist_ok=True)
                created.append(str(d))
            except OSError as e:                       # read-only mount, etc.
                print(f"[launch] WARNING: could not create {d}: {e}", file=sys.stderr)

    values = pinned_values()
    pinned = []
    for name in PINNED_VARS:
        if name not in env:
            pinned.append(name)
        env.setdefault(name, values[name])
    return {"created": created, "pinned": pinned, "values": values}
