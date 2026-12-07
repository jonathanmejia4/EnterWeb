# EnterWeb — stealth-browser MCP for agentic instances

A self-contained, copy-safe **stealth browser** exposed as an **MCP server** so a Claude Code
instance (or any MCP client) can drive a real Google Chrome with anti-detection — fingerprinting,
human-like input, iframe-aware form tooling, upload fallback ladders, prompt-injection screening of
page content, named login profiles that survive relaunches, and a learned "arsenal" of tactics for
hostile web forms. How many tools it exposes is whatever this prints:

```bash
grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py     # 73 at this commit
```

It is the packaged, PII-free form of the browser stack that has been running (and learning) across
several private workspaces. `web-agent/` here is the single source of truth going forward.

Every Windows-vs-macOS-vs-Linux difference lives behind one interface (`web-agent/hosts/`), and every
"which automation package drives which browser binary" decision behind another
(`web-agent/engines/`) — so one tree runs on all three operating systems, with OS branching confined
to `hosts/` (the few October-sync sites still outside it are listed under "The host layer" below).

## Install (new machine)

### macOS / Linux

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

Its browser step installs real Google Chrome, and falls back to the bundled Chromium:

```bash
python -m patchright install chrome        # real Google Chrome — the default channel
python -m patchright install chromium      # the bundled browser — the fallback channel
```

### Raspberry Pi 5 / arm64 Linux

`./install.sh --pi /path/to/project` — pinned deps in a venv (`requirements-pi.txt`), the distro
Chromium through a `google-chrome` shim (Google ships no Linux-arm64 Chrome), and an SSH-able stdio
launcher. See `docs/RASPBERRY_PI.md`.

### Windows (Git Bash / PowerShell) — measured 2026-09-08

`install.sh` needs `rsync` and symlinks, which Git Bash lacks; use the cross-platform wiring script
`install.py` instead, in a dedicated venv (the engine targets fastmcp 2.x — a machine-wide fastmcp
3/4 breaks it):

```bash
git clone git@github.com:<you>/EnterWeb.git && cd EnterWeb
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python -m patchright install chrome      # real Google Chrome — the default channel
.venv/Scripts/python -m patchright install chromium    # the bundled browser — the fallback channel
python install.py --python "$(pwd)/.venv/Scripts/python.exe" --profiles work,school,fun /path/to/project
PYTHON=.venv/Scripts/python ./run_tests.sh
```

`install.py` does install.sh's wiring step only (no pip, no browser download, no symlinks): copy
`web-agent/` + `arsenal/CUSTOM_FORM_ARSENAL.md` into the project, drop `skills/*.md` into
`.claude/commands/`, create `web-agent/.session_cache/chrome_profile`, merge the `stealth-browser`
server into the project's `.mcp.json` without touching other servers, and extend its `.gitignore`.
Flags: `--force` (overwrite existing skill files), `--python <interpreter>` (what to record in
`.mcp.json`; default: the one running it), `--profiles a,b,c` (pre-create named profiles),
`--visible 0|1` (`BROWSER_VISIBLE`). It is not Windows-only — it is the no-bash path on any OS.

### First thing after install, on any OS

```bash
python web-agent/mcp_server/doctor.py
```

It prints one row per preflight instrument, the engine x channel matrix and the resolved host —
launching nothing and creating nothing — and exits 1 if anything is red. Read the states as:

- **green** — that precondition holds.
- **yellow** — degraded but working; the browser still launches, and the exit code stays 0. A missing
  bundled Chromium when real Chrome is present, no `psutil`, no `node` for the injection scanner, and
  a pinned state dir that does not exist YET (`state_dir_missing_creatable` — the first launch creates
  it, exactly as it always has) are all yellow.
- **red** — a precondition the operator must fix. Every red and yellow row carries the exact command
  that clears it. If one of the REFUSAL instruments is red, browser tools refuse instead of
  hanging (see "How an agent uses it" below).

Run bare it reports `state_dir` red with reason `state_dir_unpinned` and exits 1, which is the truth:
an unpinned run falls through to the machine-wide app-data dir and would share one cookie jar across
every copy of the workspace. Starting through `launch.py` (which pins AND creates) is the fix; so is
setting `ENTERJOBS_DATA_DIR` yourself. The same instruments are also the `doctor` MCP tool;
`python web-agent/mcp_server/doctor.py --json` emits them as JSON, and
`python -m mcp_server.doctor` from inside `web-agent/` is the module form. See
`docs/STEALTH_BROWSER_REFERENCE.md` §3c.

### Per-directory isolation

Every wired directory owns its own cookie pool (`web-agent/.session_cache/`) and the named profiles
inside it (`profiles/work`, `profiles/school`, ...) — `attach_profile("work")` launches Chrome on that
identity, `save_profile("fun")` snapshots the live one, `set_default_profile` picks the one that
launches by default in that directory.

### The host layer and the closed-world rule

Every Windows-vs-macOS-vs-Linux difference lives in **`web-agent/hosts/`** — one `Host` object,
resolved once at import, that the engine calls instead of branching. To see the OS-specific behaviour
this box gets, and the measured fact behind each one, read `web-agent/hosts/windows.py`; the shared
POSIX behaviour is `hosts/base.py`. Nothing outside that package may name an OS — the gate is

```bash
grep -rn "os.name\|sys.platform\|platform.system" web-agent --include=*.py
```

Enumerate the result from that command, never from memory. Hits belong under `web-agent/hosts/`,
plus this allowlist:

- `engines/base.py` — a comment forbidding those literals inside `engines/`.
- the test suites, which must be able to name an OS in order to test one:
  `mcp_server/profile_upgrade/hosts_test.py` (asserts `resolve()` matches this box, gates one
  Windows-only assertion, and checks the `os_name` key of `describe()`), and the `os.name == "nt"`
  skips in `profile_upgrade/signin_pref_test.py` and `profile_upgrade/mcp_cookie_json_test.py` for the
  POSIX file-mode assertions NTFS cannot satisfy.
- `profile_upgrade/_move_check.py` — the move spec's own string literals (`"ifbody:os.name == 'nt'"`)
  naming the branches it extracts and compares.
- `hostname` false positives: the `.` in `os.name` is a regex wildcard, so `urlparse(...).hostname`
  and similar match in `mcp_server/stealth_browser.py`, `anti_detection/mysterium_proxy.py`,
  `applicator/email_discovery.py`, `applicator/form_adapters/learned.py` and
  `applicator/form_adapters/vision.py`.
- **known debt from the 2026-10-06 merge:** the October engine sync predates `hosts/` and still
  branches on the OS in `anti_detection/browser_pool.py` (the Windows-only K4/K5 os_crypt gates,
  `wait_plain_chrome_exit`), `mcp_server/stealth_browser.py` (`_resolve_timezone_id`,
  `show_file_preview`) and `anti_detection/chrome_locator.py`, plus two selftests that fake the
  platform to reach those paths. Moving them behind Host methods is a follow-up;
  `docs/STEALTH_BROWSER_REFERENCE.md` §3a lists them.

`docs/STEALTH_BROWSER_REFERENCE.md` §3a carries the second sweep — the grep for OS-specific behaviour
that names no such literal (`pbcopy`, `SingletonLock`, `chrome.exe`, `fcntl`, `msvcrt`, …).

### Tests

Run the test suite (headless, throwaway profiles, real Chrome on temp caches, ~2 min):
`./run_tests.sh` (`./run_tests.sh quick` for the no-browser suites). It runs three phases: the
no-browser unit selftests (the `UNIT_TESTS` list — fake fixtures only, no Chrome), the pytest suite
in `web-agent/tests/` (skipped with a note when pytest is not installed), and the profile-layer suites
(the `QUICK`/`ALL` lines). Each suite prints its own `PASS`/`FAIL` or `RESULT n / m` lines and the run
ends in `ALL SUITES PASSED` or `SOME SUITES FAILED`. On Windows pass the venv interpreter:
`PYTHON=.venv/Scripts/python ./run_tests.sh`. The suites never touch any project's `.session_cache/` —
they run a throwaway copy of `web-agent/` in a temp dir and reap the Chrome processes they started
there.

`web-agent/mcp_server/profile_upgrade/_move_check.py` is the separate structural gate: run standalone
from a checkout, it proves the macOS/Linux bodies that moved into `hosts/` are syntactically identical
to their originals, and prints its own `RESULT n / m`.

## Layout

```
EnterWeb/
  install.sh                 installer / project wiring, bash (see above; `--pi` for Raspberry Pi / arm64)
  install.py                 the same wiring step without bash/rsync/symlinks (Windows, and anywhere)
  run_tests.sh               test runner (unit selftests + pytest + the QUICK/ALL profile suites)
  requirements.txt           Python deps (+ optional engines commented)
  requirements-pi.txt        exact pins for Raspberry Pi / arm64 Linux (fastmcp 2.14.4 / mcp 1.26.0 / patchright 1.58.2)
  platform/pi/               Pi launchers: bin/google-chrome (Chromium shim), bin/stealth-mcp (stdio/SSH entry),
                             bin/pi-browser (plain touch browser for signing in), mcp_selftest.py
  .mcp.json.example          the server registration (relative launch.py = copy-safe)
  web-agent/                 THE ENGINE (identical in every installed workspace)
    requirements.txt         the engine's own dependency list
    README.md                the engine-side view of hosts/, engines/ and the doctor
    hosts/                   THE HOST LAYER — every OS difference, resolved once (see above)
                             __init__.py  resolve() -> the Host for this box (ENTERWEB_HOST overrides)
                             base.py      the Host interface + the shared POSIX behaviour
                             macos.py  windows.py  linux.py   the three concrete hosts
    engines/                 THE ENGINE x CHANNEL MATRIX — which package drives which binary, in
                             what order, for which need
                             __init__.py  resolve(need=...) -> Resolution; matrix() -> every row
                             base.py      the Engine interface + ChromiumEngine
                             channels.py  chrome | chromium | msedge | bundled, and the order rule
                             camoufox.py  patchright.py  playwright.py   the three engines
    mcp_server/
      launch.py              self-locating launcher: pins every state path to <project>/web-agent/.session_cache
      _pins.py               that pinning, shared — launch.py creates + pins, doctor.py only pins
      preflight.py           the side-effect-free instruments + the refusal envelope
      doctor.py              `python web-agent/mcp_server/doctor.py` — the table, the matrix, the host
      stealth_browser.py     the MCP server (count: `grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py`)
      app_paths.py           where state lives: ENTERJOBS_DATA_DIR, else the repo cache, else app-data
      login_data_store.py    shared saved-password (Login Data) store across pool profiles — local only
      _*_selftest.py         no-browser unit selftests (login-wall handoff, keychain, timezone)
      _security_middleware.py + injection_scan.cjs   ingress screening of page text for prompt injection
      agent_memory.py  arsenal_client.py  _local_arsenal.py  skills_client.py  profile_seed.py
      _measurement.py        the supporting modules the server imports
      profile_upgrade/       the test suites + the history of the profile/dialog upgrade:
                             signin_pref_test.py dialog_classify_test.py hosts_test.py engines_test.py
                             doctor_test.py pool_test.py subprofile_test.py mcp_client_test.py
                             mcp_cookie_json_test.py mcp_dialog_test.py   (what run_tests.sh runs)
                             _move_check.py + _moved_bodies.json  the hosts/ move gate (run standalone)
                             attach_experiment.py click_confirm.py click_dialog.py dice_header_test.py
                             patch2.py patch3.py patch_pool.py patch_server.py peek_contexts.py
                             peek_dialog.py peek_text.py   one-shot field probes + historical patches
                             README.md
      PROFILE_UPGRADE_PLAN.md  design + field results of named profiles, attach-by-PID, Chrome dialogs
    anti_detection/          browser_pool.py (launch ladder over engines/, fingerprints, profiles + leased
                             profile pool, debug port, dialogs, plain-Chrome login handoff),
                             browser_compat.py (a thin shim over engines/), chrome_locator.py (real-Chrome
                             resolver), detectability_audit.py, proxies, captcha routing, _*_selftest.py
    tests/                   pytest: detectability-audit engine, chrome_locator, bundled-Chromium risk gate,
                             local skills/arsenal mode, the sync-review loose ends
    applicator/              human_behavior (mouse/typing), page_awareness, page_map (the visionless
                             snapshot model), form adapters, upload ladders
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
  **Before blaming the launch path, check the main-world patch.** Measured 2026-10-09 (Windows,
  Chrome 154): every launch path — persistent, ephemeral, CDP attach, debug port on or off, warm or
  fresh profile — reached Google's password step *without* the MCP's main-world patch, and every one was
  rejected *with* it. The cause was `MAIN_WORLD_STEALTH_JS` (a `Navigator.prototype.webdriver` getter
  plus a `Function.prototype.toString` Proxy, injected by `_enable_main_world_stealth`): the patch is
  itself the tell. Chrome launched by Patchright already reads a native `navigator.webdriver === false`
  in the main world, so `STEALTH_MAIN_WORLD=auto` (default) now injects only when the main world does
  NOT already read a native false. Never force it `on` for Google work, and re-run this A/B (same
  launch, patch on vs off, type only the email and press Next) before adding any new main-world
  patch.
- **Profile pool (opt-in):** `launch.py` pins one profile per workspace (`STEALTH_PROFILE_DIR`). If you
  unset that, each server instead leases the warmest free slot of a small pool (`STEALTH_PROFILE_POOL_SIZE`,
  default 5) via a `.ej_lease` marker so parallel sessions never share a Chrome profile;
  `switch_session(target)` moves to another slot/profile dir and refuses one a live instance holds.
  Cookie + fingerprint snapshots are per profile (`<profile>/cookies_snapshot.json`).
- **Organic arrival:** cross-site `stealth_navigate` goes through a search-result click
  (`organic_navigate`) so the destination sees a normal cross-site Referer; same-site stays direct; any
  failure falls back to a direct load.

- **Check the box first:** the `doctor` tool runs the same instruments as
  `python web-agent/mcp_server/doctor.py` and answers "can this box launch a browser, and if not, what
  is the exact command that fixes it" — without launching or creating anything.
- **Preflight / refusal:** before the browser is ever launched the server runs every instrument
  (interpreter, fastmcp line, engine matrix, browser binary, state dir, …). If one of the
  REFUSAL instruments — `python_version`, `fastmcp_line`, `engine_matrix`, `browser_executable`,
  `state_dir` — is red, the tool does not hang or half-attach; it returns

  ```jsonc
  {"refused": true, "instrument": "fastmcp_line", "reason": "fastmcp_major_unsupported",
   "observed": "fastmcp 4.1.0 — this server is written against the 2.x API",
   "remedy": "pip install \"fastmcp>=2.14,<3\""}
  ```

  and every browser tool keeps returning it until the remedy is applied. `remedy` is the command to
  run. The `refused` key is what tells this apart from a dead browser, whose payload carries no
  `refused` and reads `{"error": "browser_died", "recovery": {"action": "call_restart_browser", ...}}`:
  a refusal is a precondition to FIX, not a browser to restart. Results are cached ~30s, and
  `restart_browser` — the "I applied the remedy, try again" gesture — clears that cache before it
  respawns, so a fixed box stops being refused immediately instead of waiting out the TTL. A yellow
  instrument never refuses. Call `doctor` for the whole table.

## Tools (`grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py`)

navigation/tabs: `stealth_navigate` `snapshot_page` `list_tabs` `switch_to_tab` `close_tab` `go_back`
`scroll_page` `scroll_in_region` `wait_for_stability` `take_screenshot` `scrape_page_text` `inspect_dom`
`browser_evaluate` `dispatch_event` `network_log_start` `network_log_drain` `list_downloads` ·
forms: `fill_field` `click_element` `select_option` `pick_from_dropdown` `pick_and_refill_cascade`
`fill_standard_fields` `fill_quick_answers` `get_custom_questions` `fill_custom_answer`
`find_and_click_apply` `extract_application_instructions` `organic_navigate` `show_file_preview` · iframes: `click_in_iframe` `fill_in_iframe`
`select_option_in_iframe` `press_key_in_iframe` `drag_in_iframe` `mouse_in_iframe` `scroll_in_iframe`
`get_iframe_content` `upload_file_in_iframe` (`click_element`, `click_in_iframe` and `mouse_in_iframe`
take `button` = left/right/middle and `click_count` for right- and double-clicks) · uploads: `upload_file` `upload_file_smart`
`upload_file_drag_drop` `upload_file_via_xhr` `upload_file_os_dialog` · session/profiles:
`list_profiles` `attach_profile` `save_profile` `set_default_profile` `attach_pid` `cookie_export`
`cookie_import` `clear_cookies` `grant_permissions` `clear_permissions` `restart_browser` `reconnect_browser` `switch_session` `close_browser`
`enable_user_interaction` `resolve_security_wall_login` `chrome_dialogs` `chrome_dialog_click` · health: `get_system_health` `doctor` `audit_detectability` `solve_captcha` ·
memory/learning: `remember` `recall_memory` `query_arsenal` `append_arsenal` `record_arsenal_attempt`
`fetch_skill` `record_application` `check_already_applied` `generate_resume`

## Env vars (set in `.mcp.json`)

**Which browser starts.** Both variables are read by `web-agent/engines/`, which resolves them once
into an (engine, channel) plan plus its fallbacks. Enumerate the grid, never remember it — `doctor`
prints it, and so does:

```bash
python -c "import sys; sys.path.insert(0,'web-agent'); import engines; [print(r) for r in engines.matrix()]"
```

- `BROWSER_ENGINE` — `patchright` (the default) | `playwright` | `camoufox`. The fall-through is
  **patchright, then playwright**. Camoufox is Firefox and is **opt-in only**: it is reached solely
  when `BROWSER_ENGINE` names it exactly, never through the fall-through, and never on the persistent
  or CDP-attach paths, which are Chromium-only.
  **Behavior change vs main, ruled and accepted (R-A):** `BROWSER_ENGINE=playwright` now actually
  selects Playwright. Main's selection chain tested `elif PATCHRIGHT_AVAILABLE:` first, so an explicit
  `playwright` preference was silently overridden wherever patchright was installed — contradicting
  `browser_compat.py`'s own documented meaning of the value ("`playwright` → use standard Playwright").
  This is a deliberate change on macOS as well as Windows, and it is confined to that one value:
  unset, `""`, `patchright`, `camoufox` (installed or not), a bogus name, a wrong case and
  `" camoufox"` all resolve exactly as they did before, asserted row by row in
  `web-agent/mcp_server/profile_upgrade/engines_test.py` section f2. Nothing shipped here points at
  the changed row — `.mcp.json.example`, `install.py` and `install.sh` all set `patchright`.
- `BROWSER_CHANNEL` — `chrome` (the default) | `chromium` | `msedge` | `""` (the engine's own bundled
  browser). A binary the host cannot find is reported as a `resolve()` reason line, never as a silent
  reordering of the channels.

**Where state lives.** `ENTERJOBS_DATA_DIR` (cookie jar, fingerprint snapshot, profiles), plus
`STEALTH_PROFILE_DIR`, `ARSENAL_DB` and `ARSENAL_MD`. `launch.py` pins all four through
`mcp_server/_pins.py`, derived from `_pins.py`'s own location
(`<project>/web-agent/.session_cache/...`) — that is what makes a copied workspace get isolated browser
state with zero config edits. An explicit value in `.mcp.json` or the shell always wins (the pinning
is `setdefault`). `doctor.py` pins the same paths with `create=False`, so it diagnoses exactly what the
server would use and creates nothing. A pinned `ENTERJOBS_DATA_DIR` that does not exist yet is
**yellow, not red** (`state_dir_missing_creatable`): the launch path has always created that tree on
first use, so refusing it would take away a configuration that launches today. `~` is expanded exactly
as `app_paths.data_dir()` expands it.

**Everything else:** `BROWSER_VISIBLE` 1 (headed) · `SNAPSHOT_V2` 1 · `ARSENAL_LOCAL` 1 (learn
on-device into `arsenal/arsenal.db`) · `PROXY_URL` optional. Rollback gates for the profile layer:
`STEALTH_DEBUG_PORT=0`, `STEALTH_BLOCK_CHROME_SIGNIN=0`, `STEALTH_AUTO_PROFILE_DIRECTORY=0`,
`STEALTH_PROFILE_COOKIE_JSON=0`, `STEALTH_DIALOG_NOTICE=0`; `STEALTH_PROFILE_DIRECTORY` pins a Chrome
sub-profile.

**Engine knobs synced 2026-10:** `STEALTH_ORGANIC_NAV=0` (disable organic cross-site arrival) ·
`STEALTH_TIMEZONE_ID` (force an IANA zone; default = the machine's own) · `STEALTH_PROFILE_POOL=0` /
`STEALTH_PROFILE_POOL_SIZE` / `STEALTH_POOL_PER_WORKSPACE=1` (profile pool) · `STEALTH_CHROME_PATH`
(explicit Chrome binary for the `executable_path` rung) · `STEALTH_ACCEPT_BUNDLED_CHROMIUM=1` (the
server refuses Patchright's bundled Chromium by default — a detection risk — opt in only when real
Chrome can't be installed) · `POTATO_BROWSER=1` (RAM cap for weak machines, default off) ·
`ENTERJOBS_WARM_PREFLIGHT=1` (check for a warm Google session before a run, default off) ·
`STEALTH_RESTORE_TABS=1` (default; a fresh persistent launch re-opens the profile's last tabs from
`<profile>/last_tabs.json` inside the controlled window — never Chrome-native restore, which BS-2
showed opens a second window outside CDP; the list is saved on close, profile switch, and ~2 s after
any tab navigates or closes, so a hand-closed or killed window is still remembered; `0` = the old
one-blank-tab launch) ·
`STEALTH_MAIN_WORLD=auto|on|off` (main-world `navigator.webdriver` patch; `auto`, the default, skips it
when the page already reads a native `false` — the patch trips Google sign-in; `on` restores the old
always-inject behavior).
`ENTERJOBS_*` names are kept for compatibility with the upstream stack.

**For tests only:** `ENTERWEB_HOST=macos|windows|linux` forces `hosts.resolve()` to return another
OS's Host, which is how `hosts_test.py` exercises all three hosts' pure-Python parts on one box;
anything that would shell out to a binary this OS lacks prints an explicit `SKIP` rather than passing.
Preflight adds **no** env var of its own — an instrument that could be forced red from the environment
would be a hole in the refusal gate.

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
