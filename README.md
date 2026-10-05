# EnterWeb — stealth-browser MCP for agentic instances

A self-contained, copy-safe **stealth browser** exposed as an **MCP server** (72 tools) so a Claude Code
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

Run the test suite (headless, throwaway profiles, ~2 min): `./run_tests.sh` (`./run_tests.sh quick` for
the no-browser suites). Expected: 13 unit selftests + the pytest suite (26) + 94 profile-layer checks, all PASS.

**Raspberry Pi 5 / arm64 Linux:** `./install.sh --pi /path/to/project` — pinned deps in a venv, the
distro Chromium through a `google-chrome` shim, and an SSH-able stdio launcher. See `docs/RASPBERRY_PI.md`.

## Layout

```
EnterWeb/
  install.sh                 installer / project wiring (see above)
  run_tests.sh               test runner (unit selftests + pytest + 7 profile suites)
  requirements.txt           Python deps (+ optional engines commented)
  requirements-pi.txt        exact pins for Raspberry Pi / arm64 Linux (fastmcp 2.14.4 / mcp 1.26.0 / patchright 1.58.2)
  platform/pi/               Pi launchers: bin/google-chrome (Chromium shim), bin/stealth-mcp (stdio/SSH entry),
                             bin/pi-browser (plain touch browser for signing in), mcp_selftest.py
  .mcp.json.example          the server registration (relative launch.py = copy-safe)
  web-agent/                 THE ENGINE (identical in every installed workspace)
    mcp_server/
      launch.py              self-locating launcher: pins every state path to <project>/web-agent/.session_cache
      stealth_browser.py     the MCP server (72 tools)
      login_data_store.py    shared saved-password (Login Data) store across pool profiles — local only
      _*_selftest.py         no-browser unit selftests (login-wall handoff, keychain, timezone)
      _security_middleware.py + injection_scan.cjs   ingress screening of page text for prompt injection
      profile_upgrade/       test suites + the history of the profile/dialog upgrade
      PROFILE_UPGRADE_PLAN.md  design + field results of named profiles, attach-by-PID, Chrome dialogs
    anti_detection/          browser_pool.py (engine cascade, fingerprints, profiles + leased profile pool,
                             debug port, dialogs, plain-Chrome login handoff), chrome_locator.py (real-Chrome
                             resolver), proxies, captcha routing, detectability audit, _*_selftest.py
    tests/                   pytest: detectability-audit engine, chrome_locator, bundled-Chromium risk gate
    applicator/              human_behavior (mouse/typing), page_awareness, form adapters, upload ladders
  arsenal/CUSTOM_FORM_ARSENAL.md   the learned tool-combination playbook for hostile forms
  skills/                    Claude Code slash commands: do.md (autonomous web task), audit-browser.md (full audit),
                             audit-stealth.md (fast audit gate), restart-browser.md (crash recovery)
  docs/                      FIELD_NOTES.md (operating knowledge), STEALTH_AUDIT_SPEC.md (detection-vector catalog),
                             STEALTH_BROWSER_REFERENCE.md (engine reference), SITE_NOTES_HALO_LMS.md (one LMS, selectors verbatim),
                             RASPBERRY_PI.md (arm64 setup), SESSION_CACHE_README.txt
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
- **Recovery:** `restart_browser` (restores URL, tabs, cookies) → `reconnect_browser` (blunt respawn) →
  `attach_pid` → only then a server reconnect. See `docs/FIELD_NOTES.md` for the failure modes (including
  the one that needs a reboot).
- **Google "browser may not be secure" wall:** `snapshot_page` reports a `security_wall`;
  `resolve_security_wall_login()` releases the profile, opens a plain un-automated Chrome on it for the
  human to sign in, waits for it to close, and relaunches the agent browser signed in.
- **Profile pool (opt-in):** `launch.py` pins one profile per workspace (`STEALTH_PROFILE_DIR`). If you
  unset that, each server instead leases the warmest free slot of a small pool (`STEALTH_PROFILE_POOL_SIZE`,
  default 5) via a `.ej_lease` marker so parallel sessions never share a Chrome profile;
  `switch_session(target)` moves to another slot/profile dir and refuses one a live instance holds.
  Cookie + fingerprint snapshots are per profile (`<profile>/cookies_snapshot.json`).
- **Organic arrival:** cross-site `stealth_navigate` goes through a search-result click
  (`organic_navigate`) so the destination sees a normal cross-site Referer; same-site stays direct; any
  failure falls back to a direct load.

## Tools (72)

navigation/tabs: `stealth_navigate` `snapshot_page` `list_tabs` `switch_to_tab` `close_tab` `go_back`
`scroll_page` `scroll_in_region` `wait_for_stability` `take_screenshot` `scrape_page_text` `inspect_dom`
`browser_evaluate` `dispatch_event` `network_log_start` `network_log_drain` `list_downloads` ·
forms: `fill_field` `click_element` `select_option` `pick_from_dropdown` `pick_and_refill_cascade`
`fill_standard_fields` `fill_quick_answers` `get_custom_questions` `fill_custom_answer`
`find_and_click_apply` `extract_application_instructions` `organic_navigate` `show_file_preview` · iframes: `click_in_iframe` `fill_in_iframe`
`select_option_in_iframe` `press_key_in_iframe` `drag_in_iframe` `mouse_in_iframe` `scroll_in_iframe`
`get_iframe_content` `upload_file_in_iframe` · uploads: `upload_file` `upload_file_smart`
`upload_file_drag_drop` `upload_file_via_xhr` `upload_file_os_dialog` · session/profiles:
`list_profiles` `attach_profile` `save_profile` `set_default_profile` `attach_pid` `cookie_export`
`cookie_import` `clear_cookies` `restart_browser` `reconnect_browser` `switch_session` `close_browser`
`enable_user_interaction` `resolve_security_wall_login` `chrome_dialogs` `chrome_dialog_click` · health: `get_system_health` `audit_detectability` `solve_captcha` ·
memory/learning: `remember` `recall_memory` `query_arsenal` `append_arsenal` `record_arsenal_attempt`
`fetch_skill` `record_application` `check_already_applied` `generate_resume`

## Env vars (set in `.mcp.json`)

`BROWSER_ENGINE` patchright|camoufox|playwright · `BROWSER_CHANNEL` chrome|chromium · `BROWSER_VISIBLE`
1 · `SNAPSHOT_V2` 1 · `ARSENAL_LOCAL` 1 (learn on-device into `arsenal/arsenal.db`) · `PROXY_URL` optional.
Rollback gates for the profile layer: `STEALTH_DEBUG_PORT=0`, `STEALTH_BLOCK_CHROME_SIGNIN=0`,
`STEALTH_AUTO_PROFILE_DIRECTORY=0`, `STEALTH_PROFILE_COOKIE_JSON=0`, `STEALTH_DIALOG_NOTICE=0`;
`STEALTH_PROFILE_DIRECTORY` pins a Chrome sub-profile.
Engine knobs synced 2026-10: `STEALTH_ORGANIC_NAV=0` (disable organic cross-site arrival) ·
`STEALTH_TIMEZONE_ID` (force an IANA zone; default = the machine's own) · `STEALTH_PROFILE_POOL=0` /
`STEALTH_PROFILE_POOL_SIZE` / `STEALTH_POOL_PER_WORKSPACE=1` (profile pool) · `STEALTH_CHROME_PATH`
(explicit Chrome binary) · `STEALTH_ACCEPT_BUNDLED_CHROMIUM=1` (the server refuses Patchright's bundled
Chromium by default — a detection risk — opt in only when real Chrome can't be installed) ·
`POTATO_BROWSER=1` (RAM cap for weak machines, default off) · `ENTERJOBS_WARM_PREFLIGHT=1` (check for a
warm Google session before a run, default off). `ENTERJOBS_*` names are kept for compatibility with the
upstream stack. `launch.py` pins `ENTERJOBS_DATA_DIR`,
`STEALTH_PROFILE_DIR`, `ARSENAL_DB`, `ARSENAL_MD` to the project automatically (explicit env still wins).

## Updating the installed workspaces

Change code HERE, run `./run_tests.sh`, commit, then sync each workspace's `web-agent/` from this repo
(`rsync -a --checksum --backup --suffix=.bak_$(date +%Y%m%d) --exclude=.session_cache --exclude=__pycache__
web-agent/ <workspace>/web-agent/`). Never touch a workspace's `.session_cache/`.
The 2026-10 sync (engine caught up with the in-house stack's June–September fixes) moves cookie and
fingerprint snapshots INTO the profile dir; the old `<.session_cache>/cookies_snapshot.json` is still read
as a fallback, so a synced workspace keeps its logins. A running server keeps
the old code until that Claude session reconnects the MCP (`/mcp`) — note the reconnect spawns a new
server and drops the old window; export cookies (`cookie_export`) first if a login matters.

## Privacy

No personal data ships here: no cookies, profiles, names, emails, phone numbers, or machine paths.
`.gitignore` blocks every browser-state artifact. Keep it that way — the state lives in each project's
`web-agent/.session_cache/`.
