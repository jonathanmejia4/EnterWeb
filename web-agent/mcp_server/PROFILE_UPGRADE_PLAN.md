# Stealth-browser MCP upgrade — named profiles, attach-by-PID, sign-in hardening

Status: **IMPLEMENTED 2026-09-03** (approved by the user). Landed in this web-agent only; .bak_20260903 copies beside both files; tests in mcp_server/profile_upgrade/ (pool 21/21, MCP 18/18, audit_detectability clean).
**Round 3 landed 2026-09-03 20:05** (Chrome-UI dialog detector/relay — §11; `.bak_20260903c`; unit 7/7, live 15/15, all earlier suites re-run green).
**Round 2 landed 2026-09-03 19:40** (account-safe sign-in block + durable cookie JSON — §10; `.bak_20260903b` beside both files; unit 16/16, sub-profile 7/7, pool 21/21, MCP 18/18, cookie-JSON 10/10).

## 0. What went wrong today (the problem this fixes)

1. `.mcp.json` pins `STEALTH_PROFILE_DIR` → the pool's *explicit* branch. When that dir was live-locked by an
   orphaned Chrome, the server fell back to a **throwaway temp profile** (`/var/folders/…/stealth_profile_fallback_*`).
2. the user signed into Google **in that temp profile**. Chrome's *"Sign in to Chrome?"* interception then spawned a
   Chrome-level profile window the Patchright driver doesn't own → every driver call hangs (`list_tabs` → 0 tabs,
   `cookie_export` → 120 s timeout). The browser is alive, the server is wedged.
3. Nothing can re-attach: the launch used only `--remote-debugging-pipe`, and the only place her Google session
   lived was a temp dir slated for deletion by `_wipe_stale_fallback_profiles()`.
4. `/mcp` reconnect spawns a **new** server and kills the old one's child Chrome → the window becomes an orphan.

Rescued so far: the temp profile was rsync'd to `.session_cache/profiles/work/` (46 MB, 42 cookies, 30 Google —
`accounts.google.com`, `docs.google.com`). Cookies are Keychain-encrypted ("Chrome Safe Storage") and decrypt for the
same Chrome on this Mac, so launching a Chrome on that dir restores the Google login.

## 1. Goals (the user's words → requirements)

| Ask | Requirement |
|---|---|
| "attach to profile work / school" | Named profiles under the per-directory cache: `.session_cache/profiles/<name>/`. `attach_profile(name)` switches the live browser to it. |
| "prioritizing the one with most cookies" | When several dirs match a name (`work`, `work_2026…`), pick the one whose `Default/Cookies` has the most rows; fold it into `profiles/<name>`. |
| "per directory profile pools" | Already true (`ENTERJOBS_DATA_DIR` → this dir's `.session_cache`). Named profiles live inside it; nothing global. |
| "attach to chromium pid #" | Launch every browser with `--remote-debugging-port=<free port>`; record `{pid, port, profile_dir, name}` in `profiles/registry.json`; `attach_pid(pid)` → `connect_over_cdp`. **Proven in isolation today** (owner + attached client share pages/cookies; detach leaves owner alive). |
| "set that one as the default for that directory" | `profiles/default.json` → `{ "name": "work" }`; honored at next launch. |
| the Google quirk | Per-profile pref `signin.allowed=false` + `signin.allowed_on_next_startup=false` (written by the existing `_mark_profile_clean()` hook): web sign-in works, Chrome never offers to make a browser profile out of it. |
| keep work and school separate | `school` = today's `chrome_profile` (Halo/Microsoft, 219 cookies); `work` = the rescued Google profile. Never merged. |

## 2. Non-goals
- No change to fingerprinting, proxy, downloads, snapshot/scan code, or any tool that exists today.
- No change to the other workspaces. They are separate copies; this lands here only (propagated 2026-09-05).
  Port to them later, deliberately, after it has run here for a while.

## 3. Changes — file by file (all additive; every new behavior is gated)

### `anti_detection/browser_pool.py`
1. `_mark_profile_clean(profile_dir)` — also set `prefs["signin"]["allowed"]=False` and
   `prefs["signin"]["allowed_on_next_startup"]=False`. Gate: `STEALTH_BLOCK_CHROME_SIGNIN` (default `1`; set `0` to
   restore old behavior). *Risk: none to sites; it only removes Chrome's own "sign in to Chrome" UI.*
2. Profile resolution in `_ensure_persistent_chrome_context`, new order (first hit wins):
   1. `self._requested_profile_dir` (set by `attach_profile`) →
   2. env `STEALTH_PROFILE_NAME` → `<profiles_root>/<name>` →
   3. `profiles/default.json` (if present and the dir exists) →
   4. **existing behavior unchanged** (explicit `STEALTH_PROFILE_DIR` / pool slots / temp fallback).
   `profiles_root = $ENTERJOBS_DATA_DIR/profiles` (falls back to `dirname(_DEFAULT_PROFILE_DIR)/profiles`).
3. Launch args: append `--remote-debugging-port=<free loopback port>`. Gate: `STEALTH_DEBUG_PORT` (default `1`;
   `0` = old launch line exactly). After launch: find the Chrome main PID by scanning for `--user-data-dir=<dir>`
   without `--type=`, write `profiles/registry.json[profile_dir] = {pid, port, name, launched_at}`. Best-effort;
   failure to write the registry never fails the launch.
4. New method `attach_over_cdp(port, profile_dir=None)` — starts Playwright if needed, `connect_over_cdp`,
   takes `browser.contexts[0]`, stores it as `_persistent_chrome_context` + `_persistent_profile_dir`, wires the
   same `on("close")` reset, returns the context. Keeps a ref to the attached `browser` so `stop()` can disconnect
   (disconnect, not close — never kill a browser we merely attached to).
5. `_wipe_stale_fallback_profiles()` — before deleting a temp fallback dir, if its `Default/Cookies` has ≥ 10
   cookies, **move it to `profiles/rescued_<stamp>/` instead of deleting**. That is the exact data we almost lost.

### `mcp_server/stealth_browser.py` — 5 new tools, nothing existing touched
| Tool | Does |
|---|---|
| `list_profiles()` | every `profiles/<name>` + `chrome_profile` (shown as `school` alias if `default.json` says so): cookie count (sqlite `immutable=1`, safe on a live DB), lock state (`free/stale/live`), registry pid/port, `is_current`, `is_default`. |
| `attach_profile(name, set_default=False)` | resolve name → best dir (most cookies among `<name>`, `<name>_*`); if it isn't `profiles/<name>` yet, copy it there (locks/caches excluded); snapshot tabs + cookies of the current session (existing helpers); `_cleanup()`; `pool._requested_profile_dir = dir`; `_ensure_session(last_url)`; re-init v2 globals (same block `restart_browser` uses). Optionally write `default.json`. |
| `save_profile(name)` | copy the **current** live profile dir → `profiles/<name>` (rsync-style, excludes Singleton*/caches) + `cookie_export` JSON alongside as `profiles/<name>.cookies.json`. Non-destructive to the running browser. |
| `attach_pid(pid, set_default=False)` | read that process's cmdline → `--remote-debugging-port` + `--user-data-dir`; no port → clear error ("launched before the upgrade; save_profile from a working session or restart"); else `_cleanup()` *without closing the target* (it isn't ours), `pool.attach_over_cdp(port, dir)`, adopt `contexts[0]`, wire listeners via a new `_wire_context(ctx)` helper (extracted from `_do_init_session`, not duplicated), set `_page`. |
| `set_default_profile(name)` | writes `profiles/default.json`. |

`restart_browser` and `_ensure_session` are unchanged except that they now flow through the resolution order in §3.2.

### `mcp_server/launch.py` / `.mcp.json`
No change required. (Optional later: drop the hardcoded `STEALTH_PROFILE_DIR` from `.mcp.json` so the pool branch
is reachable; not needed for this upgrade.)

## 4. Compatibility guarantees
- With all three env gates at their defaults, an existing session behaves exactly as before **except**:
  Chrome shows one extra loopback debugging port (invisible to websites) and never offers "Sign in to Chrome".
- With `STEALTH_DEBUG_PORT=0 STEALTH_BLOCK_CHROME_SIGNIN=0` and no `default.json`, the code path is byte-for-byte the
  old one. That is the rollback switch if anything misbehaves — no file restore needed.
- New tools are additive; tool names don't collide with the 60 existing ones.
- `audit_detectability` must still pass 18/18 after the change (the debug port is not a web-visible signal, but we
  verify, not assume).

## 5. Test plan — on a COPY first, never on the live server
1. `cp -R web-agent /tmp/wa_test` (minus `.session_cache`), apply the patch there.
2. Unit-ish: run `browser_pool` in a scratch `ENTERJOBS_DATA_DIR` (headless): launch → registry written → curl the
   port → `attach_over_cdp` from a second client → pages/cookies shared → detach → owner alive. (The feasibility
   script from today is the seed of this test.)
3. Prefs: launch a scratch profile, confirm `Default/Preferences` contains `signin.allowed=false` after
   `_mark_profile_clean`.
4. Gates: repeat (2) with `STEALTH_DEBUG_PORT=0` → launch line has no port; with `STEALTH_BLOCK_CHROME_SIGNIN=0` → pref
   untouched.
5. Start the patched server as a standalone stdio MCP from the copy (`python3.11 /tmp/wa_test/mcp_server/launch.py`)
   with a scratch `ENTERJOBS_DATA_DIR`, drive it with a tiny MCP client: `list_profiles`, `attach_profile("t1")`,
   `save_profile("t2")`, `attach_pid(<that pid>)`, `set_default_profile`. Assert results, no hangs.
6. Detectability: `audit_detectability` on the copy → 18/18.
7. Only then copy the two files into `web-agent/` here, keep `.bak` copies beside them, and ask the user to `/mcp`
   reconnect (the running server must reload code). First live action: `list_profiles()` → `attach_profile("work")`
   → Google Sheets.

## 6. Rollback
- Code: `*.bak` restore (two files). Behavior: the env gates. Data: profiles are copies; `chrome_profile` is never
  written by the new code except through Chrome itself when it is the active profile.

## 7. What the SAF stack already learned (found 2026-09-03 — changes this plan)

the user's sign-in handoff script exists and is wired into the **enterjobs / job-search** stack (a newer, much larger
fork of this code: `browser_pool.py` 4,410 lines vs our 1,141). Not present in either `web-agent` copy.

| Piece | Where | Lesson for this plan |
|---|---|---|
| `resolve_security_wall_login` (MCP tool) | `SAF_FileSystem/enterjobs/mcp_server/stealth_browser.py:8776` | release the Patchright context → spawn a **plain** Chrome on the **same** `--user-data-dir` → human signs in → poll until they close it → relaunch Patchright **pinned** to that dir (`_handoff_pinned_profile_dir`, :8962). **No cookie copying at all.** |
| `release_profile_for_handoff` / `spawn_plain_chrome_for_login` | `enterjobs/anti_detection/browser_pool.py:3957 / :4119` | fail-closed: prove the old Chrome PID is dead and `SingletonLock`/`DevToolsActivePort` are gone before spawning; argv hard-asserts NO `--remote-debugging-*`, `--enable-automation`, `--headless`; tree-kill fallback; reap the child or it zombie-hangs. |
| `_PATCHRIGHT_COOKIE_STORE_FLAGS = ("--password-store=basic", "--use-mock-keychain")` | `browser_pool.py:2141` | **GATE-FIELD-FINDING-3 (2026-07-15):** plain Chrome encrypts cookies with the real macOS Keychain; Patchright launches with the mock keychain (confirmed on today's running Chrome). Mismatch → Chromium silently **purges** the auth cookies on relaunch. Fix = the plain Chrome must be spawned with the same two flags. This is the bug the SAF version is still "shipped-but-blocked" on. |
| `GOOGLE-LOGIN-BLOCK-RESEARCH.md` | SAF root | Google's "browser may not be secure" wall is triggered by the `--remote-debugging-pipe` **launch switch**, not by JS fingerprinting, and **only at credential entry — never on cookie-reuse navigation.** |
| `PLAN-ATTACH-MODE-2026-07-15.md` + `connect_persistent_over_cdp` (`ENTERJOBS_CDP_SURVIVE=1`) | SAF root / `browser_pool.py:3653` | Attach-over-CDP was designed and rejected **for sign-in** (attaching still needs the flagged switch). |

**Consequences for §3:**
- `attach_pid` stays — its job is *driver recovery*, not sign-in. The extra `--remote-debugging-port` changes nothing
  about the wall: the pipe switch is already there, and cookie-reuse navigation never trips it.
- `attach_profile("work")` is safe **because** both the rescued profile and the relaunch are Patchright → same mock
  keychain → cookies decrypt. `save_profile`'s rsync path is Patchright→Patchright only; it must **refuse** to import
  a plain-Chrome profile dir (real-Keychain cookies) instead of silently producing a purged jar.
- **Phase 2 (separate approval, not part of this upgrade):** port the handoff as `handoff_login(url)` — the SAF
  design plus the flag-parity fix — for the day Google walls a fresh sign-in inside the stealth browser. Reuse the
  SAF primitives; don't reinvent. Also worth a look: `enterjobs-runtime/profile_sync.py` + `auth_ladder.py`.

## 9. Field result the same evening — the managed-account conversion (and the fix)

Live test with the user's district Google account in the `work` profile:
1. Web sign-in worked; Chrome then showed its **enterprise** interception (`chrome://managed-user-profile-notice/`:
   "Sign in to Chrome? Set up a work profile"). `signin.allowed=false` does NOT suppress this variant, and for a
   managed account **declining signs the web session out**, so "Continue" is the only useful answer.
2. The dialog is a CDP **page target** — readable and clickable through the loopback debug port with a second
   Playwright client (`profile_upgrade/click_dialog.py`, `click_confirm.py`; shadow-DOM `cr-button#proceed-button`).
   macOS accessibility does not expose its buttons.
3. Even with "Continue to work in this profile", Chrome **moved the account into a new sub-profile `Profile 1`**
   (`Local State: profile.last_used = "Profile 1"`), left `Default` signed out, and the Playwright persistent context
   (bound to `Default`) lost its pages → `list_tabs` empty. `attach_pid` could see the logged-in jar but Playwright's
   CDP attach cannot drive that context (`new_page` → `reading '_page'`); closing strays / `Target.createTarget` don't
   help. **Attach is not the recovery for this case; relaunching on the right sub-profile is.**
4. Fix (landed, tested 7/7 + regressions 21/21, 18/18): `detect_profile_directory()` reads `Local State` and the
   launcher adds `--profile-directory=<that>` automatically (`STEALTH_AUTO_PROFILE_DIRECTORY=1`; explicit override
   `STEALTH_PROFILE_DIRECTORY`; recorded in `registry.json`). Cookie counts and `_mark_profile_clean` follow the
   sub-profile. `attach_over_cdp` now picks the context that has pages; `attach_pid` explains the managed-profile
   case and points to `attach_profile(name)`. Once the profile is managed, the interception does not recur.
5. Also learned: never rsync a live profile — a `Cookies` + `Cookies-journal` pair copied at different instants
   makes Chrome raze the cookie table on open (that is what emptied the first `work` copy, not the keychain). The
   decrypted JSON export (`profiles/<name>.cookies.json`, mock-keychain key `mock_password` → PBKDF2/SHA1,
   `saltysalt`, 1003 iters, AES-128-CBC, 32-byte SHA256(host) prefix on v10 values) is the durable form.

## 8. Remaining open items
- Fingerprint: lives in `.session_cache/fingerprint_snapshot.json`, not in the profile dir; real-Chrome mode ignores
  it anyway. Nothing to carry over.
- Chrome's `--restore-last-session` on the work profile will reopen whatever tabs the temp session had; harmless.
- Upstream: the SAF stack is the git-tracked one (`7b960eeb`). Once this lands and runs here, decide whether the
  named-profile + registry layer should be ported upstream rather than kept as a fork feature.

## 10. Round 2 — why the relaunch signed out, and the fix (2026-09-03, 19:25–19:45)

**Evidence (all read from disk / process state, nothing guessed):**
- `psutil` argv of the 19:14 Chrome: `--profile-directory=Profile 1` is ONE element → the "space mis-parse" hypothesis is dead.
- `Profile 1/Preferences` after that relaunch: `signin.allowed=false` + `allowed_on_next_startup=false` (our `_mark_profile_clean`
  wrote them into the sub-profile), `account_info: []`, `enterprise_profile_guid` present, an enterprise "Profile Report"
  upload stamped 19:14:18, and `Profile 1/Cookies` rewritten with 0 rows at 19:14:25. `Local State`:
  `profiles.profile_basenames_deleted = ["Profile 1"]`, `last_used = "Profile 2"` (a fresh "Your Chrome" Chrome created as
  the replacement). That is Chrome clearing the primary account on profile init because sign-in is disallowed, and — for a
  managed work profile — retiring the profile (cookies razed, directory scheduled for deletion). **Hypothesis 1 confirmed.**
- The 18:56 export was dead by 19:27 (HTTP probe with it → 302 to `accounts.google.com/ServiceLogin`): the web session was
  logged out server-side during that retire (or the earlier profile move). Cookie JSON does not survive a Gaia logout.
- **DICE probe (`profile_upgrade/dice_header_test.py`, headless scratch profiles, no credentials):** with
  `signin.allowed=false` Chrome sends NO `X-Chrome-ID-Consistency-Request` to accounts.google.com; with the default it does.
  So the block does exactly what §1 intended for a FRESH profile: a web sign-in stays web-only, Chrome never captures the
  account, no interception. `Profile 2` was created BY Chrome at 19:14 after our prefs write, so it never had the block →
  the user's 19:25 sign-in there was captured (`account_info` + refresh token 00:25:23Z) and the interception was raised again
  (`chrome://managed-user-profile-notice/`, left unanswered).

**Changes (`profile_upgrade/patch2.py`, exact-anchor; all additive, same env gates + `STEALTH_PROFILE_COOKIE_JSON`):**
1. `_mark_profile_clean`: if the Preferences already hold an account (`prefs_hold_account`: `account_info`, a primary
   account id, or `google.services.signin.REFRESH_TOKEN_RECEIVED`) the block is NOT written, and a block an earlier launch
   left there is REMOVED. Fresh / web-only profiles still get it. Written once, into the sub-profile Chrome will run
   (`stop()` normalises that sub-profile too; no stray `Default` seeded beside `Profile 2`).
2. `detect_profile_directory` skips sub-profiles listed in `profiles.profile_basenames_deleted` (Chrome nukes them next start).
3. `profiles/<name>.cookies.json` is the durable login: refreshed on every cookie snapshot (rotating Google tokens stay
   current) through `write_named_cookie_json` (mode 600, atomic, one `.bak`, **refuses to replace a ≥10-entry file with
   fewer than half as many cookies** — a razed jar can never clobber it); merged back on `attach_profile(name)` via
   `cookies_missing_from` (only cookies the live jar lacks; never overwrites a fresher value); `save_profile` uses the same
   writer; `list_profiles` shows `cookie_json` counts; `attach_profile` returns `cookies_imported`.
4. Tests: `signin_pref_test.py` 16/16 (no browser), `mcp_cookie_json_test.py` 10/10 (standalone server), plus the three
   existing suites re-run green.

**Field procedure after the `/mcp` reconnect:** `list_profiles()` → `attach_profile("work")` (expects `Profile 2`, no
block written because the account is present, `cookies_imported` 0 when the jar is intact) → Sheets should be logged in
with no dialog. If the interception ever reappears: never decline; `click_dialog.py` → `click_confirm.py`; export.

**Field result 21:26 (after the reconnect):** `attach_profile("work")` → `--profile-directory=Profile 2`, prefs untouched
(`signin.allowed` true, `account_info` kept; Chrome added `ProfileCreationInterceptionDeclinedPref` for the killed dialog and
nuked `Profile 1`), `cookies_imported` 0, `chrome_dialogs()` empty, Sheets logged in, refreshed `work.cookies.json` probes 200.
Chrome did NOT re-raise the interception on restart. `cookies_snapshot.json` is global, not per-profile — harmless today because persistent mode never restores
it, but a per-profile snapshot would be cleaner.

## 11. Round 3 — seeing Chrome's own dialogs (2026-09-03, ~20:00)

the user's ask: the enterprise dialog ("Sign in to Chrome? Set up a work profile…", `chrome://managed-user-profile-notice/`)
sits on Chrome's UI layer — the page driver, DOM snapshots and screenshots never see it — and it kept surprising us.
Now it is detected and relayed automatically.

- `browser_pool.py`: `list_cdp_targets(port)` (one local GET `/json/list`, no Playwright), `classify_chrome_dialogs`
  (page targets whose URL is a known dialog WebUI — `CHROME_DIALOG_URLS` — or any other `chrome://` page that is
  neither an ordinary tab WebUI (`CHROME_TAB_WEBUI`) nor a tab the driver owns), `read_chrome_dialogs` (short-lived
  second Playwright client over CDP; shadow-DOM walker returns title, direct-text-node text, buttons with id/text/
  disabled), `click_chrome_dialog_button` (by id or visible text; refuses `cancel-button` / "without an account" /
  sign-out-ish text unless `force=True`).
- `stealth_browser.py`: tools **`chrome_dialogs(read=True)`** and **`chrome_dialog_click(button, url=None,
  force=False)`**; `_chrome_dialog_notice()` (≤2 s, never raises, gate `STEALTH_DIALOG_NOTICE`) adds a
  `chrome_dialogs` field to **`list_tabs`, `stealth_navigate`, `snapshot_page`** whenever a dialog is up, with the
  standing warning never to pick "Use Chrome Without an Account".
- Verified live in `mcp_dialog_test.py`: a real `chrome://managed-user-profile-notice/` target created through a
  second CDP client is detected, read (`Welcome to your new profile | Continue | Cancel`, buttons `proceed-button` /
  `cancel-button`), relayed by all three tools, its destructive button refused, and reported gone after close.
- Caveat: the reader connects a second Playwright client to the same Chrome for ~1 s; harmless in every test and in
  tonight's live use (`peek_dialog.py`), but keep `read=False` if a driver is already wedged.
