# Stealth Browser MCP — Complete Reference (EnterWeb)

> The anti-detection browser that serves as Claude's "hands." This doc is the single source of
> truth for this package: what it is, every file + path, the tools, anti-detection, the arsenal,
> downloads, isolation, config, reload mechanics, and the hard-won lessons.

---

## 1. What it is

An **MCP (stdio) server** that drives **Patchright** (a hardened Playwright fork) running **real
Google Chrome** with a full anti-detection stack. Claude = brain; this = body. **72 tools** in the
packaged server (`web-agent/mcp_server/`). ~5,600 lines.

This package is a portable, self-contained fork of a larger internal engine. That larger engine
also has a job-application-automation variant with a served, cross-user arsenal API and a rotating
multi-slot browser-profile pool — **that variant is not part of this package.** Here, everything
runs local and on-device: a local SQLite arsenal (`ARSENAL_LOCAL=1`), a pinned/named browser
profile set, and an orphan reaper scoped to this package's own process tree, so it can never
affect any other browser-automation process running on the same machine.

---

## 2. File map (this repo)

```
install.sh                       Setup script
run_tests.sh                     Test runner
requirements.txt                 Python dependencies
.mcp.json.example                MCP registration template — copy to .mcp.json and fill in

web-agent/
  mcp_server/
    launch.py                    Entry point
    stealth_browser.py           The MCP server — defines all tools, the download CDP
                                  listener, the orphan reaper, audit_detectability,
                                  snapshot logic
    _security_middleware.py      Guardrails wrapped around tool calls
    injection_scan.cjs           Prompt-injection scanner — reads all untrusted text,
                                  de-obfuscates it, classifies attack_class
    profile_upgrade/             Named-profile management helpers (managed-account
                                  Chrome dialogs, sub-profile detection, cookie-jar
                                  tooling)
    PROFILE_UPGRADE_PLAN.md      Design notes for the named-profile system
    (+ supporting modules alongside these: arsenal_client.py, agent_memory.py,
     app_paths.py, profile_seed.py, skills_client.py, _local_arsenal.py,
     _measurement.py)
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

docs/                            Reference docs (this file, field notes, spec docs)
```

---

## 3. Engine & launch (`web-agent/anti_detection/browser_pool.py`)
- `BROWSER_ENGINE=patchright` · `BROWSER_CHANNEL=chrome` (real Apple-signed Chrome — TCC-trusted for camera/mic, less detectable than bundled Chromium) · `BROWSER_VISIBLE=1` (headed; `HEADLESS = getenv("BROWSER_VISIBLE") != "1"`).
- `launch_persistent_context` → logins/cookies/tabs persist + restore after crashes.
- Stealth flags: `--disable-blink-features=AutomationControlled`, `--accept-lang=en-US,en`, `--font-render-hinting=none`, `--window-size`, sandbox **enabled** locally. Container-only: `--no-sandbox`, `--disable-gpu` (gated by `IS_DOCKER`/`RAILWAY_ENVIRONMENT`).

---

## 4. The 72 tools (grouped)
- **Navigation:** `stealth_navigate` · `organic_navigate` · `go_back` · `list_tabs` · `switch_to_tab` · `close_tab` · `close_browser` · `restart_browser` · `reconnect_browser` · `wait_for_stability`
- **Perception (visionless):** `snapshot_page` · `scrape_page_text` · `take_screenshot` · `inspect_dom` · `get_iframe_content`
- **Forms:** `fill_field` · `fill_standard_fields` · `fill_quick_answers` · `fill_custom_answer` · `get_custom_questions` · `select_option` · `pick_from_dropdown` · `pick_and_refill_cascade` · `click_element` · `find_and_click_apply` · `scroll_page` · `scroll_in_region`
- **Iframe family:** `click_in_iframe` · `fill_in_iframe` · `select_option_in_iframe` · `press_key_in_iframe` · `scroll_in_iframe` · `mouse_in_iframe` · `drag_in_iframe` · `upload_file_in_iframe`
- **Uploads:** `upload_file` · `upload_file_smart` · `upload_file_drag_drop` · `upload_file_os_dialog` · `upload_file_via_xhr`
- **Profiles/sessions:** `list_profiles` · `attach_profile` · `save_profile` · `set_default_profile` · `attach_pid` · `switch_session`
- **Login walls:** `resolve_security_wall_login` (Google "browser may not be secure": plain un-automated Chrome handoff on the same profile; the human signs in)
- **Chrome dialogs:** `chrome_dialogs` · `chrome_dialog_click` (relay + click for browser-chrome-level dialogs, e.g. managed-account notices, that the DOM/CDP layer can't see directly)
- **Low-level:** `browser_evaluate` · `dispatch_event` · `enable_user_interaction` · `cookie_export` · `cookie_import` · `clear_cookies` · `show_file_preview` · `network_log_start` · `network_log_drain`
- **CAPTCHA:** `solve_captcha`
- **Downloads:** `list_downloads`
- **Arsenal:** `query_arsenal` · `append_arsenal` · `record_arsenal_attempt`
- **Memory/skills:** `remember` · `recall_memory` · `fetch_skill`
- **Health/integrity:** `get_system_health` · `audit_detectability`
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
`web-agent/anti_detection/detectability_audit.py`; manual = `/audit-browser`). Verified:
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
`SNAPSHOT_V2=1` · `BROWSER_ENGINE=patchright` · `BROWSER_CHANNEL=chrome` · `BROWSER_VISIBLE=1` ·
`STEALTH_PROFILE_DIR` · `ARSENAL_LOCAL=1` · `ARSENAL_DB` · `ARSENAL_MD`.

(`ENTERJOBS_API_URL` / `ENTERJOBS_API_KEY` — the served-arsenal-and-skills backend used by the
sibling job-application fork — are **not used in this package**; everything here runs with
`ARSENAL_LOCAL=1`.)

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
# Audit detectability (manual)        →  /audit-browser   (or the audit_detectability tool)
# Reference the arsenal ladders       →  open arsenal/CUSTOM_FORM_ARSENAL.md
# Reload the MCP code (this session)  →  kill the stealth_browser.py child, then /reload-plugins
# Launch hands-off                    →  claude --dangerously-skip-permissions
```
