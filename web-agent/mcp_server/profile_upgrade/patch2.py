"""Round-2 patch (2026-09-03 evening): account-safe sign-in block, deleted-sub-profile skip, durable
named cookie JSON (fresh on every snapshot, merged back on attach). Exact-anchor replacements; every
anchor must occur exactly once. Usage: python3 patch2.py <web-agent root>"""
import sys, os
root = sys.argv[1]
def patch(path, pairs):
    src = open(path, encoding="utf-8").read()
    for old, new in pairs:
        n = src.count(old)
        assert n == 1, f"{path}: anchor count {n} != 1 for:\n{old[:120]}"
        src = src.replace(old, new)
    open(path, "w", encoding="utf-8").write(src)
    print("patched", path, len(pairs), "edits")

POOL = os.path.join(root, "anti_detection", "browser_pool.py")
SERVER = os.path.join(root, "mcp_server", "stealth_browser.py")

pool_pairs = [
# 1. detect_profile_directory: skip sub-profiles Chrome has scheduled for deletion
(
'''    ls = _read_json(os.path.join(user_data_dir, "Local State"), {}) or {}
    pr = ls.get("profile", {}) or {}
    cand = pr.get("last_used")
    if not cand:
        order = pr.get("profiles_order") or []
        cand = order[0] if len(order) == 1 else None
    if cand and cand != "Default" and os.path.isdir(os.path.join(user_data_dir, cand)):
        return cand
    return None
''',
'''    ls = _read_json(os.path.join(user_data_dir, "Local State"), {}) or {}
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
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cookies, fh)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        return path
    except Exception as e:
        logger.debug("BrowserPool: write_named_cookie_json skipped (%s)", e)
        return None
'''),
# 2. _mark_profile_clean: never write the block into a profile that holds an account; drop it if present
(
'''        if _block_chrome_signin():
            prefs.setdefault("signin", {})
            prefs["signin"]["allowed"] = False
            prefs["signin"]["allowed_on_next_startup"] = False
''',
'''        if _block_chrome_signin():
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
'''),
# 3. stop(): normalise the sub-profile that was actually launched, not Default
(
"""                if self._persistent_profile_dir:
                    _mark_profile_clean(self._persistent_profile_dir)
""",
"""                if self._persistent_profile_dir:
                    _mark_profile_clean(self._persistent_profile_dir, self._profile_directory or "Default")
"""),
# 4. launch: one prefs write, into the sub-profile that will be used (no stray Default seeded)
(
"""        # Suppress the post-crash "Restore pages?" bubble + enable session restore.
        _mark_profile_clean(profile_dir)
        # Launch on the sub-profile that actually holds the account (Chrome moves a managed account
        # to "Profile 1"); STEALTH_PROFILE_DIRECTORY overrides, STEALTH_AUTO_PROFILE_DIRECTORY=0 disables.
        profile_directory = os.getenv("STEALTH_PROFILE_DIRECTORY", "").strip() or None
        if not profile_directory and _env_flag("STEALTH_AUTO_PROFILE_DIRECTORY"):
            profile_directory = detect_profile_directory(profile_dir)
        if profile_directory:
            _mark_profile_clean(profile_dir, profile_directory)
""",
"""        # Launch on the sub-profile that actually holds the account (Chrome moves a managed account
        # to "Profile 1"); STEALTH_PROFILE_DIRECTORY overrides, STEALTH_AUTO_PROFILE_DIRECTORY=0 disables.
        profile_directory = os.getenv("STEALTH_PROFILE_DIRECTORY", "").strip() or None
        if not profile_directory and _env_flag("STEALTH_AUTO_PROFILE_DIRECTORY"):
            profile_directory = detect_profile_directory(profile_dir)
        # Suppress the post-crash "Restore pages?" bubble + enable session restore — written once, into
        # the sub-profile Chrome will run (seeding a stray Default beside "Profile 2" helps nothing).
        _mark_profile_clean(profile_dir, profile_directory or "Default")
"""),
]

server_pairs = [
# A. keep the named JSON fresh on every snapshot
(
'''        os.replace(tmp, _COOKIE_SNAPSHOT_PATH)
        logger.info("Snapshotted %d cookies to %s", len(cookies), _COOKIE_SNAPSHOT_PATH)
        return str(_COOKIE_SNAPSHOT_PATH)
''',
'''        os.replace(tmp, _COOKIE_SNAPSHOT_PATH)
        logger.info("Snapshotted %d cookies to %s", len(cookies), _COOKIE_SNAPSHOT_PATH)
        _persist_named_cookie_json(cookies)
        return str(_COOKIE_SNAPSHOT_PATH)
'''),
# B. helpers, placed right before _restore_cookies_from_disk
(
'''async def _restore_cookies_from_disk() -> int:
    """Load cookies from the snapshot into the fresh _context after respawn.
''',
'''def _persist_named_cookie_json(cookies: list) -> "str | None":
    """Named-profile upgrade (2026-09-03): profiles/<name>.cookies.json is the durable, decrypted form
    of a named profile's login. Refresh it whenever the global snapshot is refreshed so rotating
    Google session tokens stay current. Guarded in browser_pool.write_named_cookie_json (a razed jar
    never clobbers it). STEALTH_PROFILE_COOKIE_JSON=0 disables. Never raises."""
    try:
        from anti_detection import browser_pool as bp
        name = getattr(_pool, "_profile_name", None) if _pool else None
        if not name or not bp._env_flag("STEALTH_PROFILE_COOKIE_JSON"):
            return None
        return bp.write_named_cookie_json(name, cookies)
    except Exception as e:
        logger.debug("_persist_named_cookie_json skipped: %s", e)
        return None


async def _merge_named_cookie_json(name: str) -> int:
    """After a launch on a named profile, put back every cookie from profiles/<name>.cookies.json that
    the live jar lacks (Chrome razes a jar after a bad relaunch; the JSON export is the durable login).
    Never overwrites a cookie the jar already has. Returns the number added; never raises."""
    try:
        from anti_detection import browser_pool as bp
        if _context is None or not name or not bp._env_flag("STEALTH_PROFILE_COOKIE_JSON"):
            return 0
        path = bp.named_cookie_json_path(name)
        if not os.path.exists(path):
            return 0
        saved = bp._read_json(path, []) or []
        live = await _bounded(_context.cookies(), 8, default=None)
        if live is None:
            return 0
        missing = bp.cookies_missing_from(live, saved)
        if not missing:
            return 0
        added = 0
        try:
            await asyncio.wait_for(_context.add_cookies(missing), 8)
            added = len(missing)
        except Exception:
            for c in missing:            # one bad entry must not sink the batch
                try:
                    await asyncio.wait_for(_context.add_cookies([c]), 4)
                    added += 1
                except Exception:
                    pass
        logger.info("attach_profile(%s): re-imported %d/%d cookies from %s", name, added, len(missing), path)
        return added
    except Exception as e:
        logger.warning("_merge_named_cookie_json(%s) failed: %s", name, e)
        return 0


async def _restore_cookies_from_disk() -> int:
    """Load cookies from the snapshot into the fresh _context after respawn.
'''),
# C. attach_profile: merge the named JSON back after launch
(
'''    if set_default:
        bp.set_default_profile_name(name)
    info = _current_profile_info()
    return {"attached": True, "name": name, "dir": target, "cookies": bp.profile_cookie_count(target),
            "debug_port": info["debug_port"], "pid": info["pid"], "tabs": info["tabs"],
            "is_default": bp.read_default_profile_name() == name, "notes": notes}
''',
'''    imported = await _merge_named_cookie_json(name)
    if imported:
        notes.append(f"re-imported {imported} cookies the live jar lacked (profiles/{name}.cookies.json)")
    if set_default:
        bp.set_default_profile_name(name)
    info = _current_profile_info()
    return {"attached": True, "name": name, "dir": target, "cookies": bp.profile_cookie_count(target),
            "cookies_imported": imported,
            "debug_port": info["debug_port"], "pid": info["pid"], "tabs": info["tabs"],
            "is_default": bp.read_default_profile_name() == name, "notes": notes}
'''),
# D. save_profile: use the guarded writer
(
'''    if cookies is not None:
        cookie_json = os.path.join(bp.profiles_root(), f"{name}.cookies.json")
        try:
            with open(cookie_json, "w", encoding="utf-8") as fh:
                json.dump(cookies, fh)
        except OSError:
            cookie_json = None
''',
'''    if cookies is not None:
        cookie_json = bp.write_named_cookie_json(name, cookies)   # guarded: never clobbers a richer export
'''),
# E. list_profiles: show the durable JSON size per profile
(
'''    for it in items:
        it["is_current"] = bool(cur["dir"] and os.path.realpath(cur["dir"]) == it["dir"])
''',
'''    for it in items:
        it["is_current"] = bool(cur["dir"] and os.path.realpath(cur["dir"]) == it["dir"])
        cj = bp.named_cookie_json_path(it["name"])
        it["cookie_json"] = len(bp._read_json(cj, []) or []) if os.path.exists(cj) else None
'''),
]
patch(POOL, pool_pairs)
patch(SERVER, server_pairs)
import py_compile
py_compile.compile(POOL, doraise=True); py_compile.compile(SERVER, doraise=True); print("compile OK")
