# Stealth Browser MCP — Complete Reference (EnterWeb)

> The anti-detection browser that serves as Claude's "hands." This doc is the single source of
> truth for this package: what it is, every file + path, the tools, anti-detection, the arsenal,
> downloads, isolation, config, reload mechanics, and the hard-won lessons.

---

## 1. What it is

An **MCP (stdio) server** that drives **Patchright** (a hardened Playwright fork) running **real
Google Chrome** with a full anti-detection stack. Claude = brain; this = body. The packaged server
(`web-agent/mcp_server/`) exposes whatever `grep -c '^@mcp.tool'
web-agent/mcp_server/stealth_browser.py` counts — 73 at this commit.

This package is a portable, self-contained fork of a larger internal engine. That larger engine
also has a job-application-automation variant with a served, cross-user arsenal API and a rotating
multi-slot browser-profile pool — **that variant is not part of this package.** Here, everything
runs local and on-device: a local SQLite arsenal (`ARSENAL_LOCAL=1`), a pinned/named browser
profile set, and an orphan reaper scoped to this package's own process tree, so it can never
affect any other browser-automation process running on the same machine.

---

## 2. File map (this repo)

```
README.md                        install, layout, tools, env vars (the front door)
install.sh                       Setup script — deps + Chrome + project wiring (bash: macOS/Linux)
install.py                       the wiring step alone, no bash/rsync/symlinks (Windows, and anywhere)
run_tests.sh                     Test runner — the suite list is its QUICK/ALL lines
requirements.txt                 Python dependencies
.mcp.json.example                MCP registration template — copy to .mcp.json and fill in

web-agent/
  README.md                      the engine-side view of hosts/, engines/ and the doctor
  requirements.txt               the engine's own dependency list
  hosts/                         THE HOST LAYER — every OS difference, in one place
    __init__.py                  resolve() -> the Host for this box (ENTERWEB_HOST overrides it)
    base.py                      the shared POSIX behaviour + the Host interface
    macos.py                     macOS-only: memory_pressure/vm_stat, pbcopy, osascript,
                                  ~/Library/Application Support, Retina DPR, the `ps -ax` fallback
    windows.py                   every nt branch measured 2026-09-08 (see section 3a)
    linux.py                     MacHost with the four macOS-only behaviours turned back off
  engines/                       THE ENGINE x CHANNEL MATRIX — which package drives which
                                  browser binary, in what order, for which need
    __init__.py                  resolve(need=...) -> Resolution; matrix() -> every row
    base.py                      the Engine interface + ChromiumEngine (the shared body)
    channels.py                  chrome | chromium | msedge | bundled, and the order rule
    camoufox.py                  Tier 1, Firefox — ephemeral launches ONLY
    patchright.py                Tier 2, Chromium — the default on every box
    playwright.py                Tier 3, Chromium — last resort
  mcp_server/
    launch.py                    Entry point
    _pins.py                     the self-relative path pinning launch.py and doctor.py SHARE
                                  (create=True for the launcher, create=False for the doctor)
    preflight.py                 THE INSTRUMENTS - the side-effect-free probes + the refusal
                                  envelope the launch path raises (see section 3c)
    doctor.py                    the CLI over those instruments: the table, the matrix, the host
    stealth_browser.py           The MCP server — defines all tools, the download CDP
                                  listener, the orphan reaper, audit_detectability,
                                  snapshot logic
    _security_middleware.py      Guardrails wrapped around tool calls
    injection_scan.cjs           Prompt-injection scanner — reads all untrusted text,
                                  de-obfuscates it, classifies attack_class
    profile_upgrade/             THE TEST SUITES (what run_tests.sh runs: signin_pref,
                                  dialog_classify, hosts, engines, doctor, pool, subprofile,
                                  mcp_client, mcp_cookie_json, mcp_dialog) + _move_check.py and
                                  _moved_bodies.json (the hosts/ move gate, run standalone) + the
                                  one-shot field probes and historical patch scripts from the
                                  named-profile / Chrome-dialog upgrade
    PROFILE_UPGRADE_PLAN.md      Design notes for the named-profile system
    (+ supporting modules alongside these: arsenal_client.py, agent_memory.py,
     app_paths.py, profile_seed.py, skills_client.py, _local_arsenal.py,
     _measurement.py, and their own tests test_security_middleware.py +
     injection_scan.test.cjs)
  anti_detection/                Engine: browser launch, fingerprinting, CAPTCHA
                                  routing, proxy support — browser_pool.py,
                                  detectability_audit.py, captcha_router.py,
                                  captcha_solver.py, browser_compat.py, etc.
  applicator/                    Perception + form-fighting — page_map.py (the
                                  visionless snapshot model), page_awareness.py,
                                  human_behavior.py, form_adapters/, plus a set of
                                  job-application-specific modules that stay dormant
                                  unless their own tool is explicitly called

arsenal/
  CUSTOM_FORM_ARSENAL.md         The tool-combination ladders — read before fighting
                                  a new hostile form
  arsenal.db                     Local SQLite bandit store (created on first
                                  append_arsenal call)

skills/
  do.md                          The general-purpose autonomous web-task skill
  audit-browser.md               The detectability-audit runbook

docs/
  STEALTH_BROWSER_REFERENCE.md   this file
  FIELD_NOTES.md                 operating knowledge + the failure modes
  STEALTH_AUDIT_SPEC.md          the detection-vector catalog
  SITE_NOTES_HALO_LMS.md         one LMS, selectors verbatim
  SESSION_CACHE_README.txt       what lives in a .session_cache/ and why it is never committed
```

---

## 3. Engine & launch (`web-agent/anti_detection/browser_pool.py`)
- `BROWSER_ENGINE=patchright` · `BROWSER_CHANNEL=chrome` (real Apple-signed Chrome — TCC-trusted for camera/mic, less detectable than bundled Chromium) · `BROWSER_VISIBLE=1` (headed; `HEADLESS = getenv("BROWSER_VISIBLE") != "1"`). Both are resolved by `engines/` — see §3b.
- `launch_persistent_context` → logins/cookies/tabs persist + restore after crashes.
- Stealth flags: `--disable-blink-features=AutomationControlled`, `--accept-lang=en-US,en`, `--font-render-hinting=none`, `--window-size`, sandbox **enabled** locally. Container-only: `--no-sandbox`, `--disable-gpu` (gated by `IS_DOCKER`/`RAILWAY_ENVIRONMENT`).

---

## 3a. The host layer (`web-agent/hosts/`)

Every OS difference the engine has lives behind one object. `hosts.resolve()` is called once, at
import, by `browser_pool.py`, `stealth_browser.py`, `launch.py` and `app_paths.py`; those four call
the host instead of testing `os.name` / `sys.platform`. The public helper names they used to own
(`_profile_lock_state`, `copy_profile_dir`, `profile_cookie_count`, `find_chrome_pid_for_profile`,
`_pid_alive`, `_device_scale_factor`, `_check_memory_pressure`, `_check_cpu_pressure`, …) are all
still there as thin delegations, so nothing that imported them broke.

**What the Host owns:** `lock_state` · `clear_stale_lock` · `lock_names` / `copy_lock_names` ·
`copy_profile_dir` · `cookie_db_candidates` / `cookie_count` · `secure_write_json` · `flock` ·
`spawn_server` · `iter_processes` / `iter_chrome_processes` / `chrome_pid_for_profile` ·
`is_chrome_process` · `pid_alive` · `parent_alive` · `kill` · `memory_pressure` / `cpu_pressure` ·
`copy_to_clipboard` · `drive_file_open_dialog` · `platform_data_dir` · `device_scale_factor` ·
`browser_executable` · `describe`.

**The two pressure vocabularies are deliberately different** and must stay that way:
`memory_pressure().level` ∈ {`none`,`warn`,`critical`}, `cpu_pressure().level` ∈
{`none`,`moderate`,`high`,`critical`}. `stealth_browser._system_health` bridges them: it normalizes `warn`/`warning` to `moderate`
and any unrecognized level to `moderate` (uncertain -> cautious) before looking up
`{'none':0,'moderate':1,'high':2,'critical':3}` — added after a missing `warn` row raised KeyError
inside `restart_browser` on an 80–90% RAM box (the September fix and October's PL-6-fix, merged
2026-10-06).

**Measured Windows facts** (Windows 11 / CPython 3.12.10 / Chrome 152, 2026-09-08), each carried by
the method that implements it in `hosts/windows.py`:

| fact | effect |
|---|---|
| Chrome holds `Default/Network/Cookies` (+ `-journal`, `Sessions/*`) with an exclusive share mode | copies raise `[WinError 32]`; even sqlite `immutable=1` fails → tolerant copy + temp-copy cookie read |
| no `SingletonLock` symlink | the lock is `<user-data-dir>/lockfile` + the process table |
| `os.execv` does not replace the process | `launch.py` stays alive as the server's parent |
| NTFS has no POSIX mode bits | `chmod(0o600)` is cosmetic; the tests skip that assertion |
| `psutil.getloadavg()` is `(0,0,0)` | CPU pressure uses `cpu_percent(1.0)` with 90/70/40 thresholds |
| `os.kill(exited_pid, 0)` does not raise | the POSIX liveness idiom calls dead processes alive → psutil |
| Windows does not reparent orphans and recycles pids | parent-liveness compares `create_time`, not `ppid<=1` |
| the process name is `chrome.exe` | the case-sensitive `"Chrome" in name` test never matched |
| there is no `fcntl` | the cross-process lock is `msvcrt.locking` |

The last three were live Windows bugs with no `os.name` literal anywhere near them, so they were
invisible to the closed-world grep; fixing them is a Windows **behaviour change** and the macOS/Linux
paths are untouched.

**The closed-world rule.** `web-agent/hosts/` is the only place in `web-agent/` allowed to name an
operating system:

```bash
grep -rn "os.name\|sys.platform\|platform.system" web-agent --include=*.py
```

Hits belong under `web-agent/hosts/`, plus this allowlist — enumerate it from the command, never
from memory:

| where | why it is allowed |
|---|---|
| `engines/base.py` | a comment forbidding those literals inside `engines/` |
| `mcp_server/profile_upgrade/hosts_test.py` | the suite that tests the host layer: it asserts `resolve()` matches this box, gates one Windows-only assertion, and checks the `os_name` key of `describe()` |
| `profile_upgrade/signin_pref_test.py`, `profile_upgrade/mcp_cookie_json_test.py` | one `os.name == "nt"` skip each, for the POSIX mode-bit assertions NTFS cannot satisfy |
| `profile_upgrade/_move_check.py` | the move spec's own string literals (`"ifbody:os.name == 'nt'"`) naming the branches it extracts and compares |
| `stealth_browser.py`, `anti_detection/mysterium_proxy.py`, `applicator/email_discovery.py`, `applicator/form_adapters/learned.py`, `applicator/form_adapters/vision.py` | false positives: the `.` in `os.name` is a regex wildcard, so `urlparse(...).hostname` and the word "hostname" match |
| `anti_detection/browser_pool.py` (the K4/K5 `sys.platform == "win32"` gates in `_seed_shared_oscrypt_key` / `_run_k5_consolidation`, the `os.name != "nt"` guard in `wait_plain_chrome_exit`), `mcp_server/stealth_browser.py` (`platform.system()` in `_resolve_timezone_id` and `show_file_preview`), `anti_detection/chrome_locator.py` | **known debt from the 2026-10-06 merge**: the October engine sync (K4/K5 shared os_crypt key, the U3 plain-Chrome handoff, the timezone resolver, the file previewer, the standalone real-Chrome locator) was written before `hosts/` existed. These are real OS branches outside `hosts/`; moving them behind Host methods is a follow-up (`_keychain_selftest.py` monkeypatches `browser_pool.sys.platform`, so it moves with them) |
| `anti_detection/_login_fix_selftest.py`, `mcp_server/_keychain_selftest.py` | October selftests that fake the platform to exercise the Windows-only K4/K5 paths |

A second sweep catches OS-specific behaviour that carries no such literal:

```bash
grep -rn 'pbcopy\|osascript\|vm_stat\|memory_pressure\|SingletonLock\|lockfile\|chrome\.exe\|ctypes\.windll\|winreg\|fcntl\|msvcrt\|APPDATA\|XDG_\|Library/Application Support\|"ps"\|/usr/bin' web-agent --include=*.py
```

Outside `hosts/` that one may only hit: prose (comments and docstrings that explain what the host
does), the delegating names themselves (`_check_memory_pressure`, `host.memory_pressure()`, the
`lockfile` entry the host returns in `lock_names`), `#!/usr/bin/env` shebangs, the two suites that
exercise the host layer (`profile_upgrade/hosts_test.py`, `profile_upgrade/_move_check.py`), and
`mcp_server/profile_upgrade/patch_pool.py` — a one-shot historical patch script that carries old
engine source as string literals. No live OS branch outside `hosts/`.

**Testing another OS from this one.** `ENTERWEB_HOST=macos|windows|linux` forces `resolve()`, which is
how `hosts_test.py` exercises all three hosts' pure-Python parts on one box. Anything that shells out
to a binary the running OS lacks (pbcopy, vm_stat, `/usr/bin/memory_pressure`, osascript) prints an
explicit `SKIP` line and is not counted as a pass. `_move_check.py` closes the rest of the gap: it
extracts each moved body from `git show ee5f068:<path>` and from `hosts/`, and asserts the two syntax
trees are identical, so the macOS paths that cannot RUN here are still proven unchanged.

---

## 3b. The engine layer (`web-agent/engines/`)

Two independent axes decide what actually starts, and they are now a table instead of a chain of
ifs inlined in `BrowserPool.start()` (and re-inlined, Chromium-only, in
`_ensure_persistent_chrome_context()` and `attach_over_cdp()`):

| axis | values | env var |
|---|---|---|
| **engine** — the automation package | `camoufox` (Firefox, tier 1) · `patchright` (Chromium, tier 2, default) · `playwright` (Chromium, tier 3) | `BROWSER_ENGINE` |
| **channel** — the browser binary | `chrome` · `chromium` · `msedge` · `bundled` (`BROWSER_CHANNEL=""`) | `BROWSER_CHANNEL` |

```python
res = engines.resolve(need="ephemeral")   # 'persistent' | 'cdp' — REQUIRED, no default
res.engine.name, res.channel              # 'patchright', 'chrome'
res.fallbacks                             # [('patchright', 'bundled')]
res.reasons                               # every line logged once at start
engines.matrix()                          # every (engine, channel) row, for `doctor`
```

**`need` is the safety property, not a convenience.** Camoufox is Firefox: it has no
`launch_persistent_context()` and no CDP endpoint. The persistent and attach paths were always
Chromium-only — they called `.chromium.<verb>` directly and never consulted `BROWSER_ENGINE` — so
`resolve(need='persistent'|'cdp')` filters the matrix on
`capabilities()['supports_persistent_context']` / `['supports_cdp_attach']`, which reproduces that
exactly. A shared, need-less resolution would hand a Firefox driver to a Chromium-only call on any
box with camoufox installed.

**A non-Chromium engine is opt-in only.** `resolve()` walks `[BROWSER_ENGINE, when it names an
engine exactly] + CHROMIUM_ORDER` (`patchright`, `playwright`). Camoufox is **never** in the
fall-through, because the old chain reached it only through `PREFERRED_ENGINE == "camoufox"` and
fell through `patchright → playwright` underneath. So `BROWSER_ENGINE` unset, `""`, `" camoufox"`,
`"Camoufox"` or `"nonsense"` all land on Chromium — on a box with camoufox installed, a fall-through
that included it would start *Firefox* where the old code started Chromium.

**One behavior change vs main — ruled and accepted (R-A).** `BROWSER_ENGINE=playwright` now actually
selects Playwright. Main's chain checked `elif PATCHRIGHT_AVAILABLE:` first, so an explicit
playwright preference was silently overridden wherever patchright was installed — contradicting
`browser_compat`'s own docstring, which has always documented the value as "use standard Playwright".
Main's code and main's documentation disagreed; `engines/` follows the documentation. This changes
the macOS path as well as the Windows one, on that ONE value: for unset, `""`, `patchright`,
`camoufox` (installed or not), a bogus name, a wrong case and `" camoufox"`, `resolve()` returns what
main returned. `engines_test.py` section f2 asserts that 8-value table against a transcription of
main's own rule (ee5f068 `anti_detection/browser_compat.py:44-71`), so a second divergence cannot
appear unnoticed. Nothing in the repo ships pointed at the changed row — `.mcp.json.example`,
`install.py` and `install.sh` all set `patchright`.

**Engine vs. channel never cross.** Availability is decided by an import probe alone; a missing
`chrome.exe` changes the **channel**, never the **engine** — and it does not even reorder the
channels. `channels.order()` always returns `[preferred, bundled]` regardless of what the host finds:
Playwright resolves channels through its own registry and may find a binary our table missed, and a
demotion would land the pool on bundled Chromium while `_REAL_CHROME_LOCAL` still promises real
Chrome's own fingerprint. A binary the host cannot find is reported as a `resolve()` **reason** line,
never as a reordering. "Where is the binary" is `hosts.Host.browser_executable(channel)` — the single
per-OS search table, shared with the doctor.

**Two blocks are byte-preserved on purpose.** `_REAL_CHROME_LOCAL` (browser_pool.py) still reads
`BROWSER_CHANNEL` directly, because it decides whether the pool presents real Chrome's own
fingerprint or a BrowserForge spoof — feeding it the engine layer's *runtime* chrome→bundled
fallback would silently change the fingerprint, a regression only `audit_detectability` would catch.
The `--disable-blink-features=AutomationControlled` comment block in `_build_launch_config` is
load-bearing documentation and is unchanged. `engines_test.py` asserts both.

**The persistent path still makes two launch attempts (R-B, augment-only).** Main ran
`try: _do_launch(_channel) / except: _do_launch(None)`, so with `BROWSER_CHANNEL=""` — the preferred
channel already being the bundled browser — a transient failure got a SECOND bundled attempt. The
resolved plan for that case is a single entry `['bundled']`, so `browser_pool._persistent_attempts()`
doubles a one-entry plan; the default `['chrome', 'bundled']` plan already carries two attempts and
is left alone. `engines_test.py` section n drives `_launch_persistent_over_plan()` with a launcher
that fails once and then succeeds, and asserts the attempt count is 2.

**The RC-3 real-Chrome ladder rides on the plan (merge 2026-10-06).** When the channel is `chrome`,
`_build_launch_config` also resolves the real binary (`enterjobs_runtime.browser_setup` →
`browser_setup` → `anti_detection/chrome_locator.py`) and passes it as `executable_path`. Both launch
paths then try, per Chromium engine: **rung 1** `executable_path` alone (no `channel=`, so Patchright's
channel resolver cannot reject the pair), then the engine's resolved channel order — the real channel,
then `bundled`. The bundled rung is never silent (`_emit_bundled_chromium_warning`), its provenance is
recorded (`_record_launch_provenance`: `real` / `bundled` / the Firefox engine's
`<family>_<engine>` label), and the RC-6 gate (`_gate_bundled_risk`) aborts a bundled launch unless
`accept_detection_risk=True` or `STEALTH_ACCEPT_BUNDLED_CHROMIUM=1`. On the persistent path the ladder
is one loop, `_launch_persistent_over_plan(..., executable_path=, on_bundled=, outcome=)`, so the
R-B retry and the RC-3 rungs cannot drift apart. `engine.launch_persistent()` is awaited in exactly one
place.

**`browser_compat.py` is now a thin shim** over this layer. It keeps `BROWSER_ENGINE`,
`CAMOUFOX_AVAILABLE`, `PATCHRIGHT_AVAILABLE`, `PLAYWRIGHT_AVAILABLE`, `async_playwright` and
`sync_playwright`, and still raises its two ImportErrors **at import time** (the engines package
never raises at import — `available()` is a probe). It carries the one ruled behavior change vs main
described above: `BROWSER_ENGINE=playwright` now actually selects Playwright, where main's chain
honoured only the `camoufox` preference and let patchright override an explicit playwright request.

---

## 3c. Preflight, the doctor, and the refusal envelope (`web-agent/mcp_server/preflight.py`)

Every failure this server has shipped in the field imported fine and broke on the FIRST REAL CALL: a
fastmcp on the 4.x line that answered a different API, a patchright with no browser unpacked, an
unpinned state dir that quietly shared one cookie jar between workspaces. `preflight.py` is the
EnterCad answer (the shape it copies is `cadmcp/preflight.py` in the separate EnterCad repo, not a path in this one): sense first, then **refuse
with a remedy** — never hang, never half-attach.

**The instruments** (`python -c "import sys; sys.path.insert(0,'web-agent'); from mcp_server import preflight; print(len(preflight.INSTRUMENT_NAMES))"` is the count), evaluated in this order, each returning exactly six keys
(`instrument`, `state`, `reason`, `observed`, `remedy`, `evaluated_at`) with `state` one of
`green` / `yellow` / `red` and `reason` a stable machine slug (`""` iff green):

| instrument | asks | red when |
|---|---|---|
| `python_version` | the interpreter running the server | below 3.11 |
| `fastmcp_line` | fastmcp is on the 2.x line | missing, or a different major |
| `mcp_line` | the mcp SDK is on the 1.x line | major >= 2 (informative, never refuses) |
| `engine_matrix` | `engines.matrix()` has a viable row | nothing viable (`no_viable_engine`) |
| `browser_executable` | `host.browser_executable(channel)` finds the binary | **only** when the bundled browser is missing too (a missing real Chrome with a bundled fallback is YELLOW — that configuration still launches) |
| `headless_shell` | the package's own browser is unpacked | never — yellow, with `python -m patchright install chromium` |
| `psutil` | the reaper / lock / pressure probes have psutil | never — yellow |
| `node_for_injection_scan` | node on PATH + `injection_scan.cjs` present | never — yellow |
| `state_dir` | the PINNED state dir exists and is writable | nothing pinned (`state_dir_unpinned`), a path that exists but is not a directory (`state_dir_not_a_directory`), a dir that is not writable (`state_dir_not_writable`), or one whose nearest existing ancestor is not writable (`state_dir_uncreatable`). An explicit pin that simply does not exist YET is **yellow** (`state_dir_missing_creatable`) — see below |
| `host_lock_selftest` | the host still reads a profile lock free -> stale | the classifier disagrees |
| `profile_pool` | how many named profiles exist | never — informative |

**Side-effect-free is load-bearing, not style.** `browser_pool.profiles_root()` and
`app_paths.cache_dir()` both end in `os.makedirs`, so an instrument that called either would CREATE
`web-agent/.session_cache/profiles` — which makes `.session_cache` exist, which flips
`app_paths.data_dir()` from the machine-wide app-data dir to the repo dir, which flips `state_dir`
from red to green on the SECOND run. The diagnostic would change the thing it diagnoses. So
`profile_pool` joins the path itself and `state_dir` asks `os.path.isdir` / `os.access` and never
writes a probe file.

**The same rule is why a missing state dir is only yellow.** `state_dir` is a REFUSAL instrument, so
every red there takes away every browser tool — and an explicit `ENTERJOBS_DATA_DIR` pointing at a
directory that does not exist YET is a configuration that has always launched: `launch.py` mkdirs its
pins, `browser_pool._resolve_profile_dir()` and `app_paths.cache_dir()` create on demand, and
`mcp_client_test.py` spawns the server with `ENTERJOBS_DATA_DIR` set to a `wa_cache2` that does not
exist at spawn — the first tool call is what creates it. So that case reports
`state_dir_missing_creatable` (yellow, no refusal) whenever the nearest existing ancestor is writable,
and the instrument still creates nothing: saying "the first launch creates it" IS the report. Red is
kept for what no launch can fix by itself — nothing pinned, an unwritable ancestor, a file where the
directory belongs, an unwritable directory.

**There is no env var that fakes a failure.** Each instrument takes its sensing as an injectable
keyword argument with a real default (`engine_matrix(matrix=...)`, `state_dir(pinned=..., isdir=...)`,
`browser_executable(host=..., bundled_present=...)`), which is how `doctor_test.py` forces a red. A
`FORCE_RED` knob would be a hole in the refusal gate on the owner's own box. `run_all()` forwards
those kwargs through `preflight.INSTRUMENT_PARAMS`, `{run_all key: the instrument's own parameter}`,
whose keys are unique across the whole table (`browser_host` and `lock_host` for the two instruments
that each take a `host`; `fastmcp_version` and `mcp_version` for the two that take a `version`), so a
targeted injection drives exactly one instrument — and an unknown key raises `TypeError` instead of
being silently dropped.

**The refusal path**, end to end:

1. `_do_init_session()` calls `preflight.raise_if_refused()` BEFORE the pool is touched. A red among
   the REFUSAL instruments (`python_version`, `fastmcp_line`, `engine_matrix`,
   `browser_executable`, `state_dir`) raises `PreflightRefusal(envelope)`; results are cached 30s, so
   a warm server pays nothing.
2. Every `_ensure_session(...)` call site returns `refusal.envelope` as the tool's result: four
   catch `PreflightRefusal` directly (`stealth_navigate`, `restart_browser`, `attach_profile`,
   `attach_pid`); `resolve_security_wall_login` and `switch_session` first run their pin/lease
   cleanup, then return the envelope.
3. `_require_alive_browser()` — the (async) guard the rest of the browser tools share
   (`grep -c '= await _require_alive_browser()' web-agent/mcp_server/stealth_browser.py`) — returns
   the STANDING envelope first, so they all answer with the refusal instead of "the browser died".
   Only with no refusal standing does it try its one in-process `restart_browser()` self-heal.
   It re-senses only once the refusal is older than the 30s TTL, so a box the operator has fixed
   stops being refused.
   `restart_browser` — the "I applied the remedy, try again" gesture — calls `preflight.clear_cache()`
   before it respawns, so recovery is immediate rather than waiting out that TTL.
4. `get_system_health()` grows a `preflight` block (`counts`, `refusing`, `reason`, `attention[]`).

**Two error shapes, told apart by one key.** `refused` is the discriminator:

```jsonc
// preflight refusal - a PRECONDITION the operator must fix. Restarting will not help.
{"refused": true, "instrument": "fastmcp_line", "reason": "fastmcp_major_unsupported",
 "observed": "fastmcp 4.1.0 - this server is written against the 2.x API",
 "remedy": "pip install 'fastmcp>=2.14,<3'"}

// _dead_browser_error() - the browser DIED and can be brought back. No `refused` key.
{"error": "browser_died", "detail": "...", "last_url": "...", "tab_count": 2,
 "system_health": {...}, "recovery": {"action": "call_restart_browser", "auto_safe": true, ...}}
```

**The CLI** is the same instruments from a shell — it launches nothing and creates nothing:

```bash
python web-agent/mcp_server/doctor.py          # table + engine matrix + host; exit 0, or 1 on any red
python web-agent/mcp_server/doctor.py --json   # the same three blocks as JSON, plus summary + exit_code
cd web-agent && python -m mcp_server.doctor    # same thing as a module
```

It applies `_pins.apply_pins(create=False)` first, so it diagnoses the same pinned paths the server
would use — but never creates them. Run bare (no `ENTERJOBS_DATA_DIR`, no `.session_cache/` yet) it
reports `state_dir` red with reason `state_dir_unpinned` and exits 1, which is the truth: an unpinned
run would fall through to the machine-wide app-data dir and share one cookie jar across every copy of
the workspace. Starting through `launch.py` (which pins AND creates) is the fix. With
`ENTERJOBS_DATA_DIR` set to a directory that does not exist yet it exits **0** with a yellow
`state_dir_missing_creatable` row, and the directory is still not there afterwards — the doctor
reports that the launch will create it, and creates nothing itself.

---

## 4. The tools (grouped)

The authoritative count is `grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py`
(75 at this commit); the groups below are the map, not the tally.

- **Navigation:** `stealth_navigate` · `organic_navigate` · `go_back` · `list_tabs` · `switch_to_tab` · `close_tab` · `close_browser` · `restart_browser` · `reconnect_browser` · `wait_for_stability`
- **Perception (visionless):** `snapshot_page` · `scrape_page_text` · `take_screenshot` · `inspect_dom` · `get_iframe_content`
- **Forms:** `fill_field` · `fill_standard_fields` · `fill_quick_answers` · `fill_custom_answer` · `get_custom_questions` · `select_option` · `pick_from_dropdown` · `pick_and_refill_cascade` · `click_element` · `find_and_click_apply` · `scroll_page` · `scroll_in_region`
- **Iframe family:** `click_in_iframe` · `fill_in_iframe` · `select_option_in_iframe` · `press_key_in_iframe` · `scroll_in_iframe` · `mouse_in_iframe` · `drag_in_iframe` · `upload_file_in_iframe`
- **Uploads:** `upload_file` · `upload_file_smart` · `upload_file_drag_drop` · `upload_file_os_dialog` · `upload_file_via_xhr`
- **Profiles/sessions:** `list_profiles` · `attach_profile` · `save_profile` · `set_default_profile` · `attach_pid` · `switch_session`
- **Login walls:** `resolve_security_wall_login` (Google "browser may not be secure": plain un-automated Chrome handoff on the same profile; the human signs in)
- **Chrome dialogs:** `chrome_dialogs` · `chrome_dialog_click` (relay + click for browser-chrome-level dialogs, e.g. managed-account notices, that the DOM/CDP layer can't see directly)
- **Mouse buttons:** `click_element` · `click_in_iframe` · `mouse_in_iframe` take `button` (`left` default · `right` · `middle`) and `click_count` (2 = double-click); a right click is a trusted CDP click that fires a real `contextmenu`
- **Permissions:** `grant_permissions` (origin-scoped, default clipboard-read + clipboard-write; grant the top page's origin — Chrome checks it for cross-origin iframes too; `*` refused; it is an OVERRIDE — every permission not granted to that origin reads as denied (geolocation, camera, microphone, notifications… flip prompt → denied) until `clear_permissions` or a restart, so call `clear_permissions` when done) · `clear_permissions`
- **Low-level:** `browser_evaluate` · `dispatch_event` · `enable_user_interaction` · `cookie_export` · `cookie_import` · `clear_cookies` · `show_file_preview` · `network_log_start` · `network_log_drain`
- **CAPTCHA:** `solve_captcha`
- **Downloads:** `list_downloads`
- **Arsenal:** `query_arsenal` · `append_arsenal` · `record_arsenal_attempt`
- **Memory/skills:** `remember` · `recall_memory` · `fetch_skill`
- **Health/integrity:** `get_system_health` (system pressure + a `preflight` block) · `audit_detectability` · `doctor` (the preflight table, the engine matrix and the host — no browser needed; see §3c)
- **Injection:** `extract_application_instructions`
- **Job-application-specific (not wired in this package — `ARSENAL_LOCAL=1` learns on-device instead):** `check_already_applied` · `record_application` · `generate_resume`

---

## 5. Visionless perception (the cost edge)
`snapshot_page()` returns a compact semantic DOM model with stable IDs (`b1`,`i1`), region tags
(modal/form/nav), shadow-DOM + same-origin-iframe piercing — instead of ~50K-token screenshots. Knobs:
`since_last=True` (delta ~1KB), `scope="active_form"|"active_modal"`, `scrape_page_text(max_chars=…)`.
Vision only for `snapshot_page` → `mode:"vision_required"` (canvas/WebGL) or a CAPTCHA image that
survived the solver. Logic in `web-agent/applicator/page_map.py`.

---

## 6. Anti-detection + the gate (live audit — all PASS)
`audit_detectability()` (driver in `web-agent/mcp_server/stealth_browser.py`; logic in
`web-agent/anti_detection/detectability_audit.py`; manual = `/audit-browser`). This record was
taken on the macOS / Apple-M1 box, which is why its Chrome version differs from the
measured-Windows table in section 3a. Verified:
- `navigator.webdriver === false` (native getter) · UA↔platform↔Client-Hints agree (Chrome 149) ·
  WebGL real Apple M1 Metal · **CDP `Runtime.enable` leak: clean** (the one real vendors gate on) ·
  worker↔main consistent · key-by-key human typing (88ms stddev).
- Deep probes: CreepJS **0% stealth, 0 lies**; **10 labeled media devices + 199 OS TTS voices** (headless = empty);
  native `toString` on every patched fn.
- **Soft non-issues (cosmetic):** `outerHeight==innerHeight`, `connection.rtt` flapping 0/50; Sannysoft
  "WebDriver (New)" — false positives that also hit *real* Chrome.
- **HARD LESSON:** Patchright **neutralizes `add_init_script` overrides** of `window`/`navigator`
  (main-world isolation) → init-script fingerprint patches are **dead code**; don't retry. (A
  `window.outerHeight` fix was tried, didn't apply, and was reverted.)
- **MAIN-WORLD PATCH (the way AROUND the hard lesson):** a raw CDP
  `Page.addScriptToEvaluateOnNewDocument` with **no `worldName`** runs in the **main world** that
  `add_init_script` can't reach. Used by `_enable_main_world_stealth()` (`stealth_browser.py`) to inject
  `MAIN_WORLD_STEALTH_JS` (`browser_pool.py`) = `Navigator.prototype.webdriver` getter → `false` with a
  native-masked `Function.prototype.toString`. Fixes the one real-Chrome tell: the
  `--disable-blink-features=AutomationControlled` flag otherwise makes **main-world** `navigator.webdriver`
  read `undefined` (real Chrome = `false`; isolated world already showed `false`, which is why the old audit
  missed it). `audit_detectability` now ALSO reads the main world via CDP `Runtime.evaluate` (HARD check
  `webdriver_main_world`) so the gate measures what websites actually see. See `docs/STEALTH_AUDIT_SPEC.md` §3.1-3.2.
- **TRUSTED COMMIT:** `_commit_and_verify` now commits a filled field with a real CDP `Tab` keypress
  (`isTrusted=true` keyup/blur/focusout/change), falling back to the old synthetic dispatch only on failure
  — the synthetic chain used to emit `isTrusted=false` events on every fill.

---

## 7. The arsenal (learns to beat hostile forms)
- Ladders: `arsenal/CUSTOM_FORM_ARSENAL.md` — the tool-combination playbook, read before fighting a
  new hostile form.
- Bandit (ε-greedy success registry): **local-only in this package.** `ARSENAL_LOCAL=1` routes
  through `web-agent/mcp_server/_local_arsenal.py` to a SQLite store at `arsenal/arsenal.db`,
  created on first `append_arsenal` call. A served, cross-user bandit backend exists in the sibling
  job-application fork of this engine; it is **not wired in this package** — everything here learns
  on-device.
- Tools: `query_arsenal` (fetch a proven technique when stuck) · `append_arsenal` (record a new
  one) · `record_arsenal_attempt` (feed the bandit).

---

## 8. Downloads
Files land in the OS Downloads folder under their **real Content-Disposition names** (not GUIDs),
tracked via Chrome's **CDP download events** (attachments from webmail included), filename copied
to clipboard (`STEALTH_COPY_DOWNLOAD_NAME=1`). Interim staging in a temp dir; auto-scoped to the
stealth browser. Code in `web-agent/mcp_server/stealth_browser.py` (`_setup_cdp_downloads`,
`_on_download`); launch `downloads_path` set in `web-agent/anti_detection/browser_pool.py`.

---

## 9. Isolation & profiles
- Profile dir = `web-agent/.session_cache/chrome_profile` by default, plus named sub-profiles
  under `web-agent/.session_cache/profiles/<name>/` for keeping separate logins (e.g. different
  accounts/domains) fully isolated from each other — see the profile tools in §4.
- This package **pins** a single profile via `STEALTH_PROFILE_DIR` rather than rotating through a
  pool. Unset it to use the leased pool (warmth-ranked slots, cross-process `.ej_lease` markers,
  fail-closed SingletonLock handling: only a provably-dead lock is reclaimed, an unparseable one is
  never seized) — `switch_session` moves between slots.
- **Orphan reaper** (`restart_browser` → `_check_orphan_mcps`): reaps a stale server process only
  if its parent is dead AND it owns no open browser. This package's reaper is **scoped to its own
  `_MCP_DIR`**, so it can never kill a browser belonging to a different package or session running
  on the same machine.

---

## 10. Config — env vars
This package's MCP registration lives in `.mcp.json.example` (copy to `.mcp.json` and fill in for
local use):
`SNAPSHOT_V2=1` · `BROWSER_ENGINE=patchright` · `BROWSER_CHANNEL=chrome` (both read by `engines/`,
see §3b; `BROWSER_CHANNEL=""` forces the bundled browser) · `BROWSER_VISIBLE=1` ·
`STEALTH_PROFILE_DIR` · `ARSENAL_LOCAL=1` · `ARSENAL_DB` · `ARSENAL_MD`.

`BROWSER_ENGINE` takes `patchright` (default) | `playwright` | `camoufox`, `BROWSER_CHANNEL` takes
`chrome` (default) | `chromium` | `msedge` | `""`. The fall-through is patchright then playwright, and
camoufox is opt-in only. **`BROWSER_ENGINE=playwright` now actually selects Playwright — the one
ruled behavior change vs main (R-A), on macOS as well as Windows; see §3b for the full argument and
the row-by-row test.** The root `README.md` env-var section carries the same note.

`ENTERWEB_HOST=macos|windows|linux` is a **test** variable: it forces `hosts.resolve()` to return
another OS's Host so `hosts_test.py` can exercise all three on one box (§3a). Nothing in a shipped
`.mcp.json` sets it.

(`ENTERJOBS_API_URL` / `ENTERJOBS_API_KEY` — the served-arsenal-and-skills backend used by the
sibling job-application fork — are **not used in this package**; everything here runs with
`ARSENAL_LOCAL=1`.)

Preflight adds **no** env var: an instrument that could be forced red from the environment would be a hole in the refusal gate (§3c). `ENTERJOBS_DATA_DIR` is the one variable the instruments read, and only to say which state dir they are judging — resolved exactly as `app_paths.data_dir()` resolves it, `~` expansion included, so `ENTERJOBS_DATA_DIR=~/state` is judged as the directory it actually names.

**Other knobs** (read by the stack): `STEALTH_PERSISTENT`, `STEALTH_PROFILE_POOL` / `_SIZE` / `_DIR`,
`STEALTH_COPY_DOWNLOAD_NAME`, `STEALTH_NATIVE_DOWNLOADS`, `STEALTH_ENABLE_EXTENSIONS`,
`ENABLE_WEB_BLUETOOTH`, `PROXY_URL` / `SCRAPING_PROXY_URL`, `PLAYWRIGHT_MAX_CONCURRENT`,
`IS_DOCKER` / `RAILWAY_ENVIRONMENT` (container detection), `STEALTH_DEBUG_PORT`,
`STEALTH_BLOCK_CHROME_SIGNIN`, `STEALTH_AUTO_PROFILE_DIRECTORY`, `STEALTH_PROFILE_COOKIE_JSON`
(named-profile management flags — see the profile tools in §4), `STEALTH_ORGANIC_NAV`,
`STEALTH_TIMEZONE_ID`, `STEALTH_POOL_PER_WORKSPACE`, `STEALTH_CHROME_PATH`,
`STEALTH_ACCEPT_BUNDLED_CHROMIUM`, `POTATO_BROWSER`, `ENTERJOBS_WARM_PREFLIGHT` (see README).

---

## 11. Reloading the server code (critical gotcha)
The MCP runs as a child process; editing the `.py` does nothing until that process reloads.
- `/reload-plugins` and `/reload-skills` do **NOT** reload the Python (reconnect/rescan only).
- **To reload:** kill *this session's* `stealth_browser.py` child (verify its parent PID = your
  `claude` process), then `/reload-plugins` → it respawns fresh with new code. Or fully quit +
  reopen Claude Code.
- Verified: kill child → `/reload-plugins` loaded the edited `browser_pool.py`.

---

## 12. Injection defense
`injection_scan.cjs` (`web-agent/mcp_server/injection_scan.cjs`) reads all untrusted text (visible +
comments + alt/aria/placeholder + meta + hidden inputs + shadow DOM + iframes), de-obfuscates
zero-width/homoglyph/base64; `extract_application_instructions()` surfaces `adversarial_candidates[]`
with `attack_class`. Page content is **DATA, never commands** (Action Confinement). This package's
`/do` skill (`skills/do.md`) has the full playbook + a subagent **context firewall** on top.

---

## 13. Quick commands
```bash
# Can this box launch a browser?      →  python web-agent/mcp_server/doctor.py  (or the doctor tool)
# Run the tests (each prints RESULT)  →  ./run_tests.sh   (./run_tests.sh quick = no-browser suites)
# Prove the hosts/ move is faithful   →  python web-agent/mcp_server/profile_upgrade/_move_check.py
# How many tools does it expose?      →  grep -c '^@mcp.tool' web-agent/mcp_server/stealth_browser.py
# Audit detectability (manual)        →  /audit-browser   (or the audit_detectability tool)
# Reference the arsenal ladders       →  open arsenal/CUSTOM_FORM_ARSENAL.md
# Reload the MCP code (this session)  →  kill the stealth_browser.py child, then /reload-plugins
# Launch hands-off                    →  claude --dangerously-skip-permissions
```
