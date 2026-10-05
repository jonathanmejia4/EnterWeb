# Stealth Browser — Field Notes

Operational knowledge for driving the Patchright-based stealth browser via its MCP tool surface.
These are reusable techniques learned from real sessions, not a log of any particular task.

---

## Never sign in

**This overrides everything else.** The agent NEVER signs in, enters credentials, fills a
login/sign-in/signup form, or clicks through SSO / 2FA / "verify it's you" / password prompts —
not ever, not "just this once."

The moment a sign-in page appears (a login/SSO/2FA/password page, or any form asking for
username/password/one-time-code): **stop immediately.** Type nothing. Say something like:

> "Sign-in page — please log in yourself, then tell me to continue."

Then **wait.** Do not proceed, do not poll, do not auto-resume even if the page now looks
logged-in. Resume only when the human **explicitly** says to (e.g. "go", "done", "proceed").
Detecting that a login succeeded is not permission to continue — only the human's own words are.

---

## The browser's clock is spoofed — never trust it for real time

The stealth browser spoofs its internal clock for fingerprinting purposes. `new Date()` evaluated
inside the page (and any wall-clock time derived from it) can be off by many hours — one session
measured it roughly 14 hours behind real time, which made an already-overdue item look like it
still had time left.

For the *actual* current time, or whether something is on-time vs. late, use an authoritative
server-side signal instead of the in-page clock:
- a status badge the site itself renders ("Overdue" / "Late" / "Submitted" / "Closed")
- a "server time" / timezone header the site displays on a submission page
- the timestamp the server stamps on a post or submission immediately after you make it
- the harness/host-provided date, if one is available

Never advise a human about a deadline based on the browser's own `Date` object.

---

## Browser crash recovery

If a tool call returns something like `browser_died`, call the browser's restart tool
(`restart_browser`). It restores the last URL, tabs, and cookies. Don't abandon the task or ask
the user to log in again — just restart and continue from where you were.

---

## Named browser profiles

Keep logins for different accounts/domains in **separate named profiles** rather than one shared
profile — e.g. a `school`/SSO-style profile and a `work`/personal-Google-style profile. Never merge
the two; pick the profile that matches the site you're about to use.

**Tools:**
- `list_profiles()` — cookie counts, lock state, cookie-store size, which profile is live/default.
- `attach_profile(name)` — switches the live browser to a named profile (the on-disk candidate
  with the most cookies wins and gets promoted); after launch it merges back any cookie present in
  that profile's durable cookie export that the live cookie jar is missing, and reports how many
  it imported.
- `save_profile(name)` / `set_default_profile(name)`.
- `attach_pid(pid)` — re-adopts an already-running browser process whose driver connection has
  wedged, without spawning a new browser window.

**If a tab-listing call reports zero tabs while a browser window is clearly still open on screen:**
call `list_profiles()` then `attach_pid(<pid>)` to re-adopt it. Do **not** reconnect/restart the
MCP server itself as a first move — that spawns a brand-new server and orphans (kills) the old
server's browser window, losing whatever session state was live in it. Only restart the server if
the login state has already been safely exported.

**Durable login storage:** keep a decrypted, exported copy of each profile's cookies on disk
(mode 600). Refresh it automatically on every cookie snapshot, and guard the refresh so a mostly-
empty in-memory cookie jar can never overwrite a healthy on-disk export (e.g., never let a jar with
under half as many entries replace the existing file). If a relaunch ever comes up signed out,
restoring from this export is the fix. This does **not** survive a server-side logout of the
account — never let the browser sign an account out from under you.

**Managed/enterprise Google-style accounts — three hard-won rules:**
1. A "block Chrome's account capture" setting (so a plain web sign-in doesn't try to convert into a
   full OS-level browser profile) is safe to write into a **fresh, empty** profile, but:
2. That same setting must **never** be written into a profile that **already holds** a signed-in
   account. Doing so causes the browser to strip the account on next init — for a managed/work
   account this can retire the whole profile: cookies wiped, the profile marked deleted, the web
   session logged out. Always check whether a profile already has account info before touching
   this setting.
3. Enterprise/managed-profile dialogs (e.g., a "this profile is managed by your organization"
   notice) render in the browser chrome's own UI layer — DOM snapshots and screenshots taken
   through automation **cannot see them**, so they need a dedicated relay: a `chrome_dialogs()`
   call surfaces the dialog's text and buttons, and `chrome_dialog_click(button)` presses one (a
   "sign out" style button should be refused by default and only pressed with an explicit
   override flag, since it silently destroys the web session). Always report what a detected
   dialog says before acting on it. If such a dialog can't be resolved cleanly, leaving it
   unanswered and relaunching the browser is often safer than clicking through it — that clears
   the interception without invalidating the session. If you do have to click through it, always
   re-export cookies (`cookie_export`) immediately afterward, since the account may move to a new
   sub-profile directory that the next relaunch needs to know about.

Keep a rollback path (env flags / deleting the "clean profile" marker) so a fresh profile with the
account-capture block enabled can be re-created cleanly if something goes wrong.

---

## If the browser won't launch

Symptom: something like `BrowserType.launch_persistent_context: Connection closed while reading
from the driver`, repeatedly, including after a restart-browser call. Don't just keep retrying —
**diagnose by launching the underlying browser automation library directly from a shell**, outside
the MCP tool, to isolate which layer is broken:

```bash
python3 -c "from patchright.sync_api import sync_playwright; ..."
# launch_persistent_context(<profile-dir>, headless=True), then again with headless=False
```

Two distinct failure modes, two different fixes:

1. **The direct shell launch works, but the MCP tool still fails.** The MCP server *process*
   itself is wedged, not the browser. Find and kill that specific server process (be careful to
   target only the correct one if duplicates exist elsewhere on the machine), then have the human
   reconnect that MCP server (a lightweight reconnect, not a full session restart), reload the
   tool list, and continue. This is usually enough.

2. **Even the headed (non-headless) shell launch fails**, with something like `Mach rendezvous
   failed, terminating process (parent died?)` — this means the OS's window-server / inter-process
   messaging layer is broken system-wide, almost always following a computer crash or a heavy
   background-process storm. Headless launches still work; only headed launches (which the stealth
   browser needs, since headless is more detectable) fail. This is **not fixable from inside the
   session** — reconnecting the MCP server, clearing browser lock files, and waiting for load to
   drop have all been observed to fail against this specific symptom. The fix is to have the human
   **reboot the machine** (or fully log out and back in) to reinitialize the window-server layer;
   no files are affected. The moment you see `Mach rendezvous failed` specifically, skip straight to
   asking for a reboot rather than spending time on lighter fixes.
   After a reboot, a previously-logged-in web session may have expired and land on a login page —
   if there's an SSO button (e.g. "Sign in with Microsoft" / "Sign in with Google") that passes
   straight through because the underlying SSO session is still valid, clicking that button is
   fine (it's not entering credentials). If it instead prompts for an actual email/password/code,
   that's a sign-in wall — stop and follow the never-sign-in rule above.

---

## Rich-text editors (TipTap/ProseMirror-style contenteditable boxes)

Many modern web apps use a `contenteditable` div (commonly a TipTap/ProseMirror editor) instead of
a real `<input>`/`<textarea>` for rich text — forum posts, comments, long-form answers. Two things
break naive automation here:

- **A generic "fill field" tool will not work** — it isn't a real input element, so value-setting
  approaches simply fail.
- **Synthetic clipboard-paste events double- or triple-fire** in these editors — one simulated
  paste can land two or three duplicate copies of the text. Never use a synthetic `ClipboardEvent`
  to type into one of these.

**The reliable technique:** focus the contenteditable div, clear any existing content (select all
node contents, then `execCommand('delete')`), then type paragraph-by-paragraph with
`execCommand('insertText', false, text)`, inserting `execCommand('insertParagraph')` between
paragraphs. This fires the editor's input pipeline exactly once per call, with no duplication. You
can sanity-check you're dealing with this kind of editor by looking for a `contenteditable` div
with a class name like `tiptap`/`ProseMirror` in the DOM — a toolbar that looks like a classic
WYSIWYG editor (File/Edit/Insert/Format menus) can still be this same underlying technology
underneath, so don't assume a different API just because the toolbar looks different.

**Inline "reply to this specific post" composers — two gotchas:**
1. **Verify the recipient before typing, not by screen position.** A reply composer that gets
   inserted inline into a long comment/discussion tree often renders near the top of the visible
   panel regardless of which post you actually triggered it from — so where it appears on screen is
   *not* proof of which post it's attached to. Instead, climb the DOM from the live composer element
   up to its nearest structural ancestor (e.g. the tree-item wrapping that one post) and confirm that
   only the intended target's unique content is inside that ancestor. If a different post's content
   wraps the composer, you opened the wrong one — discard and re-target rather than typing into it.
2. **The submit button can start out disabled after programmatic typing.** If you typed text via
   `execCommand`, the framework's own input listener may not have fired yet, so a "reply"/"post"
   button can remain disabled even though the text is visibly there. Dispatch a real `input` event
   on the editor element (`el.dispatchEvent(new Event('input', {bubbles:true}))`) to wake up the
   framework's state; if the button is still disabled, dispatching an `InputEvent` with a non-empty
   `data` payload is a further nudge. Target the submit control by a stable data-attribute/testid
   rather than by matching visible button text — toolbars in these editors are crowded with other
   buttons that also contain the same word (e.g. multiple things labeled "Reply").

When finding "which post is a valid reply target" in a nested comment tree, a reliable rule is:
locate the tightest DOM element containing that post's unique text, climb to its structural
wrapper, and treat it as a leaf (a valid last-in-thread target) only if that wrapper contains
exactly one reply-button — i.e., nothing has been posted underneath it yet.

---

## File upload via a menu-gated file input

A common trap: a page's "Upload" / "+ Add files" button does not directly expose a native
`<input type="file">` — instead it first opens a small menu (e.g. "This device" vs. some cloud
storage option), and the actual file input element is only added to the DOM **after** you pick the
local-device option. Before that click, the input genuinely does not exist yet, so any attempt to
set files on it, inspect the DOM for it, or drive an OS file-picker will all fail — not because the
technique is wrong, but because the target element hasn't been created.

**The fix:** click the upload button, then click the specific "local device" menu item, then look
for the newly-created file input (it's often visually hidden — small/opacity-0/`sr-only` class —
but still present and addressable in the DOM) and set its value directly rather than trying to
drive a native OS file dialog. This avoids needing any OS-level automation for what looks like a
simple upload button.

---

## Academic/database search: keep queries broad

Many academic and library-style database search engines **AND every word together** in a query box
— they don't do fuzzy/loose matching by default. A long, over-specific multi-concept query (e.g.
five or six specific terms strung into one phrase) can return **zero results**, while a shorter,
broader version of the same query (three to five core concept words) can return hundreds.

**Rule of thumb:** search with 3–5 core concept words, get a healthy result set, then narrow using
the search interface's own filters (peer-reviewed / date range / source type / full-text-available)
rather than by piling more words into the query box. If a search returns zero or very few results,
the fix is almost always to **drop words** (broaden), not add more.

---

## Field notes synced from the in-house stack (2026-10)

### Anti-detection: blend in, don't go invisible

The goal is to be indistinguishable from a real person doing normal browsing — not maximally
masked. Scrubbing every signal is itself an anomaly: genuine human browsers have entropy, history,
quirks, a real fingerprint. Mask only the specific tells that separate automation from a human
(driver/automation artifacts, missing organic-arrival context, suspiciously uniform timing) and
otherwise prefer authentic state (a real persistent profile, real cookies from real use, a real
hardware fingerprint) over synthetic "clean" scrubbing. Don't try to make two different automated
browsers/machines emit identical fingerprints to each other — match what a real browser emits on
each platform instead; parity should be with real humans, not with your other instances.

### Google-style "this browser may not be secure" sign-in wall

This wall can be triggered by the live automation driver being actively attached while a human
types their password, even on an otherwise completely normal, real browser profile — it is not
primarily about launch flags or which binary is used. The resolve-and-retry shape that works:
release the automation lock on the profile, spawn a plain, un-instrumented browser on that exact
same profile directory, let the human sign in by hand in that un-driven window, then reattach the
automation driver and reuse the session it produced rather than re-driving the login
(`resolve_security_wall_login` implements this handoff). Two gotchas on the handoff itself:
- If the handoff browser encrypts the new login cookies with a different keychain/credential-store
  mode than the automated driver normally uses to reopen that profile, the driver won't be able to
  decrypt them and will silently purge them on reopen — launch the handoff browser with the exact
  same cookie-store flags the driver uses.
- If you wait on the handoff browser's process to exit (e.g. after the human closes it) by polling
  "is this PID still alive," a zombie/defunct process can still answer "alive," hanging the wait
  forever. Reap via the process handle's own wait/poll call, not a bare PID-liveness check.

### Stale session-lease markers look like "logged out" but aren't

A profile-pool setup that marks each profile directory as "in use" via an on-disk lease file
(keyed by the PID of the server that claimed it) can go stale: if that owning server process was
orphaned (left running after its parent session ended) without ever releasing the lease, the lease
file still names a PID — and if something else happens to reuse that PID, naive liveness checks can
even read it as "still alive." The pool then skips the rich, cookie-full profile as unavailable and
falls back to an emptier one, which looks exactly like lost cookies even though nothing was lost.
Diagnose by checking which profile directory a live browser process is actually using versus which
profile each lease file claims, and whether the PID in a given lease is a real, currently-running
process. A stale lease is fixed by clearing it and relaunching onto the correct profile — `.ej_lease`
is the marker file to look for, and `clear_cookies` / `switch_session` / a lightweight
`reconnect_browser` are the right tools, in that order of how disruptive they are. Note: a
"switch active session/profile" call can report success while an underlying selection layer
silently overrides the choice and launches a different profile anyway — verify which profile is
actually live afterward rather than trusting the call's return value.

### Cookie-export tooling can leak live session values

A cookie-export tool may return every cookie's actual VALUE in its result — not just metadata —
so calling it unfiltered dumps live session tokens (email, other logged-in services) straight into
the visible output/transcript. If the tool accepts a filter (e.g. by domain), pass a filter that
matches nothing to get the on-disk snapshot side effect without any values coming back in the
result. Always restrict the resulting snapshot file to owner-only permissions after writing it, and
again after any later rewrite of the same file. Treat such a JSON snapshot as a convenience copy,
not the authoritative backup — a snapshot has been observed holding only a fraction of the cookies
the browser's own on-disk cookie store had; for anything that must be preserved reliably, back up
the browser's real (encrypted) cookie database file instead.

### Fingerprint-patch scripts injected at page-init time don't reach the real page

If the automation layer supports an "init script" mechanism for overriding `window`/`navigator`
properties before page scripts run, treat it as unreliable for stealth purposes: such overrides can
be silently neutralized by an isolated execution context and never actually reach the page's main
world, even though nothing errors and the call appears to succeed. The only mechanism that reliably
reaches the main world is evaluating JS directly against the live page after each navigation — but
doing that to fake a property creates a real, non-native getter, which is itself a detectable "lie"
to fingerprint/lie-detector scripts. For a minor/cosmetic fingerprint tell, it is often a better
trade to leave the native value alone than to fake it.

### A silent fallback to a bundled/test browser build defeats stealth entirely

If browser-launch code requests a specific real, installed browser (e.g. by channel/name) and that
resolution can fail, check whether the failure path silently falls back to a bundled or "for
testing" browser binary with only a quiet log line to mark it. A test/bundled build is exactly what
detection walls are built to catch, and this single silent fallback can outweigh every other
stealth measure combined. Make any such fallback loud and visible (not log-only), and prefer
pinning the real browser's actual installed executable path directly over relying on channel-name
resolution that can miss silently on an unfamiliar machine.

### Don't mute audio output on an automation browser used for live calls

If the same automated browser might ever be used for a live video/voice call (an interview, a
meeting) and not only for scraping/form-filling, never disable audio output on it — a flag meant to
quiet background noise during unattended runs also silences the human's ability to hear a live
call. Muting audio has no stealth benefit (a real browser isn't muted by default), so there's no
tradeoff in simply leaving it enabled.

### Getting a real (non-fake) camera device to appear

Three separate things are all required, and missing any one of them silently denies the camera
rather than erroring clearly: (1) launch the real, officially signed browser build rather than an
unsigned/bundled one — OS-level privacy controls on some platforms silently deny camera access to
unsigned binaries even when the page-level permission is granted; (2) auto-grant the camera/
microphone context permissions at the automation-context level so the page's own permission prompt
never has to be clicked through; (3) a one-time OS-level privacy grant for that specific browser
app, done once in the OS settings, persists across future launches. Camera devices generally also
only enumerate in headed (visible-window) mode — headless launches won't surface a hardware camera
at all. Separately: configure downloads to land in a real, persistent folder rather than an
automation framework's default temp directory, which gets wiped when the browser context closes —
otherwise a "downloaded" file silently disappears.

### Don't run the automated browser as a long-lived background daemon

Keep the automated browser ephemeral — one process per task/run — rather than a persistent daemon
that stays alive independent of the controlling app. A daemon that outlives its parent can leave an
orphaned browser process holding file locks (especially on Windows), which then blocks the
controlling app from being updated or reinstalled, and risks a startup collision the next time a
browser tries to launch on the same profile. Preserve login continuity across runs through the
profile directory and a cookie snapshot/export, not through a process that's kept running forever.

### A frozen/packaged process spawning its own executable as a subprocess can hang

If your own process has been bundled into a single packaged executable (e.g. via a Python freezer)
and it needs to spawn a helper subprocess — including spawning another copy of itself — the child
can inherit the packaging bootloader's environment variables and any inherited stdio pipe handles,
and hang indefinitely at startup, especially on Windows, even though the exact same command run from
an ordinary (non-frozen) process finishes in a couple of seconds. Before spawning such a subprocess,
strip the bootloader-specific environment variables, set any "reset environment" flag the freezer
tool provides, detach stdin, and send stdout/stderr to real files rather than pipes; add a timeout
with a tree-kill (not just killing the direct child) so a wedged subprocess can't hang the whole
run. Where the work is pure first-party code, prefer running it in-process over spawning a
subprocess at all.

### A text-fill tool may append instead of replace

Don't assume a "fill this field" tool clears the field's existing content first — some only type
new text into whatever is already there, which doubles up content when you retry a fill after a
failed submit (or re-fill a field for any other reason). Before refilling a field that might already
hold a value, explicitly clear it first (select-all + delete, or set the value empty) rather than
typing directly into it again.

### A dropdown "autocomplete" fill can silently fail to commit a selection

Typing into a custom dropdown/combobox and trusting the widget's own suggestion list to auto-select
an option is unreliable: the call can report success while the underlying field value stays empty,
which only surfaces later as a "this field is required" error on submit. Don't trust a boolean
success flag from this kind of fill — check the actual resulting value or the widget's visible
selected-option display. If it's empty, explicitly click the matching option in the opened list
instead of relying on autocomplete to commit it for you.

### Mouse and scroll motion must stay human-irregular

Synthetic mouse movement that moves in smooth, direct, constant-speed paths (e.g. a bare straight-
line or simple-curve move-to-target) reads as mechanical and gets flagged. Real human motion
wanders toward a wrong spot sometimes, orbits near the target before clicking, overshoots and
corrects back, pauses mid-movement, and varies speed (fast flicks, slow crawls, micro-stalls) —
model movement on that, not a clean geometric curve. The same applies to scrolling: once a scroll
behavior has been confirmed to look human by direct observation, trust it as-is rather than trying
to "improve" it with extra synthetic jitter or a direct scroll-position jump — those are more likely
to introduce a tell than remove one.

### Don't close the browser between sequential tasks in one session

If a session is working through multiple sequential tasks against the same kinds of sites (e.g.
several similar form submissions in a row), don't close the browser after finishing one just because
that one is done — closing it resets cookies/fingerprint state and forces a fresh login on every
site for the next task. Leave the session open and ready for the next task; only close it when
explicitly told the whole session is finished.

### A hard-kill-and-respawn lifecycle between steps can race a cookie flush

If a longer task is implemented as a loop that kills and fully respawns the browser process between
each step/round, a hard kill (rather than a graceful close) can race an in-flight cookie write — a
session cookie that was just set moments earlier (e.g. finishing a login right before the step
ended) may not have flushed to the on-disk cookie store yet, so the respawned browser comes up
looking logged out even though nothing was actually lost, just mistimed. Prefer keeping one browser
alive across the steps of a single task (clearing only higher-level conversational state between
steps) over a hard kill-and-respawn each step; if the process must be killed, do a graceful
close/flush first. At the end of each step, close out any extra tabs so the browser is in a known,
predictable state for the next step.
