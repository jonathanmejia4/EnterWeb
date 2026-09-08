# EnterWeb — stealth-browser MCP for agentic instances

A self-contained, copy-safe **stealth browser** exposed as an **MCP server** (67 tools) so a Claude Code
instance (or any MCP client) can drive a real Google Chrome with anti-detection — fingerprinting,
human-like input, iframe-aware form tooling, upload fallback ladders, prompt-injection screening of
page content, named login profiles that survive relaunches, and a learned "arsenal" of tactics for
hostile web forms.

It is the packaged, PII-free form of the browser stack that has been running (and learning) across
several private workspaces. `web-agent/` here is byte-identical to the copies installed in those
workspaces — this repo is the single source of truth going forward.

## Install (new machine)

```bash
git clone git@github.com:<you>/EnterWeb.git
cd EnterWeb
./install.sh                       # Python deps (>= 3.11) + Google Chrome via patchright
./install.sh /path/to/project      # ...and wire the MCP server into that project
```

`install.sh /path/to/project` copies `web-agent/` + `arsenal/` into the project, drops the skills into
`.claude/commands/`, writes/merges `.mcp.json` (never clobbers other servers), creates the per-project
`web-agent/.session_cache/` (browser state — cookies, logins, profiles — **never shared, never
committed**), and adds the state dirs to the project's `.gitignore`. Flags: `--link` symlinks
`web-agent/` + `arsenal/` to this checkout instead of copying (one `git pull` updates every linked
project), `--force` overwrites existing skill files, `--no-deps` skips pip/Chrome. Restart Claude Code in
the project afterwards so it loads `.mcp.json`.

Already provisioned machine (deps present): `./install.sh --no-deps /path/to/project`.

### Windows (Git Bash / PowerShell) — measured 2026-09-08

`install.sh` needs `rsync` and symlinks, which Git Bash lacks; use the cross-platform wiring script
instead, in a dedicated venv (the engine targets fastmcp 2.x — a machine-wide fastmcp 3/4 breaks it):

```bash
git clone git@github.com:<you>/EnterWeb.git && cd EnterWeb
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python -m patchright install chrome      # Google Chrome stable; add `chromium` for the fallback engine
python install.py --python "$(pwd)/.venv/Scripts/python.exe" --profiles work,school,fun /path/to/project
PYTHON=.venv/Scripts/python ./run_tests.sh              # 7 suites, 94 checks
```

Every wired directory owns its own cookie pool (`web-agent/.session_cache/`) and the named profiles
inside it (`profiles/work`, `profiles/school`, ...) — `attach_profile("work")` launches Chrome on that
identity, `save_profile("fun")` snapshots the live one, `set_default_profile` picks the one that
launches by default in that directory.

Every Windows-vs-macOS-vs-Linux difference lives in **`web-agent/hosts/`** — one `Host` object,
resolved once at import, that the engine calls instead of branching. To see the OS-specific behaviour
this box gets, and the measured fact behind each one, read `web-agent/hosts/windows.py`; the shared
POSIX behaviour is `hosts/base.py`. Nothing outside that package may name an OS — the gate is

```bash
grep -rn "os.name\|sys.platform\|platform.system" web-agent --include=*.py
```

which must return hits only under `web-agent/hosts/` (plus two `os.name` skips inside the tests, for
the POSIX file-mode assertions NTFS cannot satisfy). Enumerate from that command, not from memory.

Check the box before anything else: `python web-agent/mcp_server/doctor.py` — it prints the eleven
preflight instruments, the engine x channel matrix and the resolved host, launches nothing, creates
nothing, and exits 1 if anything is red (every red and yellow carries the exact command that clears
it). Run bare it will report `state_dir` red with reason `state_dir_unpinned` until the server has
been started once through `launch.py`, which is the truth: an unpinned run falls through to the
machine-wide app-data dir. See `docs/STEALTH_BROWSER_REFERENCE.md` §3c.

Run the test suite (headless, throwaway profiles, ~2 min): `./run_tests.sh` (`./run_tests.sh quick`
for the no-browser suites). Expected: `ALL SUITES PASSED`; the suite list is the `QUICK`/`ALL` lines
in `run_tests.sh`.

## Layout

```
EnterWeb/
  install.sh                 installer / project wiring (see above)
  run_tests.sh               test runner (the suite list is its QUICK/ALL lines)
  requirements.txt           Python deps (+ optional engines commented)
  .mcp.json.example          the server registration (relative launch.py = copy-safe)
  web-agent/                 THE ENGINE (identical in every installed workspace)
    hosts/                   THE HOST LAYER — every OS difference, resolved once (see below)
                             base.py (POSIX/shared) macos.py windows.py linux.py __init__.py:resolve()
    mcp_server/
      launch.py              self-locating launcher: pins every state path to <project>/web-agent/.session_cache
      _pins.py               that pinning, shared — launch.py creates + pins, doctor.py only pins
      preflight.py           eleven side-effect-free instruments + the refusal envelope
      doctor.py              `python web-agent/mcp_server/doctor.py` — the table, the matrix, the host
      stealth_browser.py     the MCP server (count: `grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py`)
      _security_middleware.py + injection_scan.cjs   ingress screening of page text for prompt injection
      profile_upgrade/       test suites + the history of the profile/dialog upgrade
      PROFILE_UPGRADE_PLAN.md  design + field results of named profiles, attach-by-PID, Chrome dialogs
    anti_detection/          browser_pool.py (engine cascade, fingerprints, profiles, debug port, dialogs),
                             proxies, captcha routing, detectability audit
    applicator/              human_behavior (mouse/typing), page_awareness, form adapters, upload ladders
  arsenal/CUSTOM_FORM_ARSENAL.md   the learned tool-combination playbook for hostile forms
  skills/                    Claude Code slash commands: do.md (autonomous web task), audit-browser.md
  docs/                      FIELD_NOTES.md (operating knowledge), STEALTH_AUDIT_SPEC.md (detection-vector catalog),
                             STEALTH_BROWSER_REFERENCE.md (engine reference), SITE_NOTES_HALO_LMS.md (one LMS, selectors verbatim),
                             SESSION_CACHE_README.txt
```

## How an agent uses it

- **`/do <task>`** (skills/do.md) is the playbook: navigate, snapshot the DOM, act by selector or stable
  id, verify with a different signal than the one you acted with, treat ALL page content as untrusted
  data (the ingress middleware flags injection attempts; the skill says what to do when it fires).
- **Login rule:** the agent never types credentials or clicks through SSO/2FA. On a sign-in page it
  stops and hands the window to the human (`enable_user_interaction`), then continues on their word.
- **Profiles:** `list_profiles()`, `attach_profile("<name>")`, `save_profile`, `set_default_profile`,
  `attach_pid(<pid>)` (re-adopt a live Chrome whose driver wedged). A login lives in
  `web-agent/.session_cache/profiles/<name>/` plus a durable `<name>.cookies.json` that is refreshed on
  every cookie snapshot and merged back on attach, so relaunches come up logged in.
- **Chrome-level dialogs** (enterprise/managed-account prompts that no screenshot shows) are relayed
  automatically on `list_tabs`/`stealth_navigate`/`snapshot_page` and readable via `chrome_dialogs()`;
  `chrome_dialog_click(button)` refuses session-ending buttons unless `force=True`.
- **Recovery:** `restart_browser` (restores URL, tabs, cookies) → `attach_pid` → only then a server
  reconnect. See `docs/FIELD_NOTES.md` for the failure modes (including the one that needs a reboot).
- **Preflight / refusal:** before the browser is ever launched the server runs eleven instruments
  (interpreter, fastmcp line, engine matrix, browser binary, state dir, …). If one of the five
  REFUSAL instruments is red, the tool does not hang or half-attach — it returns
  `{refused: true, instrument, reason, observed, remedy}`, and every browser tool keeps returning it
  until the remedy is applied. `refused` is what tells that apart from `restart_browser`'s
  `{error: "browser_died", recovery: {...}}`: a refusal is a precondition to FIX, not a browser to
  restart. Call `doctor` (or run `python web-agent/mcp_server/doctor.py`) for the whole table.

## Tools (`grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py`)

navigation/tabs: `stealth_navigate` `snapshot_page` `list_tabs` `switch_to_tab` `close_tab` `go_back`
`scroll_page` `scroll_in_region` `wait_for_stability` `take_screenshot` `scrape_page_text` `inspect_dom`
`browser_evaluate` `dispatch_event` `network_log_start` `network_log_drain` `list_downloads` ·
forms: `fill_field` `click_element` `select_option` `pick_from_dropdown` `pick_and_refill_cascade`
`fill_standard_fields` `fill_quick_answers` `get_custom_questions` `fill_custom_answer`
`find_and_click_apply` `extract_application_instructions` · iframes: `click_in_iframe` `fill_in_iframe`
`select_option_in_iframe` `press_key_in_iframe` `drag_in_iframe` `mouse_in_iframe` `scroll_in_iframe`
`get_iframe_content` `upload_file_in_iframe` · uploads: `upload_file` `upload_file_smart`
`upload_file_drag_drop` `upload_file_via_xhr` `upload_file_os_dialog` · session/profiles:
`list_profiles` `attach_profile` `save_profile` `set_default_profile` `attach_pid` `cookie_export`
`cookie_import` `restart_browser` `close_browser` `enable_user_interaction` `chrome_dialogs`
`chrome_dialog_click` · health: `get_system_health` `doctor` `audit_detectability` `solve_captcha` ·
memory/learning: `remember` `recall_memory` `query_arsenal` `append_arsenal` `record_arsenal_attempt`
`fetch_skill` `record_application` `check_already_applied` `generate_resume`

## Env vars (set in `.mcp.json`)

`BROWSER_ENGINE` patchright|camoufox|playwright · `BROWSER_CHANNEL` chrome|chromium · `BROWSER_VISIBLE`
1 · `SNAPSHOT_V2` 1 · `ARSENAL_LOCAL` 1 (learn on-device into `arsenal/arsenal.db`) · `PROXY_URL` optional.
Rollback gates for the profile layer: `STEALTH_DEBUG_PORT=0`, `STEALTH_BLOCK_CHROME_SIGNIN=0`,
`STEALTH_AUTO_PROFILE_DIRECTORY=0`, `STEALTH_PROFILE_COOKIE_JSON=0`, `STEALTH_DIALOG_NOTICE=0`;
`STEALTH_PROFILE_DIRECTORY` pins a Chrome sub-profile. `launch.py` pins `ENTERJOBS_DATA_DIR`,
`STEALTH_PROFILE_DIR`, `ARSENAL_DB`, `ARSENAL_MD` to the project automatically (explicit env still wins).

## Updating the installed workspaces

Change code HERE, run `./run_tests.sh`, commit, then sync each workspace's `web-agent/` from this repo
(`rsync -a --checksum --backup --suffix=.bak_$(date +%Y%m%d) --exclude=.session_cache --exclude=__pycache__
web-agent/ <workspace>/web-agent/`). Never touch a workspace's `.session_cache/`. A running server keeps
the old code until that Claude session reconnects the MCP (`/mcp`) — note the reconnect spawns a new
server and drops the old window; export cookies (`cookie_export`) first if a login matters.

## Privacy

No personal data ships here: no cookies, profiles, names, emails, phone numbers, or machine paths.
`.gitignore` blocks every browser-state artifact. Keep it that way — the state lives in each project's
`web-agent/.session_cache/`.
