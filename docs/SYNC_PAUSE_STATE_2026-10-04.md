# EnterWeb ← in-house stealth-browser sync — paused state (2026-10-04)

Working tree is UNCOMMITTED; nothing staged. Fork point: in-house stack @ 2026-06-23; source HEAD 2026-09-30.

## Capability gap that was found (in-house had, EnterWeb lacked)
- Tools: `organic_navigate`, `show_file_preview`, `clear_cookies`, `reconnect_browser`, `switch_session`, `resolve_security_wall_login` (66 → 72 tools).
- Engine fixes: Google "browser may not be secure" wall detection + plain-Chrome login handoff; leased warmth-ranked profile pool (`.ej_lease`); fail-closed SingletonLock (dead vs unknown); Windows lock truth + no second window + tree-kill on close (BS-1..4); per-profile cookie/fingerprint snapshots; shared saved-password store (`login_data_store.py`); native-OS timezone; organic cross-site navigation default; real-Chrome guarantee + bundled-Chromium risk gate; CDP survive/reconnect; warm-Google preflight; potato-perf RAM cap; blank-tab hygiene; frozen/Windows path + UTF-8 fixes in support modules.
- Arsenal: ADP OTP refinement + 6 sections (Monster/hrdepartment, SF QuickApply, SAP SF partial, LinkedIn single-page EA OS-dialog upload, Ladder I organic navigation, Reddit research rung).
- Skills: audit-stealth, restart-browser. Field notes from operating memory.
- Raspberry Pi / arm64 port (pinned deps, Chromium shim, SSH stdio entry).

## Ported (where)
- `web-agent/mcp_server/stealth_browser.py` (3-way merge, EnterWeb profile/dialog/security layers kept), `web-agent/anti_detection/browser_pool.py` (in-house HEAD + EnterWeb's 10 hunks), support modules, `login_data_store.py`, new `anti_detection/chrome_locator.py`, unit selftests, `web-agent/tests/` (pytest).
- `detectability_audit.py`: arch rule no longer false-fails arm64 Linux. `STEALTH_ACCEPT_BUNDLED_CHROMIUM=1` env opt-in for the risk gate. Legacy cookie-snapshot fallback.
- `arsenal/`, `docs/FIELD_NOTES.md`, `docs/RASPBERRY_PI.md`, README, STEALTH_BROWSER_REFERENCE, SESSION_CACHE_README, `skills/`, `platform/pi/`, `requirements-pi.txt`, `install.sh --pi`, `run_tests.sh`, `requirements.txt` (fastmcp<3, tzlocal).

## Deliberately not ported
EnterJobs product: fit-judge tools (evaluate_candidate, submit_fit_verdict, disagreement_report) + helpers, résumé-menu tools (tailor_resume_menu, set_resume_pages, capture_resume_style), fit_judge/rank/pay_norm/sweep_ledger/geo/knockout/role_filter updates, diag_upload (remote telemetry), callable-node contract, wall_classify hook, fleet-heartbeat headers (hostname), prewarm-sessions skill, job-pipeline tests. No session cache, cookies, profiles, DBs or personal data.

## Left to do
- Independent opus review (stopped early by the pause) returned PASS-WITH-NITS: completeness OK, nothing lost vs HEAD, merges correct, no PII, quick tests pass. Still to check: new non-loopback network calls and stray cookie/.db/profile files. Nits: (1) the named-profile launch takes no `.ej_lease` and relies only on SingletonLock (`browser_pool.py` ~L3860); (2) the legacy cookie-snapshot fallback (`stealth_browser.py` ~L1444) is never consumed, so it is re-read for every profile that has no snapshot yet.
- Owner decisions: licensing (no LICENSE file in repo); keep organic navigation default ON?; field-test the Pi path on the device via `install.sh --pi`.
- Commit via /commit, then resync installed workspaces (README "Updating").

## Test status (Mac, python3.11)
`./run_tests.sh` full: 13/13 unit selftests, 26/26 pytest, 94/94 profile-layer checks — ALL SUITES PASSED. Secrets/PII grep over every changed/new file: no hits.

## Final review pass (2026-10-05)
- Full suite: 13/13 selftests, 29/29 pytest (+3 in `web-agent/tests/test_review_loose_ends.py`, red on pre-fix code), 94/94 profile checks.
- Nit 1 FIXED: a named-profile launch now claims `.ej_lease` (fails closed if a live sibling holds it) and records it in `_leased_profile_dir` so stop()/switch_session release it.
- Nit 2 FIXED: after a successful import, the legacy `<data_dir>/cookies_snapshot.json` is renamed to `.migrated` (never deleted), so it seeds one profile only and no longer sits outside the 7-day TTL sweep.
- Network audit: the sync added no new outbound HTTP clients and no telemetry. New browser destinations: google.com/bing.com (organic navigation), google.com/chrome (install hint text only), loopback CDP. Already at HEAD and unchanged: `skills_client.py` (default `enterjobs-api-production.up.railway.app`) and `arsenal_client.py` (ENTERJOBS_API_URL). Both make calls only when an ENTERJOBS API key resolves. Owner decision: keep, or default them off for a standalone EnterWeb.
- `.backups/` added to `.gitignore` (it holds a tarball of the dirty tree).
