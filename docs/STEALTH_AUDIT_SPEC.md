# Stealth Browser — Detectability Audit Spec

> Companion to `STEALTH_BROWSER_REFERENCE.md`. This is the **repeatable** audit: the external oracles to
> visit, the exact values that count as a pass, the full catalog of detection vectors (8 categories), and
> the open findings. Run it whenever the engine, channel, Patchright version, or launch flags change.
> Engine context: Patchright + **real Google Chrome** (channel=chrome), headed, macOS Apple Silicon (M1).
> First written 2026-06-21.

---

## 0. TL;DR verdict (last run 2026-06-21, Chrome 149)

**Strong.** The browser is undetectable on the vectors that matter most (network/TLS, CDP Runtime.enable,
GPU/codecs, trusted input). It runs *real* Chrome, so the whole network layer is genuine. **One real
finding** (main-world `navigator.webdriver` reads `undefined`, not `false`) and **one audit methodology
gap** (we measure the isolated world, not the main world). Both are documented in §3.

| Live oracle | Result |
|---|---|
| `audit_detectability` (internal) | ✅ **18/18 PASS** (incl. new `webdriver_main_world`) |
| rebrowser `runtimeEnableLeak` | ✅ No leak (the one serious vendors gate on) |
| rebrowser `navigatorWebdriver` (main world) | ✅ **🟢 "No webdriver presented"** (was 🔴 `undefined`/own-prop) — fixed §3.1 |
| main-world `navigator.webdriver` | ✅ `false` (boolean), instance clean (`getOwnPropertyNames(navigator)` ∌ webdriver), prototype getter `[native code]` |
| Sannysoft webdriver | ✅ `0 failed rows`, "missing (passed)" (was 1 failed / "present") |
| TLS/HTTP2 (`tls.peet.ws`) JA4 `t13d…h2`, H2 `m,a,s,p` | ✅ genuine Chrome — UNCHANGED by the patches |
| Injected mouse `isTrusted` | ✅ true |
| Injected keystrokes `isTrusted` | ✅ **15/15 true, 0 untrusted** (trusted Tab commit; `change`+`blur` trusted) |
| CreepJS "% like headless" / `hasTrust` | ⚠️ 38% / false — UNCHANGED by the patch (no new lie from the toString mask) — soft quirk, §3.3 |

> **Status (verified 2026-06-21, Chrome 149):** the main-world `webdriver=false` patch (§3.1), the
> main-world audit check (§3.2), and the trusted commit-tail (§2.6) are CODED in both stacks AND
> verified live after MCP restart. All gates green. The toString mask passed CreepJS with no new hard
> lie (the one risk did not materialize).

---

## 1. How to run (quick)

> **Executable runbook:** the `/audit-browser` skill (`.claude/commands/audit-browser.md`, present in
> every stack) contains every method below as copy-pasteable steps. Saying
> **"audit browser"** triggers it. This section is the summary; the skill is the step-by-step.

Drive the stealth browser to each oracle, then read the result. None require sign-in.

1. **Internal gate:** call `audit_detectability` (add `deep=True` for the external probes). Must be 18/18
   (incl. `webdriver_main_world`).
2. **CDP leaks:** navigate `https://bot-detector.rebrowser.net/` → read the results table. `runtimeEnableLeak`
   must be 🟢. `dummyFn`/`sourceUrlLeak`/`mainWorldExecution`/`exposeFunctionLeak` ⚪️ (untriggered = isolated
   world = safe).
3. **Network layer:** navigate `https://tls.peet.ws/api/all` → JA4 must start `t13d…h2`; Akamai H2 pseudo
   order must be `m,a,s,p`; UA version must match the JA4 cohort. (Invisible to JS — this page is the only way.)
4. **Trusted input:** inject a button + input with `isTrusted`-logging listeners, click + type via the stealth
   tools, confirm `isTrusted===true` (see §2.6 for the exact snippet).
5. **Main-world property check (NEW — see §3.2):** read navigator props via an injected `<script>` (main
   world), NOT via `browser_evaluate` (isolated world). Especially `navigator.webdriver` must be `false`.

---

## 2. Detection-vector catalog (test these)

Each row: **signal · how to test (in our browser) · expected human value · severity**. Compiled from a
research swarm against fingerprint.com, antoinevastel.com, CreepJS source, browserleaks, rebrowser-patches,
brotector, JA3/JA4 specs, and vendor docs.

### 2.1 Navigator / DOM property tells
- **navigator.webdriver** · read in **main world** (§3.2) · `false` (boolean, native prototype getter) · **HARD**
- **webdriver descriptor** · `Object.getOwnPropertyDescriptor(Navigator.prototype,'webdriver')` · exists, native getter · HARD
- **permissions ↔ Notification** · `(await navigator.permissions.query({name:'notifications'})).state` vs `Notification.permission` · consistent (no denied/prompt split) · **HARD**
- **userAgentData high-entropy** · `await navigator.userAgentData.getHighEntropyValues(['platform','architecture'])` · `{platform:"macOS",architecture:"arm"}` · HARD
- **toString of patched fns** · `navigator.permissions.query.toString()` · contains `[native code]` · HARD
- **plugins / mimeTypes / pdfViewerEnabled** · `navigator.plugins.length`, `navigator.pdfViewerEnabled` · >0 / true · soft
- **languages** · `navigator.languages` · `["en-US","en"]`, matches Accept-Language · soft
- **window.chrome** · `'chrome' in window && 'runtime' in window.chrome` · true · soft
- **hardwareConcurrency / deviceMemory / maxTouchPoints** · read · plausible (8–12 / 8 / 0 on Mac) · soft

**Highest value:** the permissions↔Notification consistency pair — single binary anomaly every vendor checks.

### 2.2 Canvas / WebGL / Audio / Font
- **WebGL UNMASKED_RENDERER** · `gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)` · `ANGLE (Apple, ANGLE Metal Renderer: Apple M1…)` — never SwiftShader/llvmpipe · **HARD**
- **WebGL UNMASKED_VENDOR** · same w/ 0x9245 · `Google Inc. (Apple)` · HARD
- **WebGPU adapter** · `(await navigator.gpu.requestAdapter()).info` · `{vendor:"apple",architecture:"metal-3"}` — must agree w/ WebGL · soft→hard
- **Canvas 2D hash stability** · `toDataURL()` twice · identical within session (per-pixel jitter = spoofer tell) · HARD
- **OfflineAudioContext FP** · DynamicsCompressor render, sum samples · present + stable across runs · HARD
- **Native fn toString** (canvas/gl getters) · `Function.prototype.toString.call(fn)` · `[native code]` · HARD
- **Proxy lie traps** (CreepJS `queryLies`) · `new fn()`, `fn.apply()`, descriptor keys · zero lies; descriptors only `length,name` · **HARD**
- **Font enumeration** · `measureText`/offsetWidth probe · macOS font metrics, Apple-only fonts present · soft

**CreepJS link:** "% like headless"/"lies" is driven mostly by native-fn `toString` + Proxy tampering and any SwiftShader WebGL tell.

### 2.3 CDP / automation-protocol leaks
- **runtimeEnableLeak** · rebrowser oracle · 🟢 No leak · **HARD** (Cloudflare/DataDome gate here)
- **cdc_/$cdc_/__webdriver/__selenium** · `Object.keys(window).filter(k=>/cdc_|webdriver|selenium/i.test(k))` · empty · HARD (Selenium-only; N/A for Patchright)
- **sourceUrlLeak** · throw Error in injected cb, parse `.stack` · only app/origin frames · soft
- **mainWorldExecution / pwInitScripts** · rebrowser oracle · untriggered / undefined · soft→hard
- **brotector canvas/CSS mouse visualizer** · load brotector page, move mouse · no arc at cursor · soft

**Verify:** rebrowser-bot-detector is the canonical oracle. Patchright runs JS in isolated worlds and never calls `Runtime.enable`/`Console.enable` → leak closed (confirmed 2026-06-21).

### 2.4 Headless / environment completeness
- **HeadlessChrome UA token** · `/HeadlessChrome/.test(navigator.userAgent)` · false · HARD (fixed by real Chrome)
- **proprietary codecs** · `document.createElement('video').canPlayType('video/mp4; codecs="avc1.42E01E"')` · `"probably"` · **HARD** (real Chrome ships H.264/AAC; bundled Chromium does NOT — a reason we run real Chrome)
- **speechSynthesis voices** · `speechSynthesis.getVoices().length` (after `voiceschanged`) · >20 on macOS · HARD (test after delay; transient 0 on first call)
- **mediaDevices** · `(await navigator.mediaDevices.enumerateDevices()).length` · >0 · soft
- **outerHeight/Width ≠ 0; outer>inner** · read · real window dims · HARD (fixed by headed)
- **screen.availHeight < screen.height** · read · true (macOS menubar/Dock) · soft (a CreepJS "like-headless" contributor — see §3.3)
- **Battery API** · `'getBattery' in navigator` · true · soft

### 2.5 TLS / HTTP-2 / network layer (invisible to JS)
- **JA3 / JA4** · `tls.peet.ws/api/all` · JA4 starts `t13d…h2`, lands in Chrome cohort · **HARD**
- **Akamai H2 fingerprint** · same · SETTINGS + pseudo-order `m,a,s,p` · **HARD**
- **header order/casing (JA4H)** · same · Chrome's fixed order · soft→hard
- **UA ↔ TLS-stack agreement** · same · UA version matches JA4 cohort (no OpenSSL/curl/Go signature) · **HARD**

**Note:** real Chrome → real BoringSSL + Chrome H2 stack → no network tell. A plain tunneling proxy does NOT
change JA3/JA4 (handshake is end-to-end); only a TLS-terminating/MITM proxy would (and that would *create* a
mismatch). Confirmed pass 2026-06-21.

### 2.6 Behavioral / biometric
- **isTrusted on injected input** · arm listener, click/type via stealth tools · `true` · **HARD**
- **mousemove before click** · count `mousemove` before a click · dozens, curved path · HARD
- **mouse path geometry / velocity** · log coords, measure curvature + accel · Bezier, bell-shaped accel, micro-jitter, overshoot · HARD
- **typing produces key events** · keydown/keyup/input per char · ~1 keydown/char, log-normal inter-key timing · HARD
- **scroll dynamics** · log wheel/scroll · variable speed, momentum, read-pauses · HARD

**isTrusted test snippet (main test):**
```js
// arm
() => { const b=document.createElement('button'); b.id='__tbtn'; document.body.appendChild(b);
        window.__t='pending'; b.onclick=e=>window.__t=e.isTrusted; return 'armed'; }
// then click_element('#__tbtn'), then read window.__t  → must be true
```
2026-06-21: click `isTrusted=true`; typing 14/16 trusted (2 untrusted = the post-type synthetic
`keyup`+`blur` commit chain in `fill_field`). Real keystrokes are CDP-trusted.

### 2.7 Cross-signal consistency & CreepJS lies
- **timezone ↔ offset ↔ IP geo** · `Intl.DateTimeFormat().resolvedOptions().timeZone` vs `getTimezoneOffset()` vs IP · all agree · HARD
- **languages ↔ Accept-Language** · compare · match · HARD
- **WebGL GPU ↔ platform ↔ UA ↔ userAgentData** · 4-way · all macOS/Apple · HARD
- **worker ↔ main** (UA/TZ/GL/concurrency) · probe in Worker vs window · identical · **HARD**
- **Function.toString proxy / prototype tampering** (CreepJS lies) · native-code + Proxy recursion checks · no lies · HARD
- **screen.availHeight < height / inner < screen** · read · true · soft (CreepJS like-headless drivers)

### 2.8 Commercial vendor signal map (what real-world gatekeepers weight)
- **Cloudflare** — TLS/H2 + IP reputation > JS fingerprint > behavior. Cookies `__cf_bm`/`cf_clearance`.
- **DataDome** — TLS/JA3/JA4 + H2 + behavioral ML > IP > JS. `datadome` cookie; 403 JSON block.
- **Akamai Bot Manager** — TLS-first (mismatch = silent drop) + `_abck` sensor. Cookies `_abck`/`bm_sz`.
- **Imperva/Incapsula** — TLS/JA4 first + `reese84` (~700-dim) fingerprint. Cookies `reese84`/`visid_incap_*`. (Library DBs like EBSCO/ProQuest are plausibly Imperva/Cloudflare-class — unconfirmed; audit accordingly.)
- **HUMAN (PerimeterX)** — IP + TLS gate, then JS fingerprint is the decider. `_px3` cookie; press-hold CAPTCHA.
- **Kasada** — JS proof-of-work VM + sensor encryption. `x-kpsdk-*` headers.
- **reCAPTCHA v3 / Enterprise** — behavior + JS fingerprint; almost no TLS. Returns a score (invisible).

**Priority order to defend (ranked):** 1) TLS/HTTP-2 fingerprint, 2) JS device fingerprint + CDP artifacts,
3) behavior + IP reputation (datacenter IP is a near-universal trip — favor residential/real IP).

---

## 3. Open findings & action items

### 3.1 ✅ `navigator.webdriver` was `undefined` in the MAIN world — FIXED & VERIFIED (2026-06-21)
**Verified after restart:** rebrowser `navigatorWebdriver` 🟢 "No webdriver presented"; main world →
`false` (boolean); `Object.getOwnPropertyNames(navigator)` no longer contains `webdriver` (instance clean);
audit `webdriver_main_world` PASS; Sannysoft webdriver 0 failed rows; CreepJS unchanged (mask added no lie).
**Key correction:** the original main-world `undefined` came from `STEALTH_INIT_SCRIPT` defining webdriver
on the navigator INSTANCE via `add_init_script` — which DOES reach the main world here (contra the §6
"neutralized" note). The instance definition also created an own-property tell. Fixed by removing the init
def and owning webdriver solely via the CDP prototype patch (+ defensive instance-delete). Details below.

- **Measured 2026-06-21:** main world (injected `<script>`) → `typeof navigator.webdriver === 'undefined'`
  (but `'webdriver' in navigator === true`); isolated world (`browser_evaluate`) → `false`.
- **Why:** `--disable-blink-features=AutomationControlled` makes the main-world getter return `undefined` on
  Chrome 149. Patchright's `false` patch lands only in the isolated world (main-world `add_init_script`
  overrides are neutralized — `STEALTH_BROWSER_REFERENCE.md` §6). Real Chrome can't be binary-patched.
- **Fix shipped (code):** `MAIN_WORLD_STEALTH_JS` (`browser_pool.py`) defines a `Navigator.prototype.webdriver`
  getter returning `false` with a native-masked `Function.prototype.toString`, injected into the **main
  world** via raw CDP `Page.addScriptToEvaluateOnNewDocument` (no `worldName`, `runImmediately`) by
  `_enable_main_world_stealth()` in `stealth_browser.py` — applied to every page/tab incl. restored ones.
  Keeps real Chrome (codecs/signed binary). **Pending: MCP restart + re-audit** (confirm rebrowser
  `navigatorWebdriver` 🟢, CreepJS records no new *hard* lie from the toString mask). If CreepJS flags the
  mask, fall back to bundled Chromium (`BROWSER_CHANNEL=""`).

### 3.2 ✅ Audit now measures the MAIN world (blind spot closed — pending verify)
`audit_detectability` previously ran only via Patchright `evaluate` (isolated world). **Fixed (code):** the
driver now reads `navigator.webdriver` in the **main world** via CDP `Runtime.evaluate` and feeds it to
`evaluate_audit(..., main_world=…)`, which adds a **HARD** `webdriver_main_world` check (must be boolean
`false`). The gate now fails loudly if the main world ever diverges. Verify after restart.

### 3.3 ℹ️ CreepJS "38% like headless" / `hasTrust:false` — mostly a quirk
Driven by soft environmental signals (window-chrome geometry: `screen.availHeight==height` /
`inner==screen` on automated windows, blank/odd `userAgentData`) plus any residual `Function.toString`
patch registering as a "lie". CreepJS penalizes *any* non-typical-desktop automated Chrome, so a moderate
score on a clean browser is expected — not a true exposure. Highest-leverage improvements: run a realistic
windowed session so `availHeight < height` and `inner < screen`; eliminate any `Function.toString`/getter
patches so no *hard* lie is recorded (what actually flips `hasTrust`).

---

## 4. Pass criteria (gate)
Ship-ready when ALL hold: `audit_detectability` 17/17 · rebrowser `runtimeEnableLeak` 🟢 · `tls.peet.ws`
JA4 `t13d…h2` + H2 `m,a,s,p` · injected input `isTrusted=true` · **main-world `navigator.webdriver === false`**
(§3.1 — currently `undefined`; the one open hard-ish item) · no CreepJS *hard* lies. Soft CreepJS
"like-headless" % is informational, not a gate.
