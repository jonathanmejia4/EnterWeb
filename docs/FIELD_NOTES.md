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
