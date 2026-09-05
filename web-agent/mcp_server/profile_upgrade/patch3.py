"""Round-3 patch (2026-09-03 evening): detect + relay Chrome-UI-layer dialogs (the enterprise "Sign in to Chrome? /
Your organization will manage this profile" notice etc.) that the Playwright driver cannot see. Exact-anchor
replacements; every anchor must occur exactly once. Usage: python3 patch3.py <web-agent root>"""
import sys, os
root = sys.argv[1]
def patch(path, pairs):
    src = open(path, encoding="utf-8").read()
    for old, new in pairs:
        n = src.count(old)
        assert n == 1, f"{path}: anchor count {n} != 1 for:\n{old[:160]}"
        src = src.replace(old, new)
    open(path, "w", encoding="utf-8").write(src)
    print("patched", path, len(pairs), "edits")
POOL = os.path.join(root, "anti_detection", "browser_pool.py")
SERVER = os.path.join(root, "mcp_server", "stealth_browser.py")

POOL_ADD = r'''

# ── Chrome-UI-layer dialogs (2026-09-03 round 3) ──────────────────────────────
# Chrome's own WebUI dialogs — "Sign in to Chrome? Set up a work profile", the managed-account
# "Your organization will manage this profile" notice, sync confirmation, profile customization… —
# are NOT pages of the Playwright context (the driver never sees them, screenshots miss them), but
# they ARE page targets on the loopback DevTools port. list_cdp_targets + classify_chrome_dialogs
# find them with one local HTTP call; read_chrome_dialogs / click_chrome_dialog_button use a
# short-lived second Playwright client over CDP (the technique of profile_upgrade/click_dialog.py).
CHROME_DIALOG_URLS = (
    "chrome://managed-user-profile-notice/",
    "chrome://enterprise-profile-welcome/",
    "chrome://signin-dice-web-intercept.top-chrome/",
    "chrome://sync-confirmation/",
    "chrome://signin-email-confirmation/",
    "chrome://signin-reauth/",
    "chrome://profile-customization/",
    "chrome://intro/",
    "chrome://history-sync-optin/",
    "chrome://search-engine-choice/",
    "chrome://privacy-sandbox-dialog/",
    "chrome://profile-picker/",
)
# chrome:// pages that are ordinary tabs, never dialogs.
CHROME_TAB_WEBUI = frozenset((
    "newtab", "new-tab-page", "new-tab-page-third-party", "settings", "extensions", "history", "downloads",
    "bookmarks", "version", "about", "flags", "chrome-urls", "whats-new", "welcome", "policy", "management",
    "password-manager", "blank", "inspect", "crashes", "gpu", "media-engagement", "site-engagement",
))
# Buttons that end the web session for a managed account (the notice's "Use Chrome Without an Account").
DESTRUCTIVE_DIALOG_BUTTONS = ("cancel-button",)
DESTRUCTIVE_DIALOG_TEXT = ("without an account", "sign out", "remove", "delete", "don't sign in", "no thanks")


def list_cdp_targets(port: int, timeout: float = 3.0) -> list:
    """GET /json/list on the loopback DevTools port: plain HTTP, no Playwright, no effect on the driver."""
    import urllib.request
    with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/json/list", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def classify_chrome_dialogs(targets: list, open_tab_urls=()) -> list:
    """The page targets that are Chrome-UI dialogs: a known dialog WebUI (always), or any other chrome://
    page that is neither an ordinary tab WebUI nor a tab the driver already owns.
    Returns [{url, title, target_id, kind, known}]."""
    tabs = {u for u in (open_tab_urls or ()) if u}
    out = []
    for t in targets or []:
        if (t.get("type") or "") != "page":
            continue
        url = t.get("url") or ""
        if not url.startswith("chrome://"):
            continue
        base = url[len("chrome://"):].split("/")[0].split("?")[0].split("#")[0]
        known = any(url.startswith(k) for k in CHROME_DIALOG_URLS)
        if not known and (base in CHROME_TAB_WEBUI or url in tabs):
            continue
        out.append({"url": url, "title": t.get("title") or "", "target_id": t.get("id"), "kind": base, "known": known})
    return out


_DIALOG_READ_JS = r"""() => {
  const out = {title: document.title || '', text: '', buttons: []};
  const seen = new Set(); const texts = [];
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      const t = (el.tagName || '').toLowerCase();
      if (t === 'cr-button' || t === 'button' || t === 'cr-checkbox' || t === 'cr-radio-button') {
        out.buttons.push({tag: t, id: el.id || '', text: norm(el.innerText || el.textContent).slice(0, 80),
                          disabled: !!el.disabled, checked: (el.checked === undefined ? null : !!el.checked)});
      }
      if (t !== 'script' && t !== 'style' && t !== 'template') {
        // direct text nodes only: catches "Sign in to Chrome?" even when the element also has children
        const x = norm(Array.from(el.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent).join(' '));
        if (x && x.length < 300 && !seen.has(x)) { seen.add(x); texts.push(x); }
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  out.text = texts.join(' | ').slice(0, 1500);
  return out;
}"""

_DIALOG_CLICK_JS = r"""(arg) => {
  const want = (arg.button || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  let hit = null;
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      const t = (el.tagName || '').toLowerCase();
      if (!hit && (t === 'cr-button' || t === 'button')) {
        const id = (el.id || '').toLowerCase(); const tx = norm(el.innerText || el.textContent).toLowerCase();
        if (id === want || tx === want || (want.length >= 6 && tx.includes(want))) hit = el;
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  if (!hit) return {found: false};
  const info = {found: true, id: hit.id || '', text: norm(hit.innerText || hit.textContent).slice(0, 80), disabled: !!hit.disabled};
  if (arg.dry || hit.disabled) return Object.assign(info, {clicked: false});
  hit.click();
  return Object.assign(info, {clicked: true});
}"""


async def _with_cdp_dialog_pages(port: int, fn, timeout: float = 10.0):
    """Run fn(pages) against the chrome:// pages of a short-lived second Playwright client connected over
    CDP, then disconnect (never closes Chrome). Bounded; raises on timeout/connect failure."""
    from anti_detection.browser_compat import async_playwright

    async def _run():
        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{int(port)}")
            try:
                pages = [pg for ctx in browser.contexts for pg in ctx.pages if (pg.url or "").startswith("chrome://")]
                return await fn(pages)
            finally:
                try:
                    await browser.close()      # connect_over_cdp: disconnects only
                except Exception:
                    pass
        finally:
            try:
                await pw.stop()
            except Exception:
                pass
    return await asyncio.wait_for(_run(), timeout)


async def read_chrome_dialogs(port: int, urls=None, timeout: float = 10.0) -> list:
    """[{url, title, text, buttons:[{tag,id,text,disabled,checked}]}] for every Chrome-UI dialog page
    (or only those whose url is in `urls`). Read-only."""
    want = set(urls or ())

    async def _fn(pages):
        out = []
        for pg in pages:
            if want and pg.url not in want:
                continue
            try:
                info = await asyncio.wait_for(pg.evaluate(_DIALOG_READ_JS), 5)
            except Exception as e:
                info = {"title": "", "text": "", "buttons": [], "error": str(e)[:200]}
            info["url"] = pg.url
            out.append(info)
        return out
    return await _with_cdp_dialog_pages(port, _fn, timeout)


async def click_chrome_dialog_button(port: int, button: str, url: Optional[str] = None,
                                     force: bool = False, timeout: float = 10.0) -> dict:
    """Click a button of a Chrome-UI dialog by element id ("proceed-button") or visible text
    ("Continue as <NAME>"). Refuses buttons that end a managed account's web session (id in
    DESTRUCTIVE_DIALOG_BUTTONS or text in DESTRUCTIVE_DIALOG_TEXT) unless force=True.
    Returns {clicked, found, url, id, text, disabled, refused?, reason?}."""
    async def _fn(pages):
        cands = [pg for pg in pages if (not url or pg.url == url)]
        if not cands:
            return {"clicked": False, "found": False, "reason": "no Chrome-UI dialog page" + (f" at {url}" if url else "")}
        last = {"clicked": False, "found": False}
        for pg in cands:
            dry = await asyncio.wait_for(pg.evaluate(_DIALOG_CLICK_JS, {"button": button, "dry": True}), 5)
            if not dry.get("found"):
                last = {"clicked": False, "found": False, "url": pg.url, "reason": f"no button matching {button!r}"}
                continue
            bid = (dry.get("id") or "").lower(); btx = (dry.get("text") or "").lower()
            if not force and (bid in DESTRUCTIVE_DIALOG_BUTTONS or any(k in btx for k in DESTRUCTIVE_DIALOG_TEXT)):
                return {"clicked": False, "found": True, "refused": True, "url": pg.url, "id": dry.get("id"),
                        "text": dry.get("text"),
                        "reason": "this button ends the web session for a managed account (signs it out); "
                                  "pass force=True only if the user explicitly asked for it"}
            if dry.get("disabled"):
                return {"clicked": False, "found": True, "url": pg.url, "id": dry.get("id"), "text": dry.get("text"),
                        "disabled": True, "reason": "button is disabled"}
            res = await asyncio.wait_for(pg.evaluate(_DIALOG_CLICK_JS, {"button": button, "dry": False}), 5)
            res["url"] = pg.url
            return res
        return last
    return await _with_cdp_dialog_pages(port, _fn, timeout)
'''

pool_pairs = [(
'''    except Exception as e:
        logger.debug("BrowserPool: write_named_cookie_json skipped (%s)", e)
        return None
''',
'''    except Exception as e:
        logger.debug("BrowserPool: write_named_cookie_json skipped (%s)", e)
        return None
''' + POOL_ADD)]

SERVER_HELPERS = r'''
async def _chrome_dialog_notice() -> "dict | None":
    """Cheap check (one local HTTP call, ≤2 s, never raises) for Chrome-UI-layer dialogs — the driver cannot
    see them, so everyday tools relay them here. STEALTH_DIALOG_NOTICE=0 disables. Returns
    {count, dialogs:[{url,title,kind,known}], hint} or None when there are none."""
    try:
        from anti_detection import browser_pool as bp
        if not bp._env_flag("STEALTH_DIALOG_NOTICE"):
            return None
        port = getattr(_pool, "_debug_port", None) if _pool else None
        if not port:
            return None
        loop = asyncio.get_running_loop()
        targets = await asyncio.wait_for(loop.run_in_executor(None, lambda: bp.list_cdp_targets(port, 1.5)), 2.5)
        open_urls = [p.url for p in (_context.pages if _context else [])]
        dialogs = bp.classify_chrome_dialogs(targets, open_urls)
        if not dialogs:
            return None
        return {
            "count": len(dialogs),
            "dialogs": [{k: d.get(k) for k in ("url", "title", "kind", "known")} for d in dialogs],
            "hint": "Chrome-level dialog on top of the page (not in the DOM, not in screenshots). "
                    "chrome_dialogs() reads its text + buttons; chrome_dialog_click(button) acts on it. "
                    "For the managed-account notice NEVER choose 'Use Chrome Without an Account' — it signs "
                    "the web session out. Tell the user what it says before acting.",
        }
    except Exception as e:
        logger.debug("_chrome_dialog_notice skipped: %s", e)
        return None


@mcp.tool()
async def chrome_dialogs(read: bool = True) -> dict:
    """Detect Chrome's OWN dialogs — the ones drawn on Chrome's UI layer above the page ("Sign in to Chrome?
    Set up a work profile", "Your organization will manage this profile", sync confirmation, profile
    customization…). The page driver, DOM snapshots and screenshots cannot see them; this reads them through
    the loopback debug port. read=True also returns each dialog's text and buttons.

    Returns: {port, count, dialogs:[{url, title, kind, known, text?, buttons?:[{tag,id,text,disabled,checked}]}],
              hint | error}
    """
    from anti_detection import browser_pool as bp
    port = getattr(_pool, "_debug_port", None) if _pool else None
    if not port:
        return {"count": 0, "dialogs": [], "error": "no debug port for the live browser (not launched by this "
                                                     "stack with STEALTH_DEBUG_PORT=1, or no browser yet)"}
    try:
        loop = asyncio.get_running_loop()
        targets = await asyncio.wait_for(loop.run_in_executor(None, lambda: bp.list_cdp_targets(port, 2.0)), 3)
    except Exception as e:
        return {"port": port, "count": 0, "dialogs": [], "error": f"debug port did not answer: {e}"[:300]}
    open_urls = [p.url for p in (_context.pages if _context else [])]
    dialogs = bp.classify_chrome_dialogs(targets, open_urls)
    if read and dialogs:
        try:
            details = await bp.read_chrome_dialogs(port, [d["url"] for d in dialogs])
            by_url = {d["url"]: d for d in details}
            for d in dialogs:
                info = by_url.get(d["url"])
                if info:
                    d["title"] = info.get("title") or d.get("title")
                    d["text"] = info.get("text", "")
                    d["buttons"] = info.get("buttons", [])
                    if info.get("error"):
                        d["read_error"] = info["error"]
        except Exception as e:
            for d in dialogs:
                d["read_error"] = str(e)[:200]
    return {
        "port": port, "count": len(dialogs), "dialogs": dialogs,
        "hint": ("Chrome-level dialog(s) above the page. chrome_dialog_click(button) presses one by id or text. "
                 "Managed-account notice: NEVER 'Use Chrome Without an Account' (signs the web session out); "
                 "'Continue as …' → 'Continue to work in this profile' → 'Confirm' moves the account into a "
                 "sub-profile and the driver loses the window — attach_profile(name) relaunches on it. "
                 "Export cookies first.") if dialogs else "no Chrome-level dialogs",
    }


@mcp.tool()
async def chrome_dialog_click(button: str, url: str = None, force: bool = False) -> dict:
    """Press a button on a Chrome-UI dialog found by chrome_dialogs(), by element id ("proceed-button") or
    visible text ("Continue as <NAME>"). Refuses buttons that end a managed account's web session
    (e.g. "Use Chrome Without an Account") unless force=True — pass that only on the user's explicit word.
    Read the dialog with chrome_dialogs() first and tell the user what it says.

    Returns: {clicked, found, url, id, text, disabled?, refused?, reason?, dialogs_after}
    """
    from anti_detection import browser_pool as bp
    port = getattr(_pool, "_debug_port", None) if _pool else None
    if not port:
        return {"clicked": False, "found": False, "error": "no debug port for the live browser"}
    try:
        res = await bp.click_chrome_dialog_button(port, button, url=url, force=bool(force))
    except Exception as e:
        return {"clicked": False, "found": False, "error": str(e)[:300]}
    await asyncio.sleep(0.8)
    after = await _chrome_dialog_notice()
    res["dialogs_after"] = (after or {}).get("dialogs", [])
    if res.get("clicked"):
        res["note"] = ("if this was the managed-account notice, expect the account to move into a sub-profile "
                       "and the driver to lose the window: cookie_export now if possible, then "
                       "attach_profile(<name>) relaunches on the sub-profile.")
    return res


'''

server_pairs = [
# helpers + tools, placed right before list_profiles
(
'''@mcp.tool()
async def list_profiles() -> dict:
''',
SERVER_HELPERS + '''@mcp.tool()
async def list_profiles() -> dict:
'''),
# list_tabs relays dialogs
(
'''    return {"tabs": result, "current_index": current_index, "count": len(result)}
''',
'''    out = {"tabs": result, "current_index": current_index, "count": len(result)}
    notice = await _chrome_dialog_notice()
    if notice:
        out["chrome_dialogs"] = notice
    return out
'''),
# stealth_navigate relays dialogs
(
'''    Returns: {url, title, page_type, input_count, button_count}"""
    await _ensure_session(url)
    snap = await _pa.snapshot()
    return {
        "url": snap.url,
        "title": snap.title,
        "page_type": snap.page_type,
        "input_count": len(snap.inputs),
        "button_count": len(snap.buttons),
    }
''',
'''    Returns: {url, title, page_type, input_count, button_count, chrome_dialogs?}"""
    await _ensure_session(url)
    snap = await _pa.snapshot()
    out = {
        "url": snap.url,
        "title": snap.title,
        "page_type": snap.page_type,
        "input_count": len(snap.inputs),
        "button_count": len(snap.buttons),
    }
    notice = await _chrome_dialog_notice()
    if notice:
        out["chrome_dialogs"] = notice
    return out
'''),
# snapshot_page relays dialogs
(
'''            "places Read on a screenshot is explicitly allowed)."
        )
    return response
''',
'''            "places Read on a screenshot is explicitly allowed)."
        )
    notice = await _chrome_dialog_notice()
    if notice:
        response["chrome_dialogs"] = notice
    return response
'''),
]
patch(POOL, pool_pairs); patch(SERVER, server_pairs)
import py_compile
py_compile.compile(POOL, doraise=True); py_compile.compile(SERVER, doraise=True); print("compile OK")
