# Halo LMS — Site-Specific Automation Notes (halo.gcu.edu)

Concrete, verbatim mechanics for automating the Halo LMS platform with the stealth browser. These
are selector/testid-level notes for THIS platform specifically (as opposed to `FIELD_NOTES.md`,
which is platform-agnostic). Keep the never-sign-in rule in force everywhere below: any login page
means stop and wait for the student to sign in themselves.

---

## Gradebook feedback reading (SPA quirk)

The Gradebook (sidebar `library_books` icon) lists every gradable item. Clicking a graded item's
status button opens its feedback at the hash route:

```
.../student/gradebook#grading-feedback/<ASSESSMENT_ID>
```

The status button's `data-testid` **is** the assessment id. The written comment, the score, and
(for participation-style items) a day-by-day "Participation Overview" table all render at that
route.

**SPA quirk:** navigating directly to that hash URL does **not** re-render the feedback panel. You
must be on the gradebook list view and **click** the status button itself (or `go_back()` to the
list between items and click the next one). Read feedback per-item this way, one click at a time.

---

## Topic page status tells

Each Topic/course-unit page (left sidebar → `T1`, `T2`, … `Tn`; URL `.../course-units/<id>`) lists
every gradable item under "Assessments" with its due date and action buttons.

- **Done / turned in →** a **green checkmark** next to the item title, and the buttons read
  **"Review Submission"** + **"View Feedback"** (discussion-type items also still show "Go to
  Discussion"). The checkmark always means it has been submitted.
- **Not done →** **no checkmark**; buttons read only **"Submit DQ Response"** (discussion-question
  items), **"Submit Assignment"** (dropbox-type items), or just **"Go to Discussion."** A red
  **"Overdue"** badge means it is past due and still owed.

Verify by screenshot when unsure — DOM text-scraping for the checkmark can over-match if you climb
too many parent levels (you'll grab the whole list instead of one row). The Topic page is the best
single place to see a whole period's status at a glance.

---

## Dropbox submission flow (exact testids)

Flow for a file-based ("dropbox") assignment:

1. Topic page → the item's **"Submit Assignment"** button
   (`data-testid="dashboard_calendar_submit_assignment"`).
2. Left sidebar → **"My Submission"**
   (`data-testid="sidebar_sub_nav_button=My Submission"`; the Description/Rubric tabs next to it
   are info-only).
3. **"+ Upload Files"** opens a **dropdown menu** (a local-device option plus a cloud-storage
   option) — it does **not** directly expose a file input.
4. Click the local-device option: `li#guide_anchor_common_myComputerButton`. **Only after this
   click** does the actual file input appear in the DOM: `input[data-testid="upload_assignment"]`,
   class `sr-only` (visually hidden), accepts `.docx`.
5. Set the file on that input directly:
   `upload_file(selector='input[data-testid="upload_assignment"]', file_path=...)`
   (a `set_input_files`-style call — no OS dialog needed).

   ⚠️ Before step 4, the input does not exist (not just closed/hidden — genuinely absent), so any
   upload attempt, DOM inspection for it, drag-drop, or OS-file-dialog automation will all fail.
   The local-device menu click is the required step, not an optional shortcut.

6. The file then appears under **"Working Files (1)"** with a "Send For Report" link — skip it,
   the platform's plagiarism-check tool runs automatically on submit.
7. Click **"Review & Submit"** (`data-testid="submit_assigment"`) — note the testid's own typo,
   it is spelled `assigment`, not `assignment`.
8. Confirm **"Submit Assignment"** in the resulting modal (`data-testid="action_button"`).
9. Success state: **"Submitted Files — Submitted on <date>"**, the file row reads **"LopesWrite
   Report in Progress"** (the plagiarism-check tool's name on this platform), and the "Working
   Files" table resets to `(0)` — that reset is the normal post-submit view, not a failure. A
   **"Reassignment Request"** link appears if the wrong file was sent and needs replacing.
10. Return to the Topic page and confirm the green checkmark now shows.

---

## DQ editor (rich-text, TipTap/ProseMirror)

Discussion-question ("DQ") items use a rich-text editor that is **not** a plain `<input>`/
`<textarea>`:

- The editor shows a File/Edit/Insert/Format/Table/Help menu bar and a "Press Alt+0 for help"
  hint — this **looks like** a classic TinyMCE editor but **is not one**. Confirm what it actually
  is with `document.querySelectorAll('div.tiptap.ProseMirror')` — it is a TipTap/ProseMirror
  `contenteditable` div underneath. Do not reach for any TinyMCE-specific API against it.
- A generic "fill field" tool does **not** work against it (it isn't a real input).
- A synthetic clipboard-paste event (`ClipboardEvent`) **double- or triple-fires** in this editor —
  one simulated paste can land ~3 duplicate copies of the text. Never use synthetic paste here.
- **The working method:** focus the div, clear existing content (`selectNodeContents` +
  `execCommand('delete')`), then type paragraph-by-paragraph with
  `execCommand('insertText', false, paragraph)`, inserting `execCommand('insertParagraph')`
  between paragraphs. This fires the editor's pipeline exactly once, with no duplication.
- The submit button for this editor is `button[data-testid="text_editor_submit_dq"]`.

File-based ("dropbox") assignments use the separate upload flow above — the two editors/flows are
distinct and should not be confused with each other.

---

## Classmate-reply composer (inline TipTap on a discussion thread)

Clicking a specific post's reply button spawns an **inline** TipTap composer (same
`div.tiptap.ProseMirror` contenteditable, same `execCommand('insertText', ...)` typing method as
above). The reply button's selector is `button[data-testid="post_reply_button"]`.

Two reliability gotchas specific to this inline composer:

1. **Verify the recipient before typing, not by screen position.** The composer renders near the
   top of the visible panel regardless of which post's reply button you clicked, so position on
   screen is not proof of attachment. Instead, climb the live composer element's DOM ancestors up
   to the wrapping `li.MuiTreeItem-root` and confirm that the intended target's unique text
   snippet (and author name) is what wraps it. If a different post's content wraps the composer,
   discard and re-target rather than typing into it.
2. **The "Post" submit button is often `disabled` right after `execCommand` typing** — ProseMirror
   hasn't fired its own input listener yet. Wake it up by dispatching a real input event on the
   editor element:
   ```js
   el.dispatchEvent(new Event('input', {bubbles: true}))
   ```
   If it's still disabled, follow with:
   ```js
   el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: ' '}))
   ```
   Then click the now-enabled submit control. Its reliable selector is
   `button[data-testid="post_text_editor_submit"]` (rendered label "POST"; the matching cancel
   button is `post_text_editor_abort`, rendered label "DISCARD"). This is a **different** control
   from the top-level DQ editor's `text_editor_submit_dq` — do not match on visible text "Post"
   alone, since the surrounding toolbar (File/Edit/Insert buttons, other "REPLY" openers) crowds
   text-based matches; the `data-testid` is the clean target.
3. After posting, confirm success by checking the rendered attribution line reads "<student's
   display name> replied to <target name>".

**Finding a valid reply target (leaf-of-thread test):** locate the tightest DOM element containing
a post's unique text snippet, then climb to its `li.MuiTreeItem-root`. That post is a valid
"last responder" target (nothing has replied to it yet) **iff** that `<li>` contains exactly
**one** `post_reply_button` inside it. More than one such button nested inside means something has
already been posted underneath, so it is not a leaf.

---

## Editing a posted reply

An already-submitted post can be edited in place: open its **Menu options** (a per-post kebab/menu
control, `post_editor_menu_toggle`) → click the resulting **"Edit"** item
(`discussion_post_setting_items_edit_<id>`, where `<id>` is that post's id). This reopens the same
TipTap editor described above around the existing text — clear and retype it the same way, then
click **"Update"** (same `post_text_editor_submit` control as a fresh reply). The post then
displays an **"(edited)"** marker but **keeps its original server timestamp** — editing does not
change when the post is considered to have been made.

---

## "GCU Time" header — the authoritative clock

Submission pages on this platform show a **"GCU Time"** header. This is the platform's own
server-side clock (Arizona time, no daylight saving) and is the correct source of truth for
on-time-vs-late status — not the browser's own (spoofed) `Date` object, and not a timezone
calculation done from an assumed local time. Always check this header before finalizing any
time-sensitive submission.

---

## Login page behavior after a session expires

If a session on this platform has expired, navigating to it lands on `/login` — there is no
automatic redirect back into a signed-in state. The login page offers a **"Sign in with
Microsoft"** SSO button. Clicking that button is allowed (it is SSO, not entering credentials
directly) and, if the underlying Microsoft account session is still valid, it passes straight
through with no further prompt. If instead it asks for an email address, password, or a
verification code, that **is** a real sign-in wall — stop immediately and wait for the student to
log in themselves before continuing.

---

## Library portal / LopeSearch / EBSCO

**Path to the library:** `https://gcuportal.gcu.edu/` → click **"Student Access"** → lands on the
student portal dashboard (`newportal.gcu.edu/#!/dashboard`) → in **"My Apps"**, click **"Library"**
("Open Library App") → opens `https://library.gcu.edu/` in a **new tab**. That library home is the
hub for:
- **LopeSearch** — a multi-database search across everything at once (has an Advanced Search and a
  "Peer Reviewed" filter).
- **Databases** — an A–Z list (a "View All Databases" / "Select a Database…" picker); includes
  ERIC, ProQuest, an EBSCO/Academic Search Complete database, subject-specific databases, and a
  dissertations-and-theses database.
- **Journals**, subject-specific **Research Guides**, and **LopeCat** (the catalog).

**Shortcuts/notes:** once a session is authenticated, you can navigate straight to
`library.gcu.edu` without repeating the portal path. A **fresh** visit through "Student Access"
hits a login wall first — stop and wait for the student to log in, same as any other login page.
The Library app link opens in a new tab (`target="_blank"`, href `library.gcu.edu`); if a popup
gets suppressed, just navigate straight to `https://library.gcu.edu/` instead. Submitting a
LopeSearch query opens the **EBSCO Discovery Service** results in a **new tab**, on the proxy
domain `research-ebsco-com.lopes.idm.oclc.org` — switch to that tab to read results.

**Per-record permalink shape:** open a record, then take the browser's own URL and strip the
trailing `?...` query string — what remains,
`https://research-ebsco-com.lopes.idm.oclc.org/c/<ws>/search/details/<token>`, is a working
per-record permalink/locator on its own. Verify it actually resolves before citing it; never
fabricate one of these URLs.

**Broad-query rule (EBSCO ANDs every word):** LopeSearch/EBSCO's query box **ANDs every word
together** rather than doing loose/fuzzy matching. An over-specific, long query — e.g. `Vygotsky
zone of proximal development scaffolding elementary classroom` — can return **zero** results,
while a shorter, broader version of the same query — e.g. `zone of proximal development
scaffolding` — can return several hundred. Rule of thumb: search with **3–5 core concept words**
first, get a healthy result count, then narrow using the on-page filters (Peer Reviewed, date
range, source type) rather than by adding more words to the query box. If a search returns zero or
very few results, the fix is almost always to **drop** words (broaden), not add more.
