"""Add the named-profile / attach tools to stealth_browser.py (idempotent, asserted)."""
import sys
p = sys.argv[1]; s = open(p).read()
if "async def attach_profile(" in s:
    print("already patched"); sys.exit(0)
anchor = "# Phase 1 — Upload fallback ladder (2026-05-25)"
assert s.count(anchor) == 1, "anchor missing"
block = r'''# ── Named profiles / attach-by-PID (2026-09-03) ───────────────────────────────
# Per-directory named profiles (<data_dir>/profiles/<name>/) + recovery of a wedged driver by
# re-attaching to the running Chrome over its loopback DevTools port. See
# mcp_server/PROFILE_UPGRADE_PLAN.md. Everything below is additive; nothing existing changes.

async def _bounded(coro, timeout: float, default=None):
    """Await with a hard timeout; a wedged driver must never hang a tool call."""
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except Exception:
        return default


async def _detach_session(close_context: bool = True, close_timeout: float = 6.0) -> list:
    """Drop the current session like _cleanup() does, but bounded: a driver that no longer
    answers cannot block us, and (close_context=False) a browser we intend to re-attach to is
    never closed — its refs are simply released."""
    global _page, _context, _pool, _pa, _adapter
    global _snap_cache, _element_registry, _region_detector, _snap_counter, _text_cache
    global _pending_tab_events, _cdp_dl_active, _native_dl_ok
    notes = []
    if _context is not None:
        if close_context:
            try:
                await asyncio.wait_for(_context.close(), timeout=close_timeout)
                notes.append("previous context closed")
            except Exception as e:
                notes.append(f"previous context did not close cleanly ({type(e).__name__}); reference dropped")
        else:
            notes.append("previous context left running (re-attach target); reference dropped")
    if _pool is not None:
        try:
            _pool._persistent_chrome_context = None      # never hand a dead ref back to init
            _pool.release_persistent_context()
        except Exception:
            pass
    _page = _context = _pool = _pa = _adapter = None
    _snap_cache = None
    _element_registry = None
    _region_detector = None
    _snap_counter = 0
    _text_cache = None
    _pending_tab_events = []
    _cdp_dl_active = False
    _native_dl_ok = False
    try:
        _dl_inflight.clear()
    except Exception:
        pass
    return notes


def _current_profile_info() -> dict:
    from anti_detection import browser_pool as bp
    d = getattr(_pool, "_persistent_profile_dir", None) if _pool else None
    return {
        "dir": d,
        "name": getattr(_pool, "_profile_name", None) if _pool else None,
        "debug_port": getattr(_pool, "_debug_port", None) if _pool else None,
        "pid": bp.find_chrome_pid_for_profile(d) if d else None,
        "tabs": len(_context.pages) if _context else 0,
    }


@mcp.tool()
async def list_profiles() -> dict:
    """List the named browser profiles of THIS workspace (<data_dir>/profiles/<name>/), the
    legacy default profile, which one is live, which is the default for the next launch, and
    the pid/port recorded for each. Cookie counts are read without touching a live Chrome.

    Returns: {profiles_root, default, current:{dir,name,debug_port,pid,tabs},
              profiles:[{name,dir,cookies,lock,is_default,is_current,registry}], legacy_profile}
    """
    from anti_detection import browser_pool as bp
    cur = _current_profile_info()
    items = bp.list_named_profiles()
    for it in items:
        it["is_current"] = bool(cur["dir"] and os.path.realpath(cur["dir"]) == it["dir"])
    legacy = os.path.realpath(os.getenv("STEALTH_PROFILE_DIR", "").strip() or bp._DEFAULT_PROFILE_DIR)
    return {
        "profiles_root": bp.profiles_root(),
        "default": bp.read_default_profile_name(),
        "current": cur,
        "profiles": items,
        "legacy_profile": {
            "dir": legacy,
            "cookies": bp.profile_cookie_count(legacy),
            "lock": bp._profile_lock_state(legacy),
            "is_current": bool(cur["dir"] and os.path.realpath(cur["dir"]) == legacy),
            "registry": bp.registry().get(legacy),
        },
        "hint": "attach_profile(name) switches the live browser; save_profile(name) snapshots the current one; "
                "attach_pid(pid) re-adopts a running Chrome that has a debug port.",
    }


@mcp.tool()
async def attach_profile(name: str, set_default: bool = False) -> dict:
    """Switch the live browser to the named profile <data_dir>/profiles/<name>/ (its own cookies,
    logins, tabs). If only <name>_* candidates exist, the one with the MOST cookies is promoted to
    profiles/<name>. The current session is snapshotted (bounded) and closed first.

    set_default=True also makes it the profile every future launch in this workspace uses.
    Returns: {attached, name, dir, cookies, debug_port, pid, is_default, tabs, notes | error}
    """
    from anti_detection import browser_pool as bp
    from anti_detection.browser_pool import BrowserPool
    notes = []
    target = bp.resolve_named_profile(name)
    if not target:
        return {"attached": False, "error": f"no profile named {name!r} under {bp.profiles_root()}",
                "available": [p["name"] for p in bp.list_named_profiles()]}
    canonical = os.path.join(bp.profiles_root(), name)
    if not os.path.isdir(canonical) or os.path.realpath(canonical) != target:
        bp.copy_profile_dir(target, canonical)
        notes.append(f"promoted {target} -> {canonical}")
        target = os.path.realpath(canonical)
    cur = _current_profile_info()
    if cur["dir"] and os.path.realpath(cur["dir"]) == target and _context is not None:
        return {"attached": True, "name": name, "dir": target, "already_current": True, **cur}
    await _bounded(_snapshot_tab_state(), 5)
    await _bounded(_snapshot_cookies_to_disk(), 8)
    notes += await _detach_session(close_context=True)
    pool = await BrowserPool.get()
    pool._requested_profile_dir = target
    pool._requested_profile_name = name
    try:
        await _ensure_session()
    except Exception as e:
        pool._requested_profile_dir = pool._requested_profile_name = None
        return {"attached": False, "error": f"launch on {target} failed: {e}", "notes": notes}
    if set_default:
        bp.set_default_profile_name(name)
    info = _current_profile_info()
    return {"attached": True, "name": name, "dir": target, "cookies": bp.profile_cookie_count(target),
            "debug_port": info["debug_port"], "pid": info["pid"], "tabs": info["tabs"],
            "is_default": bp.read_default_profile_name() == name, "notes": notes}


@mcp.tool()
async def save_profile(name: str, set_default: bool = False) -> dict:
    """Snapshot the CURRENT live profile directory to <data_dir>/profiles/<name>/ (locks and caches
    excluded) and its cookies to profiles/<name>.cookies.json, without disturbing the running
    browser. Refuses a profile that was not launched by this stack (real-Keychain cookies would
    not decrypt after a Patchright relaunch — see GATE-FIELD-FINDING-3).

    Returns: {saved, name, dir, cookies, cookie_json, is_default | error}
    """
    from anti_detection import browser_pool as bp
    src = getattr(_pool, "_persistent_profile_dir", None) if _pool else None
    if not src or not os.path.isdir(src):
        return {"saved": False, "error": "no live persistent profile to save — open the browser first"}
    pid = bp.find_chrome_pid_for_profile(src)
    argv = bp.chrome_argv_for_pid(pid) if pid else []
    if argv and "--use-mock-keychain" not in argv:
        return {"saved": False, "error": "the live profile was not launched with Patchright's cookie store "
                                         "(--use-mock-keychain); its cookies would be purged on relaunch. "
                                         "Use the sign-in handoff flow instead of copying it."}
    dst = os.path.join(bp.profiles_root(), name)
    await _bounded(_snapshot_cookies_to_disk(), 8)
    bp.copy_profile_dir(src, dst)
    cookie_json = None
    cookies = await _bounded(_context.cookies(), 8, default=None) if _context else None
    if cookies is not None:
        cookie_json = os.path.join(bp.profiles_root(), f"{name}.cookies.json")
        try:
            with open(cookie_json, "w", encoding="utf-8") as fh:
                json.dump(cookies, fh)
        except OSError:
            cookie_json = None
    if set_default:
        bp.set_default_profile_name(name)
    return {"saved": True, "name": name, "dir": dst, "cookies": bp.profile_cookie_count(dst),
            "cookie_json": cookie_json, "is_default": bp.read_default_profile_name() == name}


@mcp.tool()
async def attach_pid(pid: int, set_default: bool = False) -> dict:
    """Re-adopt a RUNNING Chrome by pid — the recovery for a wedged driver (list_tabs empty while the
    window is alive, tools timing out). Works only for a Chrome this stack launched with a debug port
    (every launch since the 2026-09-03 upgrade; STEALTH_DEBUG_PORT=1). Our current session refs are
    dropped without closing that browser; we connect over CDP and re-run the normal init so all
    listeners are wired. Never closes a browser it merely attached to.

    Returns: {attached, pid, port, dir, name, tabs, notes | error}
    """
    from anti_detection import browser_pool as bp
    from anti_detection.browser_pool import BrowserPool
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return {"attached": False, "error": "pid must be an integer"}
    argv = bp.chrome_argv_for_pid(pid)
    if not argv:
        return {"attached": False, "error": f"pid {pid} is not a running Chrome main process with --user-data-dir",
                "running": [{"pid": p, "user_data_dir": bp._argv_value(a, "--user-data-dir"),
                             "port": bp._argv_value(a, "--remote-debugging-port")} for p, a in bp._iter_chrome_processes()]}
    port = bp._argv_value(argv, "--remote-debugging-port")
    udd = bp._argv_value(argv, "--user-data-dir")
    if not port:
        return {"attached": False, "user_data_dir": udd,
                "error": "that Chrome has no debugging port (launched before this upgrade, or with "
                         "STEALTH_DEBUG_PORT=0) — nothing can attach to it. Copy its profile dir into "
                         "profiles/<name> and attach_profile(name), or restart_browser."}
    reg = bp.registry().get(os.path.realpath(udd), {}) if udd else {}
    name = reg.get("name") or (os.path.basename(udd.rstrip("/")) if udd else None)
    ours = bool(_pool and getattr(_pool, "_persistent_profile_dir", None) and udd
                and os.path.realpath(_pool._persistent_profile_dir) == os.path.realpath(udd))
    notes = await _detach_session(close_context=not ours)
    pool = await BrowserPool.get()
    try:
        try:
            await asyncio.wait_for(pool.attach_over_cdp(int(port), udd, name), timeout=20)
        except asyncio.TimeoutError:
            # The old driver process itself is wedged — start a fresh Playwright and retry once.
            notes.append("attach via existing driver timed out; retrying with a fresh driver")
            pool._playwright = None
            await asyncio.wait_for(pool.attach_over_cdp(int(port), udd, name), timeout=20)
        await _ensure_session()
    except Exception as e:
        return {"attached": False, "error": f"attach to port {port} failed: {e}", "port": port, "notes": notes}
    try:
        bp.record_launch(udd, int(port), name)
    except Exception:
        pass
    if set_default and name:
        bp.set_default_profile_name(name)
    return {"attached": True, "pid": pid, "port": int(port), "dir": udd, "name": name,
            "tabs": len(_context.pages) if _context else 0, "notes": notes}


@mcp.tool()
async def set_default_profile(name: str) -> dict:
    """Make profiles/<name> the profile every future launch in this workspace uses (writes
    <data_dir>/profiles/default.json). Pass an empty name to clear it (old resolution resumes).
    Returns: {default, dir | error}
    """
    from anti_detection import browser_pool as bp
    if not name:
        bp.set_default_profile_name(None)
        return {"default": None, "cleared": True}
    d = bp.resolve_named_profile(name)
    if not d:
        return {"error": f"no profile named {name!r}", "available": [p["name"] for p in bp.list_named_profiles()]}
    bp.set_default_profile_name(name)
    return {"default": name, "dir": d}


'''
s = s.replace(anchor, block + anchor)
open(p, "w").write(s); print("stealth_browser.py patched")
