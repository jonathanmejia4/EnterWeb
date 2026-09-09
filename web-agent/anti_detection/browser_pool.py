"""
Browser Pool — Playwright Chromium instance pool for containerized deployment.

Manages a single shared browser instance with per-request context pooling to:
  - Reduce startup overhead: browser launched once, not per-request
  - Limit concurrency: asyncio.Semaphore caps parallel sessions at MAX_CONCURRENT
  - Enable auto-recovery: browser is restarted if it disconnects/crashes
  - Enforce Docker-safe flags: --no-sandbox, --disable-dev-shm-usage, --disable-gpu

Usage:
    pool = await BrowserPool.get()
    async with pool.acquire_context() as context:
        page = await context.new_page()
        await page.goto("https://example.com")
        html = await page.content()

Design:
  - Singleton — one pool per process
  - Single Chromium browser instance shared across all scrapers
  - Isolated browser context per request (closed after use)
  - MAX_CONCURRENT env-configurable (default 3)
"""

import asyncio
import json
import logging
import os
import random
import time
from contextlib import asynccontextmanager
from typing import Optional

logger = logging.getLogger(__name__)

# ── the host layer: every OS difference this module used to branch on ─────────
# `hosts` lives at web-agent/hosts. This file is imported as
# anti_detection.browser_pool with web-agent on sys.path, but also from a temp
# test copy, so put web-agent on the path defensively before importing it.
import sys as _sys
_WEB_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WEB_AGENT_DIR not in _sys.path:
    _sys.path.insert(0, _WEB_AGENT_DIR)
from hosts import resolve as _resolve_host

_host = _resolve_host()   # resolved ONCE per process; see web-agent/hosts/__init__.py

# ── the engine layer: the engine x channel matrix this module used to inline ──
# `engines` lives at web-agent/engines (same defensive sys.path insert as above).
# Every "which package launches which binary, and what do we fall back to"
# question is answered by engines.resolve(need=...) — see web-agent/engines/.
import engines as _engines

# BrowserForge: realistic browser fingerprint generation.
# Graceful fallback — all existing behaviour is preserved if the package is absent.
try:
    from browserforge.headers import HeaderGenerator

    _header_gen = HeaderGenerator(browser="chrome", os="windows", locale="en-US")
    BROWSERFORGE_AVAILABLE = True
    logger.debug("BrowserPool: BrowserForge loaded — fingerprint generation enabled")
except (ImportError, TypeError) as _bf_err:
    BROWSERFORGE_AVAILABLE = False
    logger.debug("BrowserPool: BrowserForge not available (%s) — using static User-Agent fallback", _bf_err)

# tkinter: stdlib screen-detection. Graceful fallback if tkinter isn't built
# (some headless/CI Pythons omit Tk) or if no display is attached (SSH).
try:
    import tkinter as _tk

    _TK_AVAILABLE = True
    logger.debug("BrowserPool: tkinter available — screen detection enabled")
except ImportError as _tk_err:
    _TK_AVAILABLE = False
    logger.debug("BrowserPool: tkinter not available (%s) — using static screen-size fallback", _tk_err)


def detect_screen_size() -> tuple:
    """Return (width, height) of the primary display in logical pixels.

    Uses tkinter.Tk().withdraw() — no UI flash, ~50ms, stdlib-only. Falls
    back to a conservative (1280, 800) when tkinter is unavailable or no
    display is attached (CI, headless server, SSH without $DISPLAY).
    """
    if not _TK_AVAILABLE:
        return (1280, 800)
    try:
        root = _tk.Tk()
        root.withdraw()
        w = root.winfo_screenwidth()
        h = root.winfo_screenheight()
        root.destroy()
        return (int(w), int(h))
    except Exception as exc:
        logger.debug("BrowserPool: screen detection failed (%s) — using static fallback", exc)
        return (1280, 800)


# Cached at module load — one detect call per process, not per-context.
_SCREEN_W, _SCREEN_H = detect_screen_size()
logger.debug("BrowserPool: detected screen size = %dx%d", _SCREEN_W, _SCREEN_H)

# Maximum parallel Playwright contexts (browser sessions)
# Higher value = more concurrency but more RAM/CPU per dyno
MAX_CONCURRENT = int(os.getenv("PLAYWRIGHT_MAX_CONCURRENT", "3"))

# Set BROWSER_VISIBLE=1 to watch the browser in action (non-headless mode)
HEADLESS = os.getenv("BROWSER_VISIBLE", "0") != "1"

# Container detection. Railway/Docker need --no-sandbox/--disable-gpu and a
# spoofed (BrowserForge) UA; a local headed Mac does NOT — those flags kill
# WebGL and the foreign UA contradicts the real navigator.platform, both of
# which bot-detectors flag. Gate the container-only behavior on this.
_IS_CONTAINER = (
    os.path.exists("/.dockerenv")
    or bool(os.getenv("RAILWAY_ENVIRONMENT"))
    or os.getenv("IS_DOCKER") == "1"
)
# Local + real Chrome channel => present Chrome's own fully self-consistent
# fingerprint instead of a spoof. Most undetectable state: nothing is faked.
_REAL_CHROME_LOCAL = (not _IS_CONTAINER) and bool(
    os.getenv("BROWSER_CHANNEL", "chrome").strip()
)

# --- Persistent on-disk profile (default-on) ---------------------------------
# When enabled, the interactive / MCP flow (create_persistent_context) launches
# against a STABLE on-disk Chrome profile via launch_persistent_context() so
# cookies + localStorage + IndexedDB + the open-tab session are written
# continuously by Chrome. After any crash/restart, relaunching the same profile
# restores logins + tabs natively (like reopening real Chrome).
#
# Disabled in containers (ephemeral filesystems, no persistence benefit) and
# can be force-disabled with STEALTH_PERSISTENT=0 for rollback.
STEALTH_PERSISTENT = (
    (not _IS_CONTAINER)
    and os.getenv("STEALTH_PERSISTENT", "1").strip() not in ("0", "false", "False", "")
)
# Repo-relative default; each logical instance (interactive vs. loop) overrides
# STEALTH_PROFILE_DIR to its own dir so they coexist without colliding on the
# per-profile Chrome lock.
_DEFAULT_PROFILE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),  # job-search/
    ".session_cache", "chrome_profile",
)


def _resolve_profile_dir() -> str:
    """Absolute path to the Chrome user-data-dir for this instance.

    STEALTH_PROFILE_DIR overrides the default (the autoapply loop sets its own
    so it stays isolated from an interactive browser). Created if missing."""
    p = os.path.abspath(os.path.expanduser(
        os.getenv("STEALTH_PROFILE_DIR", "").strip() or _DEFAULT_PROFILE_DIR
    ))
    os.makedirs(p, exist_ok=True)
    return p


def _pid_alive(pid: int) -> bool:
    """True if a process with this pid is currently alive. (host: Windows needs
    psutil — os.kill(exited_pid, 0) does not raise there.)"""
    return _host.pid_alive(pid)


def _profile_lock_state(profile_dir: str) -> str:
    """Classify the Chrome profile lock for profile_dir: 'free' | 'stale' | 'live'.
    (host: POSIX reads the SingletonLock symlink, Windows the lockfile + process table.)"""
    return _host.lock_state(profile_dir)


def _clear_stale_profile_lock(profile_dir: str) -> None:
    """Remove Chrome's Singleton* lock files left by a hard crash so the next
    launch_persistent_context() doesn't fail with 'profile in use'. (host: owns
    the name list, which includes Windows' `lockfile`.)"""
    _host.clear_stale_lock(profile_dir)


# ── Persistent profile pool ───────────────────────────────────────────────────
# Auto-routed pool of persistent (stays-logged-in) Chrome profiles. The launcher
# leases the next FREE slot to whichever instance needs a browser; the Chrome
# SingletonLock acquired at launch IS the lease and releases on context close.
# Reuses _profile_lock_state / _clear_stale_profile_lock (the existing lock helpers).
def _pool_size() -> int:
    """Number of persistent slots in the pool (default 5; min 1)."""
    try:
        return max(1, int(os.getenv("STEALTH_PROFILE_POOL_SIZE", "5")))
    except ValueError:
        return 5


def _pool_root() -> str:
    """Root dir holding the extra (slot_2..N) persistent pool profiles."""
    return os.path.abspath(os.path.expanduser(
        os.getenv("STEALTH_PROFILE_POOL_DIR", "").strip()
        or os.path.join(os.path.dirname(_DEFAULT_PROFILE_DIR), "chrome_profile_pool")
    ))


def _pool_slots() -> list:
    """Ordered slot dirs. Slot 1 IS the existing default profile (so current logins
    carry over); slots 2..N are fresh persistent dirs under the pool root."""
    slots = [_DEFAULT_PROFILE_DIR]
    root = _pool_root()
    for i in range(2, _pool_size() + 1):
        slots.append(os.path.join(root, f"slot_{i}"))
    return slots


def _lease_pool_slot() -> Optional[str]:
    """Return the first FREE (or reclaimable-stale) persistent slot, creating it if
    needed; None if every slot is live-locked by another instance."""
    for slot in _pool_slots():
        try:
            os.makedirs(slot, exist_ok=True)
        except OSError:
            continue
        state = _profile_lock_state(slot)
        if state == "free":
            return slot
        if state == "stale":
            _clear_stale_profile_lock(slot)
            return slot
        # 'live' — another instance holds it; try the next slot
    return None


def _wipe_stale_fallback_profiles() -> None:
    """Remove orphaned throwaway fallback profiles (stealth_profile_fallback_*) from the
    system temp dir whose Chrome lock is no longer live. Best-effort hygiene."""
    import tempfile as _tf, glob as _glob, shutil as _shutil
    try:
        for d in _glob.glob(os.path.join(_tf.gettempdir(), "stealth_profile_fallback_*")):
            try:
                if os.path.isdir(d) and _profile_lock_state(d) != "live":
                    # A throwaway profile someone actually LOGGED INTO is data, not trash:
                    # keep it under profiles/rescued_<stamp>/ (attach_profile can adopt it).
                    if profile_cookie_count(d) >= 10:
                        # unique per source dir: two rescues in the same second must never overwrite each other
                        dst = os.path.join(profiles_root(), "rescued_" + time.strftime("%Y%m%d_%H%M%S")
                                           + "_" + os.path.basename(d.rstrip("/")).replace("stealth_profile_fallback_", ""))
                        while os.path.exists(dst):
                            dst += "x"
                        try:
                            copy_profile_dir(d, dst)
                            logger.warning("BrowserPool: rescued logged-in fallback profile %s -> %s", d, dst)
                        except Exception as e:
                            logger.warning("BrowserPool: could not rescue %s (%s); leaving it in place", d, e)
                            continue
                    _shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass
    except Exception:
        pass


# ── Named profiles / launch registry / CDP attach (2026-09-03) ────────────────
# Per-directory named profiles live under <data_dir>/profiles/<name>/ so one workspace
# can hold isolated logins ("work", "school") and switch between them. Every launch also
# gets a loopback --remote-debugging-port and is recorded in profiles/registry.json so a
# wedged driver can be recovered by re-attaching over CDP (attach_pid). Everything here is
# additive: STEALTH_DEBUG_PORT=0 and STEALTH_BLOCK_CHROME_SIGNIN=0 restore the old launch
# byte-for-byte, and with no profiles/default.json the old profile resolution runs unchanged.
# lock/handshake names come from the host (they include Windows' `lockfile`);
# the cache dirs are the same on every OS.
_PROFILE_COPY_EXCLUDES = _host.copy_lock_names() + (
                          "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache",
                          "GraphiteDawnCache", "component_crx_cache", "extensions_crx_cache")


def _env_flag(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "no", "off", "")


def _block_chrome_signin() -> bool:
    return _env_flag("STEALTH_BLOCK_CHROME_SIGNIN")


def _debug_port_enabled() -> bool:
    return _env_flag("STEALTH_DEBUG_PORT")


def profiles_root() -> str:
    """<data_dir>/profiles — the per-directory home of named profiles (created if missing)."""
    base = os.getenv("ENTERJOBS_DATA_DIR", "").strip() or os.path.dirname(_DEFAULT_PROFILE_DIR)
    p = os.path.join(os.path.abspath(os.path.expanduser(base)), "profiles")
    os.makedirs(p, exist_ok=True)
    return p


def registry_path() -> str:
    return os.path.join(profiles_root(), "registry.json")


def default_profile_path() -> str:
    return os.path.join(profiles_root(), "default.json")


def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def detect_profile_directory(user_data_dir: str) -> Optional[str]:
    """Which Chrome sub-profile inside this user-data-dir holds the account. Chrome's enterprise
    "Set up a work profile" flow moves a managed account out of Default into "Profile 1" and records
    it as last_used; relaunching on Default would come up signed out. Returns None for plain Default."""
    ls = _read_json(os.path.join(user_data_dir, "Local State"), {}) or {}
    pr = ls.get("profile", {}) or {}
    # A sub-profile Chrome retired (managed-account sign-out) is listed here and nuked on its next
    # start — never launch on it (2026-09-03 field result: "Profile 1" after the account was stripped).
    deleted = set((ls.get("profiles") or {}).get("profile_basenames_deleted") or [])
    order = [p for p in (pr.get("profiles_order") or []) if p not in deleted]
    cand = pr.get("last_used")
    if not cand or cand in deleted:
        cand = order[0] if len(order) == 1 else None
    if cand and cand != "Default" and os.path.isdir(os.path.join(user_data_dir, cand)):
        return cand
    return None


def prefs_hold_account(prefs: dict) -> bool:
    """True when a Chrome Preferences dict already carries a Google account: an AccountTrackerService
    entry (account_info), a primary-account id, or a refresh-token receipt. Such a profile is Chrome's
    to manage — the sign-in block must not be written into it (see _mark_profile_clean)."""
    if not isinstance(prefs, dict):
        return False
    if prefs.get("account_info"):
        return True
    gs = (prefs.get("google") or {}).get("services") or {}
    if any(gs.get(k) for k in ("account_id", "last_account_id", "last_gaia_id", "last_signed_in_username")):
        return True
    return bool((gs.get("signin") or {}).get("REFRESH_TOKEN_RECEIVED"))


def named_cookie_json_path(name: str) -> str:
    """profiles/<name>.cookies.json — the decrypted, durable form of a named profile's login."""
    return os.path.join(profiles_root(), f"{name}.cookies.json")


def cookies_missing_from(live: list, saved: list) -> list:
    """The saved cookies whose (domain, path, name) is absent from the live jar — the merge rule for
    re-importing profiles/<name>.cookies.json: a signed-out jar gets the whole login back, a live
    login never has a fresher (rotating) value overwritten by an older export."""
    def key(c):
        return ((c.get("domain") or "").lstrip(".").lower(), c.get("path") or "/", c.get("name"))
    have = {key(c) for c in (live or [])}
    return [c for c in (saved or []) if c.get("name") and key(c) not in have]


def write_named_cookie_json(name: str, cookies: list) -> Optional[str]:
    """Persist a named profile's cookies as profiles/<name>.cookies.json (mode 600, atomic, one .bak
    kept). Refuses to replace a richer file with a much poorer jar (fewer than half its entries): a
    cookie table Chrome razed after a bad relaunch must never clobber the durable login. Returns the
    path written, or None (refused / failed). Never raises."""
    if not name or cookies is None:
        return None
    import shutil
    path = named_cookie_json_path(name)
    try:
        if os.path.exists(path):
            old = _read_json(path, []) or []
            if len(old) >= 10 and len(cookies) < len(old) / 2:
                logger.warning("BrowserPool: keeping %s (%d cookies); live jar has only %d",
                               path, len(old), len(cookies))
                return None
            shutil.copy2(path, path + ".bak")
        # (host: owns the atomic owner-only write — the 0o600 mode bits are real
        # on POSIX and cosmetic on NTFS, which has none.)
        return _host.secure_write_json(path, cookies)
    except Exception as e:
        logger.debug("BrowserPool: write_named_cookie_json skipped (%s)", e)
        return None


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


def profile_cookie_count(profile_dir: str) -> int:
    """Rows in <sub-profile>/Cookies (Default, or the managed sub-profile Chrome moved the account to).
    Read-only (immutable URI) so a live Chrome is never disturbed. 0 = none/absent, -1 = unreadable."""
    sub = detect_profile_directory(profile_dir) or "Default"
    # (host: owns the jar candidates — modern Chrome writes <sub>/Network/Cookies
    # and the legacy <sub>/Cookies is absent on Windows — and the temp-copy read
    # a live Chrome's exclusive share mode forces there.)
    return _host.cookie_count(profile_dir, sub)


def list_named_profiles() -> list:
    """[{name, dir, cookies, lock, is_default, registry}] for every entry under profiles_root()."""
    root = profiles_root()
    reg = registry()
    default_name = read_default_profile_name()
    out = []
    for entry in sorted(os.listdir(root)):
        d = os.path.join(root, entry)
        if not os.path.isdir(d):
            continue
        real = os.path.realpath(d)
        out.append({
            "name": entry,
            "dir": real,
            "symlink_to": real if os.path.islink(d) else None,
            "cookies": profile_cookie_count(real),
            "lock": _profile_lock_state(real),
            "is_default": entry == default_name,
            "registry": reg.get(real),
        })
    return out


def resolve_named_profile(name: str) -> Optional[str]:
    """Best directory for a profile name: profiles/<name> if it exists, else the <name>_* candidate
    with the MOST cookies (ties → most recently modified). None if nothing matches."""
    root = profiles_root()
    exact = os.path.join(root, name)
    if os.path.isdir(exact):
        return os.path.realpath(exact)
    import glob as _glob
    cands = [d for d in _glob.glob(os.path.join(root, f"{name}_*")) if os.path.isdir(d)]
    if not cands:
        return None
    cands.sort(key=lambda d: (profile_cookie_count(d), os.path.getmtime(d)), reverse=True)
    return os.path.realpath(cands[0])


def read_default_profile_name() -> Optional[str]:
    return (_read_json(default_profile_path(), {}) or {}).get("name") or None


def set_default_profile_name(name: Optional[str]) -> None:
    if name:
        _write_json_atomic(default_profile_path(), {"name": name, "set_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    elif os.path.exists(default_profile_path()):
        os.remove(default_profile_path())


def copy_profile_dir(src: str, dst: str) -> None:
    """Copy a Chrome profile dir without locks/caches. dst is replaced if it exists.
    (host: owns the copy, including the tolerance for files a live Chrome holds
    open with an exclusive share mode — [WinError 32] on Windows.)"""
    _host.copy_profile_dir(src, dst, _PROFILE_COPY_EXCLUDES)


def _iter_chrome_processes():
    """Yield (pid, argv list) for Chrome/Chromium MAIN processes (no --type= renderer/helper).
    (host: owns the process table and the no-psutil fallback, which is POSIX-only
    — `ps -ax` does not exist on Windows.)"""
    yield from _host.iter_chrome_processes()


def chrome_argv_for_pid(pid: int) -> list:
    for p, argv in _iter_chrome_processes():
        if p == int(pid):
            return list(argv)
    return []


def find_chrome_pid_for_profile(profile_dir: str) -> Optional[int]:
    """pid of the Chrome main process launched on this user-data-dir, or None."""
    return _host.chrome_pid_for_profile(profile_dir)


def _argv_value(argv: list, flag: str) -> Optional[str]:
    for a in argv:
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def _free_port() -> int:
    import socket as _socket
    s = _socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def registry() -> dict:
    return _read_json(registry_path(), {}) or {}


def record_launch(profile_dir: str, port: Optional[int], name: Optional[str],
                  profile_directory: Optional[str] = None) -> dict:
    """Remember pid/port/name for a launched profile so attach_pid can find it later. Best-effort."""
    reg = registry()
    real = os.path.realpath(profile_dir)
    pid = None
    for _ in range(10):                      # Chrome's main pid appears within a moment of launch
        pid = find_chrome_pid_for_profile(real)
        if pid:
            break
        time.sleep(0.2)
    entry = {"pid": pid, "port": port, "name": name, "profile_directory": profile_directory,
             "launched_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    reg[real] = entry
    try:
        _write_json_atomic(registry_path(), reg)
    except OSError as e:
        logger.debug("BrowserPool: registry write skipped (%s)", e)
    return entry


def _mark_profile_clean(profile_dir: str, subprofile: str = "Default") -> None:
    """Rewrite the profile's Preferences so Chrome restores the prior session
    on next launch WITHOUT the 'Restore pages?' crash bubble.

    Sets profile.exit_type=Normal + exited_cleanly=true (suppress the bubble)
    and session.restore_on_startup=1 (reopen last tabs). Creates a minimal
    Preferences for a fresh profile; never raises."""
    prefs_path = os.path.join(profile_dir, subprofile, "Preferences")
    try:
        if os.path.exists(prefs_path):
            with open(prefs_path, "r", encoding="utf-8") as f:
                prefs = json.load(f)
        else:
            # Fresh profile: seed a minimal Preferences so the sign-in block below is in
            # force from the very first launch (Chrome merges what it needs on top).
            os.makedirs(os.path.dirname(prefs_path), exist_ok=True)
            prefs = {}
        # Named-profile upgrade (2026-09-03): stop Chrome's "Sign in to Chrome?" interception.
        # Web sign-in (accounts.google.com cookies) is untouched; only the browser-profile
        # sign-in/sync offer is disabled — that offer spawns a Chrome-level profile window the
        # Patchright driver cannot see and wedges the session. STEALTH_BLOCK_CHROME_SIGNIN=0 restores.
        if _block_chrome_signin():
            if prefs_hold_account(prefs):
                # 2026-09-03 field result: a profile that already holds a Google account (a web sign-in
                # Chrome captured, or a managed account moved into a sub-profile) must NOT be told
                # "sign-in disallowed" — Chrome then clears the primary account on profile init
                # (kSigninNotAllowedOnProfileInit) and, for a managed work profile, retires the whole
                # profile: cookies razed, directory scheduled for deletion, web session logged out.
                # Leave Chrome's own state alone, and remove the block if an earlier launch wrote it.
                sg = prefs.get("signin") or {}
                if sg.get("allowed") is False or sg.get("allowed_on_next_startup") is False:
                    sg.pop("allowed", None)
                    sg.pop("allowed_on_next_startup", None)
                    prefs["signin"] = sg
                    logger.info("BrowserPool: %s/%s holds an account; removed the sign-in block",
                                profile_dir, subprofile)
            else:
                prefs.setdefault("signin", {})
                prefs["signin"]["allowed"] = False
                prefs["signin"]["allowed_on_next_startup"] = False
        prefs.setdefault("profile", {})
        prefs["profile"]["exit_type"] = "Normal"
        prefs["profile"]["exited_cleanly"] = True
        prefs.setdefault("session", {})
        prefs["session"]["restore_on_startup"] = 1  # 1 = restore last session
        tmp = prefs_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
        os.replace(tmp, prefs_path)
    except (OSError, ValueError) as e:
        logger.debug("BrowserPool: _mark_profile_clean skipped (%s)", e)


def _random_viewport() -> dict:
    """Generate a screen-aware viewport that always fits on the primary display.

    Caps width at min(1920, ~92% of screen width) and height at
    min(1080, ~92% of screen height - 80px reserved for browser chrome).
    Subtracts a random 0-40px downward jitter for fingerprint variety
    (downward only — never overflows the screen).
    """
    max_w = min(1920, int(_SCREEN_W * 0.92))
    max_h = min(1080, int(_SCREEN_H * 0.92) - 80)
    return {
        "width": max(800, max_w - random.randint(0, 40)),
        "height": max(600, max_h - random.randint(0, 40)),
    }


def _device_scale_factor() -> float:
    """Return device pixel ratio (DPR) appropriate for the current OS + display.
    (host: macOS Retina = 2.0 above 1440 logical px, Windows = GetDpiForSystem()/96,
    Linux/other = 1.0. A DPR that contradicts the OS in the UA is a bot signal.)"""
    return _host.device_scale_factor(_SCREEN_W)


# Compute the launch-time viewport ONCE so the OS Chromium window size
# (--window-size launch arg) matches the per-context viewport. The chrome
# margin (+20w, +80h) reserves space for titlebar/tabs/address-bar.
_LAUNCH_VP = _random_viewport()


def _persistent_attempts(plan_channels) -> list:
    """The channels the persistent launch actually TRIES, in order.

    Normally this is the resolved plan itself (['chrome', 'bundled'] by default:
    the real binary, then the bundled one).  The one place it is not is a plan of
    exactly ['bundled'], and that is an augment-only restoration: ee5f068 ran

        try:    context = await _do_launch(_channel)
        except: context = await _do_launch(None)

    so when the preferred channel was ALREADY the bundled browser (the env var
    set to the empty string, which normalizes to 'bundled'), a transient failure
    — a profile lock held for a moment, a slow first unpack of the bundled
    binary — still got a SECOND attempt.  Collapsing the plan to one entry would
    silently drop that retry, so the single-entry plan is doubled.  A two-entry
    plan already carries two attempts and is left alone.
    """
    plan = list(plan_channels)
    return plan * 2 if len(plan) == 1 else plan


async def _launch_persistent_over_plan(engine, playwright, profile_dir, plan_channels, merged):
    """Walk _persistent_attempts(), returning the first context that comes up.

    Every failure but the last is logged and retried; the LAST one propagates,
    exactly as the old two-step try/except let its second failure propagate.
    """
    attempts = _persistent_attempts(plan_channels)
    for _i, _ch in enumerate(attempts):
        try:
            context = await engine.launch_persistent(playwright, profile_dir, _ch, **merged)
            logger.info("BrowserPool: launched PERSISTENT Chrome profile at %s (channel=%s)",
                        profile_dir, _ch)
            return context
        except Exception as e:
            if _i + 1 >= len(attempts):
                raise
            logger.warning("BrowserPool: persistent launch (channel=%s) failed (%s); "
                           "retrying %s", _ch, e, attempts[_i + 1])


# Stealth init script (Playwright add_init_script). IMPORTANT: empirically this DOES reach
# the MAIN world on this Patchright build (verified 2026-06-21 — the old `get: () => undefined`
# here was the real source of main-world navigator.webdriver===undefined, NOT the launch flag;
# this overturns the "add_init_script is neutralized" note in STEALTH_BROWSER_REFERENCE.md §6
# for navigator INSTANCE props). But defining webdriver here ran on the navigator INSTANCE,
# creating an own-property tell — Object.getOwnPropertyNames(navigator) === ['webdriver'] —
# that bot-detector.rebrowser.net flags. So webdriver is intentionally NOT set here; it is
# owned solely by MAIN_WORLD_STEALTH_JS below (a Navigator.PROTOTYPE getter injected via raw
# CDP), which leaves the instance clean. Kept as a no-op anchor for future main-world patches.
STEALTH_INIT_SCRIPT = """
    /* navigator.webdriver is handled in the main world by MAIN_WORLD_STEALTH_JS (CDP). */
"""


# Main-world stealth patch — injected via raw CDP Page.addScriptToEvaluateOnNewDocument
# with NO worldName, so (unlike add_init_script, which lands in an isolated world that real
# Chrome's main world never sees) it runs in the MAIN world that websites actually read.
# Fixes the one residual real-Chrome tell: --disable-blink-features=AutomationControlled
# makes main-world navigator.webdriver read `undefined` on Chrome 88+ (real human Chrome
# returns the boolean `false`; `undefined` is the deleted/headless pattern detectors flag,
# e.g. bot-detector.rebrowser.net). We redefine it as a Navigator.prototype getter that
# returns false, then mask Function.prototype.toString (apply-trap Proxy, puppeteer-extra
# pattern) so the getter — and toString itself — report `[native code]`, defeating
# same-realm toString lie-detection (CreepJS / brotector). Applies to every frame
# (addScriptToEvaluateOnNewDocument covers child frames). VERIFY with audit_detectability
# + bot-detector.rebrowser.net + CreepJS after any change here — if CreepJS records a new
# *hard* lie, iterate on the masking before relying on it.
MAIN_WORLD_STEALTH_JS = r"""
(() => {
  'use strict';
  try {
    const proto = Object.getPrototypeOf(navigator);
    if (!proto) return;
    // Remove any own 'webdriver' left on the navigator INSTANCE (e.g. by an init script) so
    // Object.getOwnPropertyNames(navigator) stays [] like real Chrome (rebrowser checks this).
    // The real property lives on Navigator.prototype, which we (re)define just below.
    try {
      if (Object.prototype.hasOwnProperty.call(navigator, 'webdriver')) delete navigator.webdriver;
    } catch (e) {}
    Object.defineProperty(proto, 'webdriver', {
      configurable: true,
      enumerable: true,
      get: function () { return false; },
    });
    const getter = Object.getOwnPropertyDescriptor(proto, 'webdriver').get;
    const nativeToString = Function.prototype.toString;
    const proxy = new Proxy(nativeToString, {
      apply(target, thisArg, args) {
        if (thisArg === getter) return 'function get webdriver() { [native code] }';
        if (thisArg === proxy) return nativeToString.call(nativeToString);
        return Reflect.apply(target, thisArg, args);
      },
    });
    Function.prototype.toString = proxy;
  } catch (e) {}
})();
"""


class BrowserPool:
    """
    Singleton Playwright browser pool with context lifecycle management.

    One shared Chromium browser process is reused across all SlowScraper requests.
    Each request gets its own isolated BrowserContext (like an incognito tab set)
    which is closed immediately after use.

    Docker/Railway-specific Chromium launch args (see start()):
      --no-sandbox              Required: containers lack user namespace sandboxing
      --disable-dev-shm-usage   Required: /dev/shm is typically 64MB in Docker
      --disable-gpu             No GPU available in Railway containers
      --font-render-hinting=none  Better font rendering on headless Linux
    """

    _instance: Optional["BrowserPool"] = None
    _init_lock: asyncio.Lock = asyncio.Lock()

    def __init__(self) -> None:
        self._semaphore: asyncio.Semaphore = asyncio.Semaphore(MAX_CONCURRENT)
        self._persistent_context_count: int = 0  # tracks live persistent contexts
        self._playwright = None
        # The resolved Engine, plus — for a NON-Playwright engine (Camoufox) —
        # an (engine, driver) pair for its context-manager driver. A
        # Playwright-shaped driver stays in self._playwright: stealth_browser
        # and the patch tooling null THAT attribute directly to force a fresh
        # driver on the next attach, and that must keep working. The two slots
        # are independent because a process can hold a Camoufox ephemeral
        # browser and a chromium-only persistent context at the same time.
        self._engine = None
        self._driver = None
        self._browser = None
        self._started: bool = False
        self._start_lock: asyncio.Lock = asyncio.Lock()
        self._geo_context = None
        self._launched_proxy_url: Optional[str] = None
        # Persistent on-disk profile context (interactive/MCP flow). Distinct
        # from self._browser (the ephemeral browser used by acquire_context).
        self._persistent_chrome_context = None
        self._persistent_profile_dir: Optional[str] = None
        # Named-profile upgrade: a one-shot request set by attach_profile (consumed at launch),
        # the current profile's name + loopback debug port, and the CDP client when attached.
        self._requested_profile_dir: Optional[str] = None
        self._requested_profile_name: Optional[str] = None
        self._profile_name: Optional[str] = None
        self._debug_port: Optional[int] = None
        self._profile_directory: Optional[str] = None
        self._attached_browser = None

    @classmethod
    async def get(cls) -> "BrowserPool":
        """Get (or create) the singleton BrowserPool instance."""
        if cls._instance is None:
            async with cls._init_lock:
                if cls._instance is None:
                    cls._instance = BrowserPool()
        return cls._instance

    async def start(self) -> None:
        """
        Initialize Playwright and launch the shared Chromium browser.

        This is called lazily on first use — no browser process is started until
        a scraper actually needs it.

        Docker-optimized launch flags:
          --no-sandbox                    Containers can't use the Chrome sandbox (no
                                          user namespaces in most container runtimes)
          --disable-dev-shm-usage         Chrome uses /dev/shm for shared memory; Docker
                                          defaults to 64MB which causes crashes — this
                                          flag falls back to /tmp instead
          --disable-gpu                   No GPU in Railway containers; avoids GPU init
                                          errors and log noise
          --disable-blink-features=...    Disables the AutomationControlled blink flag
                                          so target sites don't see webdriver fingerprint
          --font-render-hinting=none      Consistent font rendering on headless Linux
                                          without desktop font infrastructure
        """
        if self._started:
            return

        async with self._start_lock:
            if self._started:
                return

            try:
                try:
                    from anti_detection.mysterium_proxy import get_dynamic_proxy_url
                    proxy_url = get_dynamic_proxy_url()
                except ImportError:
                    proxy_url = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
                self._launched_proxy_url = proxy_url

                # The engine x channel matrix, resolved ONCE and logged with its
                # reasons. need="ephemeral" is the widest need — every engine can
                # launch() — so this is the only path Camoufox can ever reach; the
                # persistent + CDP paths resolve their own, narrower needs, which
                # is what keeps a Firefox driver out of the Chromium-only APIs.
                # The plan reproduces the old inline cascade exactly: Camoufox
                # first when it is preferred and installed, falling through to the
                # Chromium engine on a launch failure, and each engine trying its
                # preferred channel before the bundled browser.
                resolution = _engines.resolve(need="ephemeral", host=_host)
                _engines.log_resolution(resolution, logger)

                # OS-window sizing: keep the Chromium window from overflowing
                # small laptop screens. Width/height = viewport + chrome margin
                # (titlebar + tabs + address bar). Position offset (+20,+20)
                # keeps the window off the screen edge so the user can grab the
                # titlebar.
                _launch_kwargs = self._build_launch_config(proxy_url, resolution.channel)[1]

                last_error = None
                for _engine, _plan_channels in resolution.plan:
                    _driver = await _engine.start()
                    _browser = None
                    _used_channel = None
                    for _ch in _plan_channels:
                        _kwargs = _engine.normalize_launch_kwargs(
                            _launch_kwargs, headless=HEADLESS, proxy_url=proxy_url)
                        try:
                            _browser = await _engine.launch(_driver, _ch, **_kwargs)
                            _used_channel = _ch
                            break
                        except Exception as e:
                            last_error = e
                            _next = resolution.next_after(_engine, _ch)
                            logger.warning(
                                "BrowserPool: %s launch (channel=%s) failed (%s); falling back to %s",
                                _engine.name, _ch, e,
                                f"{_next[0]}/{_next[1]}" if _next else "nothing left to try")
                    if _browser is None:
                        await _engine.stop(_driver)
                        continue
                    self._engine = _engine
                    if _engine.driver_is_playwright:
                        self._playwright = _driver
                    else:
                        self._driver = (_engine, _driver)
                    self._browser = _browser
                    self._started = True
                    # `launch_note()` carries the tier marker the old line had —
                    # "C++ stealth active" for Camoufox, empty for Chromium — so
                    # operators can still grep the stealth tier out of the log.
                    _note = _engine.launch_note()
                    logger.info(
                        f"BrowserPool: {_engine.capabilities()['browser_family']} launched via "
                        f"{_engine.name}{' — ' + _note if _note else ''} "
                        f"(channel={_used_channel}, "
                        f"max_concurrent={MAX_CONCURRENT}, "
                        f"browsers_path={os.getenv('PLAYWRIGHT_BROWSERS_PATH', 'default')})"
                    )
                    return
                raise last_error if last_error is not None else _engines.NoEngineAvailable(
                    f"no engine in the resolved plan could launch: {resolution.summary()}")

            except ImportError:
                logger.error(
                    "BrowserPool: No browser package installed. "
                    "Ensure camoufox, patchright, or playwright>=1.40.0 is in requirements.txt"
                )
                raise
            except Exception as e:
                logger.error(f"BrowserPool: Failed to launch browser: {e}")
                self._started = False
                raise

    async def stop(self) -> None:
        """Shutdown browser and Playwright/Camoufox cleanly (called from lifespan shutdown)."""
        # Persistent on-disk profile context: mark the profile clean BEFORE
        # closing so the next launch restores tabs without a crash bubble.
        if self._persistent_chrome_context is not None:
            try:
                if self._persistent_profile_dir:
                    _mark_profile_clean(self._persistent_profile_dir, self._profile_directory or "Default")
                await self._persistent_chrome_context.close()
            except Exception as e:
                logger.warning(f"BrowserPool: Error closing persistent context: {e}")
            self._persistent_chrome_context = None
        if self._attached_browser is not None:
            try:
                await self._attached_browser.close()   # connect_over_cdp: disconnects only
            except Exception as e:
                logger.warning(f"BrowserPool: Error disconnecting attached browser: {e}")
            self._attached_browser = None

        if self._browser:
            try:
                await self._browser.close()
            except Exception as e:
                logger.warning(f"BrowserPool: Error closing browser: {e}")
            self._browser = None

        # The engine owns its driver's shutdown: __aexit__ for Camoufox's
        # context manager, Playwright's .stop() for the chromium engines. BOTH
        # slots are drained — the old code stopped whichever one it found first
        # and leaked the other if a process held one of each.
        if self._driver is not None:
            _eng, _drv = self._driver
            try:
                await _eng.stop(_drv)
            except Exception as e:
                logger.warning(f"BrowserPool: Error stopping {_eng.name}: {e}")
            self._driver = None
        if self._playwright:
            _eng = self._engine if (self._engine is not None
                                    and self._engine.driver_is_playwright) else None
            try:
                if _eng is not None:
                    await _eng.stop(self._playwright)
                else:
                    await self._playwright.stop()
            except Exception as e:
                logger.warning(f"BrowserPool: Error stopping playwright: {e}")
            self._playwright = None
        self._engine = None

        self._started = False
        logger.info("BrowserPool: Shutdown complete")

    def get_fingerprint_kwargs(self) -> dict:
        """
        Return a dict of Playwright new_context() kwargs derived from a
        statistically realistic browser fingerprint.

        If BrowserForge is not installed the dict falls back to safe static
        values so callers never have to branch on BROWSERFORGE_AVAILABLE.

        Returns:
            dict with keys: user_agent, viewport, locale, device_scale_factor
        """
        _static_ua = (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        # Local + real Chrome: present Chrome's OWN fingerprint. Native UA agrees
        # with Client Hints AND navigator.platform automatically, real Apple GPU
        # restores WebGL, and the real display drives screen size + Retina DPR.
        # Overriding any of these on real Chrome only creates the contradictions
        # bot-detectors flag, so we return None and let the browser defaults win.
        if _REAL_CHROME_LOCAL:
            return {
                "user_agent": None,
                "viewport": None,
                "locale": "en-US",
                "device_scale_factor": None,
            }
        dpr = _device_scale_factor()
        if BROWSERFORGE_AVAILABLE:
            try:
                headers = _header_gen.generate()
                return {
                    "user_agent": headers.get("User-Agent", _static_ua),
                    "viewport": _random_viewport(),
                    "locale": "en-US",
                    "device_scale_factor": dpr,
                }
            except Exception as exc:
                logger.warning(f"BrowserPool: fingerprint generation failed — {exc}; using static UA")

        return {
            "user_agent": _static_ua,
            "viewport": _random_viewport(),
            "locale": "en-US",
            "device_scale_factor": dpr,
        }

    def set_city_context(self, city: str = None, state: str = None):
        """Set the default geolocation and timezone for new browser contexts."""
        if not city:
            self._geo_context = None
            return
        try:
            from anti_detection.utils.geolocation import get_city_coordinates, get_city_timezone
            coords = get_city_coordinates(city, state)
            tz = get_city_timezone(city, state)
            if coords:
                self._geo_context = {
                    "geolocation": {"latitude": coords[0], "longitude": coords[1]},
                    "timezone_id": tz,
                    "locale": "en-US",
                    "permissions": ["geolocation"],
                }
                logger.debug("Browser context geo set to %s, %s (%s)", city, state, tz)
        except Exception as e:
            logger.debug("Could not set city context: %s", e)
            self._geo_context = None

    async def _ensure_browser(self, _caller_holds_semaphore: bool = False) -> None:
        """Ensure the browser is started, connected, and on the current proxy.

        Handles:
          1. Proxy rotation detection — restarts browser if proxy URL changed
             (only when no OTHER contexts are active, to avoid killing them)
          2. Lazy start on first use
          3. Auto-restart if the browser process died

        Called by both acquire_context() and create_persistent_context()
        so all safety logic lives in one place.

        Args:
            _caller_holds_semaphore: True when called from inside
                ``async with self._semaphore:`` (i.e. acquire_context).
                The caller's own slot is excluded from the "active contexts"
                count so we don't block restart on ourselves.

        Restart safety: checks BOTH the semaphore (short-lived scraper
        contexts) AND ``_persistent_context_count`` (long-lived auto-apply
        contexts). Restart only happens when no OTHER context of either
        kind is active — otherwise a proxy change would kill a live session.
        """
        # Detect proxy URL changes (e.g., Mysterium reconnect changed port)
        if self._started:
            try:
                from anti_detection.mysterium_proxy import get_dynamic_proxy_url
                current_proxy = get_dynamic_proxy_url()
            except ImportError:
                current_proxy = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
            if current_proxy != self._launched_proxy_url:
                # How many semaphore slots belong to OTHER callers?
                # If _caller_holds_semaphore, one slot is ours — exclude it.
                other_semaphore = MAX_CONCURRENT - self._semaphore._value
                if _caller_holds_semaphore:
                    other_semaphore -= 1
                semaphore_clear = other_semaphore == 0
                persistent_clear = self._persistent_context_count == 0
                if semaphore_clear and persistent_clear:
                    logger.warning(
                        "BrowserPool: Proxy changed (%s -> %s) — restarting (no other contexts active)",
                        self._launched_proxy_url, current_proxy,
                    )
                    await self.stop()
                else:
                    logger.info(
                        "BrowserPool: Proxy changed but other contexts still active "
                        "(other_semaphore=%d, persistent=%d) — deferring restart",
                        other_semaphore,
                        self._persistent_context_count,
                    )

        # Lazy start on first use
        if not self._started:
            await self.start()

        # Auto-restart if browser process died
        if self._browser is None or not self._browser.is_connected():
            logger.warning("BrowserPool: Browser disconnected — restarting...")
            self._started = False
            await self.start()

    def _build_launch_config(self, proxy_url: Optional[str],
                             channel: Optional[str] = None) -> "tuple[str, dict]":
        """Build (channel, launch_kwargs) for Chromium — single source of truth
        shared by start() (ephemeral browser) and the persistent-profile launch.

        `channel` is an engines CHANNEL NAME ('chrome' | 'chromium' | 'msedge' |
        'bundled'); None means "whatever BROWSER_CHANNEL prefers", which is what
        engines.preferred_channel_name() computes — identical to the
        os.getenv("BROWSER_CHANNEL", "chrome") this used to read inline, with ""
        still meaning the bundled browser. engines.playwright_channel() turns
        'bundled' back into None at the launch boundary.

        Returns that channel name and the kwargs dict of
        headless/args/proxy/downloads_path. launch_persistent_context()
        accepts the same launch kwargs, so it can spread this dict directly.
        """
        vp_w = _LAUNCH_VP["width"]
        vp_h = _LAUNCH_VP["height"]
        # Prefer real, Apple-signed Google Chrome (channel="chrome") over
        # Playwright's bundled Chromium. On macOS the bundled binary is
        # unsigned, so TCC (Privacy & Security) silently denies real
        # camera/mic hardware to it; real Chrome is TCC-trusted, so
        # getUserMedia() returns a live device after a one-time macOS
        # camera grant to Google Chrome. Real Chrome is also less
        # detectable (Patchright recommends it). BROWSER_CHANNEL="" (empty)
        # forces the bundled-Chromium path.
        _channel = channel if channel is not None else _engines.preferred_channel_name()
        # Stealth-positive / harmless flags — always applied.
        # DO NOT try to strip --disable-blink-features=AutomationControlled.
        # Patchright's driver injects it UNCONDITIONALLY (chromiumSwitches.js), and on
        # real Chrome (channel=chrome) it is LOAD-BEARING: it is the ONLY thing setting
        # navigator.webdriver=false. Patchright cannot patch the real-Chrome binary,
        # add_init_script overrides of navigator are neutralized by Patchright's main-world
        # isolation (see STEALTH_BROWSER_REFERENCE.md §6), and Patchright ships no JS
        # webdriver patch. So stripping the flag (e.g. via ignore_default_args) flips
        # navigator.webdriver back to TRUE — a hard, website-detectable audit failure.
        # The cost of keeping it: real stable Chrome shows the "unsupported command-line
        # flag" banner (--disable-infobars is ignored on Chrome/Chromium/Edge per
        # Patchright's own comment). That banner is browser chrome, NOT visible to page
        # JS — it is a screen-share/proctor tell only, never a web-fingerprint tell. To
        # lose the banner AND keep webdriver=false, switch to Patchright's bundled patched
        # Chromium (BROWSER_CHANNEL="") — verify with audit_detectability after any change.
        _base_args = [
            "--disable-background-networking",
            "--disable-default-apps",
            "--no-first-run",
            "--no-default-browser-check",
            # navigator.languages = ["en-US","en"] NATIVELY on BOTH the main thread AND Web
            # Workers (matches real Chrome). Without this, Playwright's `locale` option forced
            # the main thread to a single ["en-US"] while the worker reported the real two-element
            # array → worker_consistency hard-failed. Native arg keeps both scopes identical.
            "--accept-lang=en-US,en",
            "--font-render-hinting=none",
            f"--window-size={vp_w + 20},{vp_h + 80}",
            "--window-position=20,20",
        ]
        # Extensions are disabled by default (stealth + speed). Enable them so a
        # credential-manager extension (1Password / Bitwarden / Dashlane) can load and
        # provide passkeys — set STEALTH_ENABLE_EXTENSIONS=1 and install the manager in
        # the stealth profile. Kept opt-in so the default loop's fingerprint is unchanged.
        if os.getenv("STEALTH_ENABLE_EXTENSIONS", "").strip().lower() not in (
            "1", "true", "yes", "on"):
            _base_args.append("--disable-extensions")
        if os.getenv("ENABLE_WEB_BLUETOOTH", "").strip() in ("1", "true", "True"):
            # EXPERIMENTAL: try to enable Web Bluetooth for cross-device
            # (caBLE) passkey sign-in. OFF by default so the normal loop's
            # fingerprint is unchanged.
            # NOTE: Chromium often STILL suppresses the Web-Bluetooth chooser
            # under CDP automation regardless of this flag; also requires a
            # one-time macOS Bluetooth TCC grant to Google Chrome
            # (System Settings > Privacy & Security > Bluetooth).
            _base_args.append("--enable-features=WebBluetooth,WebBluetoothNewPermissionsBackend")
        # Container-only flags. --disable-gpu kills WebGL (a real Mac
        # always has it, so its absence is a bot tell) and --no-sandbox
        # lowers authenticity. Required in Docker/Railway, harmful on a
        # local headed Mac — so only add them in a container.
        _container_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ]
        # WebRTC IP-leak guard — ONLY when routing through a proxy.
        # Without this, WebRTC emits ICE candidates from the real local
        # + public IP even though HTTP traffic exits via the proxy — the
        # site sees proxy-IP-over-HTTP vs real-IP-over-WebRTC and flags
        # the proxy (and deanonymizes the user). Forcing the handling
        # policy routes WebRTC through the proxied interface only. Off
        # when no proxy, so direct/local browsing keeps normal real-Chrome
        # WebRTC behavior (which is itself human).
        _proxy_args = (
            ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
            if proxy_url else []
        )
        # Playwright/Patchright stores each completed download in
        # `downloads_path` under a GUID name (NOT the real filename). Point it
        # at a PRIVATE interim dir so those GUID artifacts never clutter the
        # user's ~/Downloads. The MCP server's per-page `download` handler
        # copies each file OUT to STEALTH_DOWNLOAD_DIR (~/Downloads) under its
        # real suggested_filename via download.save_as().
        import tempfile
        _dl_dir = os.path.join(tempfile.gettempdir(), "stealth_downloads_interim")
        os.makedirs(_dl_dir, exist_ok=True)
        _launch_kwargs = dict(
            headless=HEADLESS,  # Set BROWSER_VISIBLE=1 to watch live
            args=((_container_args if _IS_CONTAINER else []) + _base_args + _proxy_args),
            proxy={"server": proxy_url} if proxy_url else None,
            downloads_path=_dl_dir,
            # Playwright defaults chromium_sandbox=False, which injects --no-sandbox
            # (the "unsupported flag" banner). On a local Mac that both weakens
            # security AND is an automation tell — so ENABLE the sandbox locally.
            # Containers can't run the sandbox, so keep it off there.
            chromium_sandbox=(not _IS_CONTAINER),
        )
        return _channel, _launch_kwargs

    async def _ensure_persistent_chrome_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: str = "America/Chicago",
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
    ):
        """Launch (or reuse) a Chrome context bound to a STABLE on-disk profile
        via launch_persistent_context(), so cookies + storage + open-tab session
        persist across crashes/restarts. Returns the persistent BrowserContext.

        Crash-robustness: clears stale Singleton* locks left by a hard crash;
        if the profile is locked by a LIVE process (another browser on the same
        dir), falls back to a temp profile + warns (never disturbs the holder).
        """
        # Reuse a live persistent context (e.g. _ensure_session called twice).
        # An on("close") handler (set at creation) nulls this ref when the
        # context closes (incl. the MCP _cleanup() path that closes it directly),
        # so a non-None ref here is live.
        if self._persistent_chrome_context is not None:
            return self._persistent_chrome_context

        # need="persistent" filters the matrix to engines whose
        # capabilities()['supports_persistent_context'] is True — i.e. Chromium
        # only. This path has ALWAYS been Chromium-only (it called
        # .chromium.launch_persistent_context directly and never consulted
        # BROWSER_ENGINE), so resolving the narrower need is what preserves that.
        resolution = _engines.resolve(need="persistent", host=_host)
        _engines.log_resolution(resolution, logger)
        _engine = resolution.engine
        if self._playwright is None:
            self._playwright = await _engine.start()
        self._engine = _engine

        try:
            from anti_detection.mysterium_proxy import get_dynamic_proxy_url
            proxy_url = get_dynamic_proxy_url()
        except ImportError:
            proxy_url = os.getenv("SCRAPING_PROXY_URL") or os.getenv("PROXY_URL")
        self._launched_proxy_url = proxy_url

        profile_name: Optional[str] = None
        named_dir: Optional[str] = None
        _requested = self._requested_profile_dir
        _env_name = os.getenv("STEALTH_PROFILE_NAME", "").strip()
        _default_name = read_default_profile_name()
        if _requested:
            named_dir = _requested
            profile_name = self._requested_profile_name or os.path.basename(_requested.rstrip("/"))
        elif _env_name or _default_name:
            _nm = _env_name or _default_name
            named_dir = resolve_named_profile(_nm)
            if named_dir:
                profile_name = _nm
            else:
                logger.warning("BrowserPool: named profile %r not found under %s; using default resolution",
                               _nm, profiles_root())
        self._requested_profile_dir = None
        self._requested_profile_name = None
        _explicit = os.getenv("STEALTH_PROFILE_DIR", "").strip()
        _pool_on = os.getenv("STEALTH_PROFILE_POOL", "1").strip().lower() not in (
            "0", "false", "no", "off")
        if named_dir:
            profile_dir = os.path.realpath(named_dir)
            os.makedirs(profile_dir, exist_ok=True)
            _st = _profile_lock_state(profile_dir)
            if _st == "stale":
                _clear_stale_profile_lock(profile_dir)
            elif _st == "live":
                raise RuntimeError(
                    f"profile {profile_name!r} at {profile_dir} is locked by a live Chrome "
                    f"(see {'/'.join(_host.lock_names())}); close it or attach_pid to it instead")
            logger.info("BrowserPool: using named profile %r at %s", profile_name, profile_dir)
        elif _explicit or not _pool_on:
            # Explicit per-instance profile (e.g. the autoapply loop) or pool disabled
            # — original behavior: use that dir, temp-fallback only if it's live-locked.
            profile_dir = _resolve_profile_dir()
            lock_state = _profile_lock_state(profile_dir)
            if lock_state == "stale":
                _clear_stale_profile_lock(profile_dir)
            elif lock_state == "live":
                import tempfile
                profile_dir = tempfile.mkdtemp(prefix="stealth_profile_fallback_")
                logger.warning(
                    "BrowserPool: profile is locked by a live process; falling back "
                    "to a temp profile (%s).", profile_dir,
                )
        else:
            # Auto-routed persistent pool: lease the next FREE slot (slot 1 = the
            # existing default profile, so current logins persist). Stale locks are
            # reclaimed inside _lease_pool_slot. All slots busy → throwaway fallback.
            _wipe_stale_fallback_profiles()
            profile_dir = _lease_pool_slot()
            if profile_dir is None:
                import tempfile
                profile_dir = tempfile.mkdtemp(prefix="stealth_profile_fallback_")
                logger.warning(
                    "BrowserPool: all %d persistent pool slots are in use; falling "
                    "back to a logged-out temp profile (%s).", _pool_size(), profile_dir,
                )
            else:
                logger.info("BrowserPool: leased persistent pool slot %s", profile_dir)
        # Launch on the sub-profile that actually holds the account (Chrome moves a managed account
        # to "Profile 1"); STEALTH_PROFILE_DIRECTORY overrides, STEALTH_AUTO_PROFILE_DIRECTORY=0 disables.
        profile_directory = os.getenv("STEALTH_PROFILE_DIRECTORY", "").strip() or None
        if not profile_directory and _env_flag("STEALTH_AUTO_PROFILE_DIRECTORY"):
            profile_directory = detect_profile_directory(profile_dir)
        # Suppress the post-crash "Restore pages?" bubble + enable session restore — written once, into
        # the sub-profile Chrome will run (seeding a stray Default beside "Profile 2" helps nothing).
        _mark_profile_clean(profile_dir, profile_directory or "Default")

        launch_kwargs = self._build_launch_config(proxy_url, resolution.channel)[1]
        # --restore-last-session reopens the prior tabs natively on launch.
        launch_kwargs = dict(launch_kwargs)
        launch_kwargs["args"] = list(launch_kwargs.get("args", [])) + ["--restore-last-session"]
        debug_port: Optional[int] = None
        if _debug_port_enabled():
            # Loopback DevTools endpoint beside Patchright's pipe: lets attach_pid recover a
            # wedged driver by connect_over_cdp. Not visible to websites (verified: both transports
            # coexist; an attached client shares pages + cookies; detaching leaves the owner alive).
            debug_port = _free_port()
            launch_kwargs["args"].append(f"--remote-debugging-port={debug_port}")
        if profile_directory:
            launch_kwargs["args"].append(f"--profile-directory={profile_directory}")
            logger.info("BrowserPool: launching sub-profile %r inside %s", profile_directory, profile_dir)
        context_kwargs = self._build_context_kwargs(
            user_agent=user_agent, locale=locale, timezone_id=timezone_id,
            viewport=viewport, geolocation=geolocation,
            device_scale_factor=device_scale_factor,
        )
        merged = {**launch_kwargs, **context_kwargs}

        # The resolved channel order for this engine — ['chrome', 'bundled'] by
        # default: try the real binary, fall back to the bundled one, and let the
        # LAST failure propagate (exactly what the old two-step try/except did).
        # A one-entry ['bundled'] plan is retried once, for the same reason: see
        # _persistent_attempts().
        context = await _launch_persistent_over_plan(
            _engine, self._playwright, profile_dir, resolution.plan[0][1], merged)
        await context.add_init_script(STEALTH_INIT_SCRIPT)

        # Null our cached ref when the context closes (direct close via the MCP
        # _cleanup path, crash, or pool.stop) so the next call relaunches cleanly
        # instead of handing back a dead context.
        def _on_persistent_close(*_a):
            self._persistent_chrome_context = None
        try:
            context.on("close", _on_persistent_close)
        except Exception:
            pass

        self._persistent_chrome_context = context
        self._persistent_profile_dir = profile_dir
        self._profile_name = profile_name
        self._debug_port = debug_port
        self._profile_directory = profile_directory
        self._started = True
        try:
            record_launch(profile_dir, debug_port, profile_name, profile_directory)
        except Exception as e:
            logger.debug("BrowserPool: record_launch skipped (%s)", e)
        return context

    async def attach_over_cdp(self, port: int, profile_dir: Optional[str] = None,
                              name: Optional[str] = None):
        """Adopt an already-running Chrome via its loopback DevTools port (the one we launched it
        with, see record_launch). Returns its default context, now stored as the persistent
        context so the normal MCP init path wires listeners onto it. We only ever DISCONNECT from
        a browser we attached to — never close it."""
        # need="cdp" filters the matrix to engines whose
        # capabilities()['supports_cdp_attach'] is True — Chromium only, which is
        # what this path has always required (Camoufox exposes no CDP endpoint).
        resolution = _engines.resolve(need="cdp", host=_host)
        _engines.log_resolution(resolution, logger)
        _engine = resolution.engine
        if self._playwright is None:
            self._playwright = await _engine.start()
        self._engine = _engine
        browser = await _engine.connect_over_cdp(self._playwright, f"http://127.0.0.1:{int(port)}")
        if not browser.contexts:
            try:
                await browser.close()
            except Exception:
                pass
            raise RuntimeError("attached browser exposes no contexts")
        context = max(browser.contexts, key=lambda c: len(c.pages))   # the one with live pages
        try:
            await context.add_init_script(STEALTH_INIT_SCRIPT)
        except Exception as e:
            logger.warning("BrowserPool: stealth init script not re-injected on attach (%s)", e)

        def _on_attached_close(*_a):
            self._persistent_chrome_context = None
        try:
            context.on("close", _on_attached_close)
        except Exception:
            pass
        self._attached_browser = browser
        self._persistent_chrome_context = context
        self._persistent_profile_dir = os.path.realpath(profile_dir) if profile_dir else None
        self._profile_name = name
        self._debug_port = int(port)
        self._started = True
        logger.info("BrowserPool: attached over CDP port %s (profile=%s)", port, profile_dir)
        return context

    async def _create_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: str = "America/Chicago",
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
    ):
        """Create a new browser context with fingerprint + stealth + geo.

        Shared implementation for acquire_context() and
        create_persistent_context(). Caller must have already called
        _ensure_browser().

        Returns:
            Playwright BrowserContext with stealth init script injected.
        """
        context_kwargs = self._build_context_kwargs(
            user_agent=user_agent, locale=locale, timezone_id=timezone_id,
            viewport=viewport, geolocation=geolocation,
            device_scale_factor=device_scale_factor,
        )
        context = await self._browser.new_context(**context_kwargs)
        await context.add_init_script(STEALTH_INIT_SCRIPT)
        return context

    def _build_context_kwargs(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: str = "America/Chicago",
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
    ) -> dict:
        """Build context kwargs (fingerprint + locale/tz + viewport + perms +
        geo). Shared by _create_context (new_context) and the persistent-profile
        launch — launch_persistent_context() accepts the same context options."""
        fingerprint = self.get_fingerprint_kwargs()
        if user_agent is not None:
            fingerprint["user_agent"] = user_agent
        if viewport is not None:
            fingerprint["viewport"] = viewport
        if device_scale_factor is not None:
            fingerprint["device_scale_factor"] = device_scale_factor
        fingerprint.setdefault("locale", locale)

        # NOTE: deliberately NOT passing Playwright's `locale` context option — it forces
        # navigator.languages to a single-element [locale] on the MAIN thread, which mismatches
        # the Web Worker's real two-element array (worker_consistency hard-fail). Languages +
        # Accept-Language now come from the native `--accept-lang=en-US,en` launch arg instead,
        # so main + worker stay identical. (fingerprint["locale"] still feeds UA generation.)
        context_kwargs = {
            "timezone_id": timezone_id,
        }
        # Accept downloads so the `download` event fires and files can be saved
        # to STEALTH_DOWNLOAD_DIR (explicit; this is also Playwright's default).
        context_kwargs["accept_downloads"] = True
        # Only set user_agent / viewport / DPR when we actually have spoof
        # values. In the local real-Chrome path these are None: omit them and
        # pass no_viewport=True so the browser uses its native UA and the real
        # OS window size + Retina DPR — a fully self-consistent fingerprint.
        if fingerprint.get("user_agent") is not None:
            context_kwargs["user_agent"] = fingerprint["user_agent"]
        if fingerprint.get("viewport") is not None:
            context_kwargs["viewport"] = fingerprint["viewport"]
            # DPR can only be threaded alongside an explicit viewport.
            if fingerprint.get("device_scale_factor") is not None:
                context_kwargs["device_scale_factor"] = fingerprint["device_scale_factor"]
        else:
            context_kwargs["no_viewport"] = True
        if geolocation:
            context_kwargs.update(geolocation)
        elif self._geo_context:
            context_kwargs.update(self._geo_context)

        # Auto-grant camera + microphone so navigator.mediaDevices.getUserMedia()
        # resolves without an in-page prompt. Merge (don't overwrite) so any
        # geolocation permission added above survives. Real hardware access still
        # requires the OS-level grant to Google Chrome (macOS TCC); this only
        # handles the page-level permission gate.
        perms = list(context_kwargs.get("permissions", []))
        for p in ("camera", "microphone"):
            if p not in perms:
                perms.append(p)
        context_kwargs["permissions"] = perms
        return context_kwargs

    async def create_persistent_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: str = "America/Chicago",
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
        device_scale_factor: Optional[float] = None,
    ):
        """Create a browser context for long-lived interactive flows.

        Unlike acquire_context(), the returned context is NOT auto-closed
        and does NOT hold a semaphore slot. The caller MUST close the
        context manually when done, then call release_persistent_context()
        to unblock proxy rotation.

        Use this for flows where the context must survive across multiple
        user interaction steps (e.g., auto-apply: fill → review → submit).

        Includes all safety checks: lazy start, disconnect recovery,
        proxy rotation detection, fingerprint randomization, stealth
        script injection, and geo context merging.

        Args:
            Same as acquire_context().

        Returns:
            Playwright BrowserContext — caller owns the lifecycle.

        Example:
            pool = await BrowserPool.get()
            context = await pool.create_persistent_context()
            page = await context.new_page()
            # ... fill form, screenshot, wait for user ...
            await context.close()
            pool.release_persistent_context()  # unblock proxy rotation
        """
        if STEALTH_PERSISTENT:
            # Default path: a STABLE on-disk Chrome profile (cookies + storage +
            # tabs survive crashes/restarts natively). See _ensure_persistent_chrome_context.
            context = await self._ensure_persistent_chrome_context(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                geolocation=geolocation,
                device_scale_factor=device_scale_factor,
            )
        else:
            # Rollback path (STEALTH_PERSISTENT=0 / container): ephemeral profile.
            await self._ensure_browser()
            context = await self._create_context(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                geolocation=geolocation,
                device_scale_factor=device_scale_factor,
            )
        self._persistent_context_count += 1
        return context

    def release_persistent_context(self) -> None:
        """Signal that a persistent context has been closed.

        Must be called after closing a context obtained from
        create_persistent_context(). Allows proxy rotation to proceed
        when all contexts are released.
        """
        self._persistent_context_count = max(0, self._persistent_context_count - 1)

    @asynccontextmanager
    async def acquire_context(
        self,
        user_agent: Optional[str] = None,
        locale: str = "en-US",
        timezone_id: str = "America/Chicago",
        viewport: Optional[dict] = None,
        geolocation: Optional[dict] = None,
    ):
        """
        Acquire a browser context from the pool.

        Enforces MAX_CONCURRENT cap via asyncio.Semaphore. Each context is
        created fresh (isolated cookies, storage, etc.) and closed when the
        async-with block exits.

        When ``user_agent`` is None (the default), a statistically realistic
        fingerprint is generated via BrowserForge (if installed). Callers that
        need a specific UA can still pass one explicitly.

        Args:
            user_agent:   Browser UA string.  None = auto-generate via BrowserForge
                          (falls back to a static Chrome UA if BrowserForge is absent).
            locale:       Browser locale for Accept-Language headers
            timezone_id:  IANA timezone for Date/Time APIs
            viewport:     Browser window size (default: 1920x1080)
            geolocation:  Per-context geo override dict with keys:
                          ``geolocation`` (lat/lon), ``timezone_id``, ``permissions``.
                          When provided, takes priority over pool-level
                          ``set_city_context()``.  This avoids race conditions
                          when concurrent scrapers target different cities.

        Yields:
            Playwright BrowserContext — a fresh isolated browser session

        Example:
            pool = await BrowserPool.get()
            async with pool.acquire_context() as ctx:
                page = await ctx.new_page()
                page.set_default_timeout(60_000)
                await page.goto("https://example.com/directory")
                listings = await page.query_selector_all(".listing")
        """
        async with self._semaphore:
            await self._ensure_browser(_caller_holds_semaphore=True)
            context = await self._create_context(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone_id,
                viewport=viewport,
                geolocation=geolocation,
            )
            try:
                yield context
            finally:
                try:
                    await context.close()
                except Exception as e:
                    logger.warning(f"BrowserPool: Error closing context: {e}")
