# Merge notes: origin/main (September) into main (October), 2026-10-06

`git merge --no-commit --no-ff origin/main`. It is staged with `MERGE_HEAD` still present. Nothing is committed.

- **September side (origin/main, 15 commits, Sept 8-14):** Windows compatibility, `web-agent/hosts/` (every OS difference behind one Host), `web-agent/engines/` (the engine x channel matrix, rulings R-A and R-B), `preflight.py` / `doctor.py` (refusal envelope and doctor CLI/tool), README reconciliation, and fix-24 (contenteditable double-typing).
- **October side (main, 6 commits, Oct 5-6):** the stealth-browser engine sync. That covers new tools, the leased profile pool (including the named-profile `.ej_lease` lock), the cookie-snapshot `.migrated` rename, the RC-3 real-Chrome ladder with provenance and the RC-6 bundled-risk gate, the login-wall handoff, the Pi/arm64 port (`platform/pi`, `requirements-pi.txt`, `install.sh --pi`), and local skills/arsenal mode with the fullmatch skill-name guard.

The rule followed: keep both lines. Where both sides changed the same function, the result does both. Where September moved code into `hosts/` or `engines/`, the October code was routed through that interface.

## Conflicted files (7)

| file | resolution |
|---|---|
| `.gitignore` | Union: `.venv-pi/`, `.backups/` (Oct) and `.orchestrator/` (Sept). |
| `requirements.txt` | Union. Keeps the Pi pointer line (Oct) and September's `mcp>=1.10,<2` pin with its measured fastmcp 3/4 note. `fastmcp>=2.10,<3` is unchanged. |
| `run_tests.sh` | Union. Keeps September's portable `mktemp` and symlink-or-copy of `web-agent`, the hosts/engines/doctor QUICK suites and the psutil Chrome reaper. Keeps October's `MODE`, the 13 no-browser unit selftests and the pytest phase. |
| `README.md` | Union of both documents, de-duplicated. The Pi install section sits between macOS/Linux and Windows. The Tests section describes all three phases. The layout lists `install.py`, hosts/engines/doctor and `login_data_store`/selftests/tests. "How an agent uses it" has October's recovery/handoff/pool/organic bullets plus September's doctor/preflight bullets. The env-var section has September's structure plus October's 2026-10 engine knobs. The tool count uses grep, 73 at this commit. One false claim was corrected: "no OS branching anywhere else" now points at the known-debt list. |
| `docs/STEALTH_BROWSER_REFERENCE.md` | September's §3a/3b/3c kept, plus October's tool groups (`organic_navigate`, `reconnect_browser`) and a count of 73. §3a's severity-map text and the closed-world allowlist were updated (see Debt below). §3b gained a paragraph on the RC-3 ladder over the channel plan. §3c now covers six `_ensure_session` sites and the async guard with self-heal. |
| `web-agent/anti_detection/browser_pool.py` | See below. |
| `web-agent/mcp_server/stealth_browser.py` | See below. |

### browser_pool.py

- **`_profile_lock_state`:** keeps October's fail-closed 4-state API (`free`/`dead`/`live`/`unknown`, with the `readlink` OSError going to the psutil scan). When there is no `SingletonLock` it now asks `_host.lock_state()`. On POSIX that answer is still `free`. On Windows the host reads the lockfile and process table, and its `stale` is reported as `dead`. A Windows Chrome holding the profile now reads `live` instead of `free`.
- **`start()`:** walks `engines.resolve(need="ephemeral").plan`. Each Chromium engine runs October's RC-3 ladder through the Engine interface: rung 1 is `executable_path` only, then the resolved channel order (real channel, then bundled). The bundled warning, provenance, RC-6 gate, BS-4 pid capture and the pid in the log line are all kept. A non-Chromium (Camoufox) engine records the provenance label `firefox_camoufox`. That label is now derived from the engine table (`_engine_provenance_label`, `_FOREIGN_ENGINE_PROVENANCE`), and the value is unchanged.
- **Persistent path:** September's `_launch_persistent_over_plan` now carries October's rung 1 (`executable_path=`), the bundled hook (`on_bundled=`) and rung reporting (`outcome=`). There is still one attempt loop, R-B still doubles a `['bundled']` plan, and October's B1 provenance and RC-6 gate are kept. October's named-profile `.ej_lease` claim and `(state=…)` were kept together with September's host lock-name message.
- **Moves:** `_device_scale_factor` became a host call, following the move. CB2 `connect_persistent_over_cdp` goes through the resolved CDP engine. The call is identical and no driver is started. `import sys` is restored because October's K4/K5 Windows gates use it and `_keychain_selftest` monkeypatches `browser_pool.sys.platform`.

### stealth_browser.py

- **Imports:** both, the security Middleware import and `preflight`.
- **Namemap:** `_host.flock` (September's Windows msvcrt fix) plus October's UTF-8 I/O.
- **`_system_health`:** October's normalisation plus September's `warning` alias. **Behaviour decision:** an unrecognised level now counts as `moderate`, which is September's cautious default (October had `none`). Both values are still auto-safe.
- **`_require_alive_browser`:** stays async (October's self-heal). A standing preflight refusal is checked first and short-circuits the self-heal.
- **`stealth_navigate`:** October's organic routing. The direct path returns the refusal envelope.
- **`fill_field`:** October's `_field_registry.register` plus September's contenteditable-aware `persisted`.
- **New October call sites:** `resolve_security_wall_login` and `switch_session` now return the refusal envelope, after their pin and lease cleanup.

## Other integration edits

- **`install.py`:** like `install.sh`, it now also copies `skills/*.md` to `<project>/skills/`, the `fetch_skill` local dir.
- **`engines_test.py`:** the allowlist adds the two RC-6 remediation strings (`BROWSER_CHANNEL=chrome`), which are user instructions and not a cascade. The count went from 4 to 6.
- **`doctor_test.py`:** awaits the now-async guard and stubs `restart_browser` so the self-heal can never launch Chrome from the test.
- **`_login_fix_selftest.py` (l1carry):** also fakes `engines.ChromiumEngine.async_api`, because the driver now starts through `engines/`.

## Tests

`./run_tests.sh` passes all suites:

- 13/13 unit selftests
- pytest: 72 passed
- signin 16/16, dialog 7/7, hosts 112/112, engines 96/96, doctor 105/105
- pool 21/21, subprofile 7/7, mcp_client 18/18, mcp_cookie_json 10/10, mcp_dialog 15/15

`_move_check.py` (full git mode) gives 26/26. On Python 3.11 it rewrote two fixture hashes because the AST dump differs from the 3.12 that generated it. The rewrite was reverted and `hosts/` is byte-identical to origin/main.

## Debt and pre-existing issues (not caused by the merge)

1. **OS branches outside `hosts/`** from the October sync: the K4/K5 gates and `wait_plain_chrome_exit` in `browser_pool.py`, `_resolve_timezone_id` and `show_file_preview` in `stealth_browser.py`, and `chrome_locator.py`. They are documented in README and reference §3a. Moving them behind Host methods is a follow-up.
2. **The self-heal does not work.** `_require_alive_browser`'s self-heal calls `restart_browser()`, which is a fastmcp `FunctionTool` and not callable in 2.14.4. It raises TypeError, gets logged, and the guard falls back to the dead-browser payload. The same is true on pre-merge main. The likely fix is `restart_browser.fn()`, but that needs its own test.
3. **The `l1carry` selftest unit was already broken** on pre-merge main (`_requested_profile_dir` missing in its hand-built pool) and is not in `run_tests.sh`.
