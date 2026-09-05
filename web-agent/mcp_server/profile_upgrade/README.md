# profile_upgrade — record of the 2026-09-03 named-profile / attach-by-PID upgrade

The LIVE files (`anti_detection/browser_pool.py`, `mcp_server/stealth_browser.py`) are the source of truth;
`*.bak_20260903` beside them are the pre-upgrade originals. See `../PROFILE_UPGRADE_PLAN.md`.

- `patch_pool.py`, `patch_server.py` — the first-round patches (history; the sub-profile change was applied on top).
- `pool_test.py` (21 checks), `mcp_client_test.py` (18 checks, drives a standalone server), `subprofile_test.py` (7) — run
  from a scratch dir with `ENTERJOBS_DATA_DIR` pointed at a throwaway cache; all headless.
- `peek_contexts.py`, `peek_dialog.py`, `peek_text.py`, `click_dialog.py`, `click_confirm.py` — how to READ and CLICK
  Chrome's own WebUI dialogs (e.g. `chrome://managed-user-profile-notice/`) through the loopback debug port with a
  second Playwright client. Adjust `PORT` (see `profiles/registry.json`).

Round 2 (same evening — PLAN §10): `patch2.py` (account-safe sign-in block, deleted-sub-profile skip, durable
`profiles/<name>.cookies.json` merge/refresh/guard; `.bak_20260903b` are the pre-round-2 files), `signin_pref_test.py`
(16 checks, no browser), `mcp_cookie_json_test.py` (10 checks, standalone server), `dice_header_test.py` (proves
`signin.allowed=false` switches off Chrome's `X-Chrome-ID-Consistency-Request`, i.e. DICE, for a fresh profile).

Round 3 (PLAN §11): `patch3.py` (Chrome-UI dialog detector/reader/guarded clicker + automatic notices; `.bak_20260903c`
are the pre-round-3 files), `dialog_classify_test.py` (7, no browser), `mcp_dialog_test.py` (15, standalone server;
creates a real `chrome://managed-user-profile-notice/` target through a second CDP client and checks the whole relay).
