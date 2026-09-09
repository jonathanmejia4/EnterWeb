# web-agent — portable autonomous web-task agent

A self-contained copy of the SAF stealth-browser stack + a **local arsenal**, turned into a
general-purpose autonomous web agent. Give it a task with **`/do`** and it navigates any site/form
(Patchright + anti-detection + the form-fighting arsenal) to accomplish it — primary use: **finding &
citing research sources in gatekept library databases.**

## Layout
```
<project root>/
  .mcp.json                      ← registers the stealth-browser MCP (isolated env)
  .claude/commands/do.md         ← the /do skill (the brain's playbook)
  arsenal/
    CUSTOM_FORM_ARSENAL.md       ← the tool-ladder knowledge (read by /do)
    arsenal.db                   ← on-device learned tactics (created on first write)
  web-agent/
    hosts/                                     ← the host layer: every OS difference, resolved once
    engines/                                   ← the engine x channel matrix (which browser, in what order)
    mcp_server/  anti_detection/  applicator/   ← the copied engine
    requirements.txt
```

### hosts/ — one interface, three operating systems
`hosts.resolve()` returns the `Host` for this box (macOS / Windows / Linux) and every OS-specific
behaviour hangs off it: profile locks, profile copies, cookie-jar reads, secure writes, the
cross-process file lock, the launcher's exec-or-stay-alive, the process table, memory/CPU pressure,
the clipboard, the OS file-open dialog, the app-data dir, device pixel ratio, and the Chrome
executable search table. Engine code calls the host; it never branches on the OS itself.
`ENTERWEB_HOST=macos|windows|linux` forces a host so the tests can exercise the other two.

### engines/ — one table, three automation packages
`engines.resolve(need=...)` answers "what launches the browser here, and what do we fall back to?"
once, as data. Two axes: the **engine** (the package — `camoufox` / `patchright` / `playwright`, set
by `BROWSER_ENGINE`) and the **channel** (the binary — `chrome` / `chromium` / `msedge` / `bundled`,
set by `BROWSER_CHANNEL`, where `""` means bundled). `need` is required and is the safety property:
`persistent` and `cdp` filter to engines that actually have `launch_persistent_context()` /
`connect_over_cdp()`, which keeps Firefox-based Camoufox out of the two Chromium-only paths.
A non-Chromium engine is **opt-in only** — Camoufox is reached when `BROWSER_ENGINE` names it
exactly, never through the fall-through, which is `patchright` then `playwright` (that is what the
pre-`engines` chain did, and putting Firefox in the fall-through would change the browser family on
any box with camoufox installed). `engines.matrix()` prints every (engine, channel) row with
`viable`, a reason slug, the resolved executable and the install hint. Enumerate it, never remember it:

**One behavior change vs main, in the env vars:** `BROWSER_ENGINE=playwright` now actually selects
Playwright. Before `engines/`, the selection chain checked patchright first (`elif
PATCHRIGHT_AVAILABLE:`) ahead of any playwright check, so an explicit `playwright` preference was
silently overridden wherever patchright was installed — contradicting `browser_compat.py`'s own
documented meaning of the value ("`playwright` → use standard Playwright"). This is a deliberate,
ruled change on macOS as well as Windows, and it is confined to that one value: every other
`BROWSER_ENGINE` — unset, `""`, `patchright`, `camoufox` (installed or not), a bogus name, a wrong
case, `" camoufox"` — resolves exactly as it did before, asserted row by row in
`mcp_server/profile_upgrade/engines_test.py` section f2 against a transcription of the old rule.

```bash
python -c "import sys; sys.path.insert(0,'web-agent'); import engines; [print(r) for r in engines.matrix()]"
```

## One-time setup
The full installer story is the repo root's `README.md` ("Install (new machine)"): `install.sh` on
macOS/Linux, or `install.py` in a dedicated venv on Windows (Git Bash has no rsync and no symlinks).
To provision the deps for a copy of this folder by hand:
```bash
python -m pip install -r web-agent/requirements.txt
python -m patchright install chrome      # real Google Chrome — the default channel
python -m patchright install chromium    # the bundled browser — the fallback channel
```
On Windows use a dedicated venv (`python -m venv .venv`, then `.venv/Scripts/python -m ...`): the
engine targets fastmcp 2.x and a machine-wide fastmcp 3/4 breaks it.
Then **restart Claude Code in this folder** so it loads `.mcp.json` + the `/do` skill.

Check the box first: `python web-agent/mcp_server/doctor.py` (or the `doctor` tool) prints eleven
preflight instruments, the engine x channel matrix and the resolved host, launches nothing, creates
nothing, and exits 1 on any red — each red and yellow carries the exact command that clears it. Those
same instruments gate the launch path: if one of the five refusal instruments (`python_version`,
`fastmcp_line`, `engine_matrix`, `browser_executable`, `state_dir`) is red, a browser tool returns
`{refused: true, instrument, reason, observed, remedy}` instead of hanging or half-attaching
(`refused` is what distinguishes it from the "browser died, call restart_browser" payload; `remedy`
is the command to run, and `restart_browser` clears the ~30s preflight cache so a fixed box stops
being refused at once). A **yellow** row never refuses — including a pinned `ENTERJOBS_DATA_DIR`
that does not exist yet (`state_dir_missing_creatable`), which the launch path creates on first use
exactly as it always has, and which the doctor reports without creating.

## Use
```
/do find 5 peer-reviewed sources on a course topic in the school library
/do <url> extract every faculty member's name + email into a table
```
You sign in to any gated site yourself (it never fills logins); it does the searching/extraction/citing.

## Isolation (important)
This stack is **fully separate** from the job-automation browser:
- Its own profile dir (`web-agent/.session_cache/chrome_profile`, pinned in `.mcp.json` via
  `STEALTH_PROFILE_DIR`) → its own Chrome, cookies, logins, tabs. They never merge and can run at once.
- Its orphan-reaper is **scoped to this stack's own path** — it cannot see or kill the job stack's
  browsers.

## Arsenal — local, not served
`ARSENAL_LOCAL=1` makes `query_arsenal` / `append_arsenal` / `record_arsenal_attempt` read & write the
local `arsenal/arsenal.db` (+ the `.md` ladders), so it learns **on this device** with no server
dependency. (The served enterjobs-api is intentionally NOT wired here.)

## What it is 
- **Is:** a relentless general web navigator for legitimate tasks — research, extraction, form-filling,
  portal navigation, using your own authenticated sessions. in order to aid user when they are not fully available 

