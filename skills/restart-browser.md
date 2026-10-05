---
description: Restart the stealth browser after a crash (browser_died) or for a clean slate — checks system health first, then restart_browser restores URL, tabs and cookies.
---

# Restart Stealth Browser

Respawn the stealth browser and recover prior session state (URL, tabs, logins).
Use when a tool call returned `browser_died` or when you manually want a clean slate.

## How to handle it (behavior matrix)

1. **Call `mcp__stealth-browser__get_system_health`** first to see current pressure.

2. **If `level` is `none` or `moderate`:** auto-recover is safe.
   - Call `mcp__stealth-browser__restart_browser`.
   - Tell the user: "Browser crashed, system looks healthy. Restarted from last URL: {url}. Restored {cookies} cookies and {tabs} tab(s)."

3. **If `level` is `high` or `critical`:** STOP. User action required first.
   - Tell the user: "Browser crashed. System pressure is {level}: {memory.detail}, {cpu.detail}. Please close {tabs/apps/orphans per payload} before I restart."
   - WAIT for the user to confirm ("go", "ready", "done").
   - Then call `mcp__stealth-browser__restart_browser`.

4. **After restart:** continue whatever flow was interrupted (the `_last_url` is re-navigated; logins are restored from disk snapshot; tabs are re-opened).

## What restart_browser does

- Snapshots all cookies to `<profile>/cookies_snapshot.json` (per-profile; the profile lives under `web-agent/.session_cache/`) BEFORE tearing down (preserves logins)
- Reaps orphan `stealth_browser.py` Python processes (leftover zombies from prior crashes)
- Tears down dead context via `_cleanup()`
- Spawns a fresh browser via `_ensure_session(_last_url)`
- Restores cookies from the snapshot
- Re-opens every tab that was tracked in `_tab_state`
- Returns `{restarted, url, tabs_restored, cookies_restored, orphans_killed, system_health, notes}`

## What WON'T recover

- **In-flight form text** (e.g. half-written cover letter that was never submitted) — not persisted anywhere, gone forever. Warn the user they'll need to re-enter it.
- **Sites with fingerprint-tied sessions** (rare) — persistent login cookies may not be honored by sites that verify browser fingerprint on every request. The user may need to re-login on those specific sites. Most sites use cookie-based auth that WILL restore.
- **Multi-step form state held only in memory** — some sites save this server-side, others don't. When re-navigating, check if the flow resumed where you left off; if not, warn the user.
