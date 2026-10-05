---
description: Fast stealth-browser detectability self-audit — runs the internal audit_detectability gate (fingerprint + human typing; deep=True adds sannysoft/CreepJS/incolumitas) and reports pass/fail. For the full multi-method runbook use /audit-browser.
---

# /audit-stealth — detectability self-audit

> **For the FULL audit (all methods), use `/audit-browser`** — it runs this internal gate PLUS the
> bot-detector.rebrowser.net (CDP leaks + main-world structure), tls.peet.ws (TLS/HTTP-2), and isTrusted
> behavioral tests, with copy-pasteable steps. This skill is just the fast internal `audit_detectability`
> gate (Test 1 of that runbook).

Run the stealth-browser detectability harness on demand: confirm the browser
still presents as a genuine human Chrome **and** types like a person, and
optionally cross-check against public bot-test sites.

This is the `audit_detectability` gate (worth running as a pre-flight before any high-stakes
session), exposed for ad-hoc "are we still invisible?" checks after touching `web-agent/anti_detection/browser_pool.py`,
`web-agent/mcp_server/stealth_browser.py`, `web-agent/applicator/human_behavior.py`, or after a Chrome/Patchright upgrade.

## Steps

1. **Ensure the browser is alive.** If no session, `stealth_navigate("https://duckduckgo.com/")` first (any normal page works; avoid running the probe on a sensitive logged-in page).

2. **Run the audit (deep by default for a manual run):**
   ```python
   audit_detectability(deep=True)
   ```
   - `deep=False` = the fast local gate (fingerprint + typing). 
   - `deep=True` = also drives `bot.sannysoft.com`, `abrahamjuliot.github.io/creepjs`, `bot.incolumitas.com` in a throwaway tab and returns their raw signals.

3. **Report the verdict.** Print:
   - `passed` + `summary`
   - Any `hard_failures` (these mean DETECTABLE — name the failing check + its `note`)
   - Any `warnings`
   - For `deep`: the per-site signals, noting that Sannysoft "WebDriver (New) = present" and CreepJS "% like headless" are **documented quirks that flag real Chrome too** — not failures.

4. **On a HARD failure**, point at the likely cause: a fingerprint regression (`browser_pool.py` launch args / UA override) or a typing regression (`fill_field` Tier 1 reverted to instant fill). Note that code changes load only after a **full Claude Code restart** (kill stale `stealth_browser.py` if a resume reattaches) or an MCP reconnect (`/mcp`).

## What it asserts (canonical list lives in `anti_detection/detectability_audit.py`)
- `navigator.webdriver === false` (NOT `true`, NOT `undefined`)
- UA↔platform agree; UA-string Chrome version === Client-Hints version
- WebGL present + GPU vendor matches CPU architecture (macOS: Apple GPU <-> arm64; elsewhere no Apple GPU — an arm64 Linux/Pi with a Broadcom GPU is genuine)
- zero `cdc_`/`$cdc`/selenium/puppeteer/playwright leaks (window + iframe)
- window↔worker UA/platform/languages/hardwareConcurrency/timezone consistency
- typing: short values type key-by-key (`tier1_human_type`, discrete + variably-timed); long values paste (human) = info
- worker `webdriver` absence = correct per W3C spec → never a failure

## NEVER
- Don't treat the Sannysoft "WebDriver (New)" red row or CreepJS "% like headless" as a failure — they flag genuine Chrome too.
- Don't run the regression pytest (`web-agent/tests/test_detectability_audit.py`) during a live task — it's a maintenance test (run after editing the audit logic; `./run_tests.sh quick` includes it).
