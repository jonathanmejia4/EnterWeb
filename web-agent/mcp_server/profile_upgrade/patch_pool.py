"""Apply the named-profile / registry / debug-port / attach upgrade to browser_pool.py (idempotent, asserted)."""
import sys
p = sys.argv[1]; s = open(p).read()
if "profiles_root()" in s and "attach_over_cdp" in s:
    print("already patched"); sys.exit(0)
def sub(old, new, n=1):
    global s
    assert s.count(old) == n, f"expected {n} match(es), got {s.count(old)}: {old[:80]!r}"
    s = s.replace(old, new)

# 1. imports
sub("import random\nimport sys\n", "import random\nimport sqlite3\nimport sys\nimport time\n")

# 2. _mark_profile_clean: create prefs for a fresh profile + block Chrome sign-in interception
sub('''    prefs_path = os.path.join(profile_dir, "Default", "Preferences")
    try:
        if not os.path.exists(prefs_path):
            return
        with open(prefs_path, "r", encoding="utf-8") as f:
            prefs = json.load(f)
        prefs.setdefault("profile", {})''',
'''    prefs_path = os.path.join(profile_dir, "Default", "Preferences")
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
            prefs.setdefault("signin", {})
            prefs["signin"]["allowed"] = False
            prefs["signin"]["allowed_on_next_startup"] = False
        prefs.setdefault("profile", {})''')

# 3. helpers block — inserted right before _mark_profile_clean
helpers = r'''
# ── Named profiles / launch registry / CDP attach (2026-09-03) ────────────────
# Per-directory named profiles live under <data_dir>/profiles/<name>/ so one workspace
# can hold isolated logins ("work", "school") and switch between them. Every launch also
# gets a loopback --remote-debugging-port and is recorded in profiles/registry.json so a
# wedged driver can be recovered by re-attaching over CDP (attach_pid). Everything here is
# additive: STEALTH_DEBUG_PORT=0 and STEALTH_BLOCK_CHROME_SIGNIN=0 restore the old launch
# byte-for-byte, and with no profiles/default.json the old profile resolution runs unchanged.
_PROFILE_COPY_EXCLUDES = ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort",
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


def profile_cookie_count(profile_dir: str) -> int:
    """Rows in Default/Cookies. Read-only (immutable URI) so a live Chrome is never disturbed.
    0 = none/absent, -1 = unreadable."""
    db = os.path.join(profile_dir, "Default", "Cookies")
    if not os.path.exists(db):
        return 0
    try:
        con = sqlite3.connect(f"file:{db}?immutable=1", uri=True)
        try:
            return int(con.execute("select count(*) from cookies").fetchone()[0])
        finally:
            con.close()
    except Exception:
        return -1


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
    """Copy a Chrome profile dir without locks/caches. dst is replaced if it exists."""
    import shutil as _shutil
    src, dst = os.path.realpath(src), os.path.abspath(dst)
    if src == dst:
        return
    if os.path.exists(dst):
        _shutil.rmtree(dst, ignore_errors=True)
    _shutil.copytree(src, dst, ignore=_shutil.ignore_patterns(*_PROFILE_COPY_EXCLUDES), symlinks=True)


def _iter_chrome_processes():
    """Yield (pid, argv list) for Chrome/Chromium MAIN processes (no --type= renderer/helper)."""
    try:
        import psutil  # type: ignore
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                argv = proc.info.get("cmdline") or []
            except Exception:
                continue
            if argv and "--user-data-dir=" in " ".join(argv) and not any(a.startswith("--type=") for a in argv):
                yield proc.info["pid"], argv
        return
    except ImportError:
        pass
    import subprocess as _sp
    try:
        out = _sp.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return
    for line in out.splitlines():
        line = line.strip()
        if "--user-data-dir=" not in line or "--type=" in line:
            continue
        pid_s, _, cmd = line.partition(" ")
        try:
            yield int(pid_s), cmd.split(" ")
        except ValueError:
            continue


def chrome_argv_for_pid(pid: int) -> list:
    for p, argv in _iter_chrome_processes():
        if p == int(pid):
            return list(argv)
    return []


def find_chrome_pid_for_profile(profile_dir: str) -> Optional[int]:
    want = os.path.realpath(profile_dir)
    for pid, argv in _iter_chrome_processes():
        for a in argv:
            if a.startswith("--user-data-dir=") and os.path.realpath(a.split("=", 1)[1]) == want:
                return pid
    return None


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


def record_launch(profile_dir: str, port: Optional[int], name: Optional[str]) -> dict:
    """Remember pid/port/name for a launched profile so attach_pid can find it later. Best-effort."""
    reg = registry()
    real = os.path.realpath(profile_dir)
    pid = None
    for _ in range(10):                      # Chrome's main pid appears within a moment of launch
        pid = find_chrome_pid_for_profile(real)
        if pid:
            break
        time.sleep(0.2)
    entry = {"pid": pid, "port": port, "name": name, "launched_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    reg[real] = entry
    try:
        _write_json_atomic(registry_path(), reg)
    except OSError as e:
        logger.debug("BrowserPool: registry write skipped (%s)", e)
    return entry


def _mark_profile_clean(profile_dir: str) -> None:'''
sub("\ndef _mark_profile_clean(profile_dir: str) -> None:", helpers)

# 4. rescue temp fallback profiles that hold real logins instead of deleting them
sub('''            try:
                if os.path.isdir(d) and _profile_lock_state(d) != "live":
                    _shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass''',
'''            try:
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
                pass''')

# 5. __init__ attributes
sub('''        self._persistent_chrome_context = None
        self._persistent_profile_dir: Optional[str] = None

    @classmethod''',
'''        self._persistent_chrome_context = None
        self._persistent_profile_dir: Optional[str] = None
        # Named-profile upgrade: a one-shot request set by attach_profile (consumed at launch),
        # the current profile's name + loopback debug port, and the CDP client when attached.
        self._requested_profile_dir: Optional[str] = None
        self._requested_profile_name: Optional[str] = None
        self._profile_name: Optional[str] = None
        self._debug_port: Optional[int] = None
        self._attached_browser = None

    @classmethod''')

# 6. stop(): disconnect an attached CDP client (never kills a browser we merely attached to)
sub('''            self._persistent_chrome_context = None

        if self._browser:
            try:
                await self._browser.close()''',
'''            self._persistent_chrome_context = None
        if self._attached_browser is not None:
            try:
                await self._attached_browser.close()   # connect_over_cdp: disconnects only
            except Exception as e:
                logger.warning(f"BrowserPool: Error disconnecting attached browser: {e}")
            self._attached_browser = None

        if self._browser:
            try:
                await self._browser.close()''')

# 7. profile resolution: requested → STEALTH_PROFILE_NAME → default.json → old behavior
sub('''        _explicit = os.getenv("STEALTH_PROFILE_DIR", "").strip()
        _pool_on = os.getenv("STEALTH_PROFILE_POOL", "1").strip().lower() not in (
            "0", "false", "no", "off")
        if _explicit or not _pool_on:''',
'''        profile_name: Optional[str] = None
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
                    f"(see SingletonLock); close it or attach_pid to it instead")
            logger.info("BrowserPool: using named profile %r at %s", profile_name, profile_dir)
        elif _explicit or not _pool_on:''')

# 8. debug port on the launch line
sub('''        launch_kwargs["args"] = list(launch_kwargs.get("args", [])) + ["--restore-last-session"]''',
'''        launch_kwargs["args"] = list(launch_kwargs.get("args", [])) + ["--restore-last-session"]
        debug_port: Optional[int] = None
        if _debug_port_enabled():
            # Loopback DevTools endpoint beside Patchright's pipe: lets attach_pid recover a
            # wedged driver by connect_over_cdp. Not visible to websites (verified: both transports
            # coexist; an attached client shares pages + cookies; detaching leaves the owner alive).
            debug_port = _free_port()
            launch_kwargs["args"].append(f"--remote-debugging-port={debug_port}")''')

# 9. after launch: remember + register
sub('''        self._persistent_chrome_context = context
        self._persistent_profile_dir = profile_dir
        self._started = True
        return context

    async def _create_context(''',
'''        self._persistent_chrome_context = context
        self._persistent_profile_dir = profile_dir
        self._profile_name = profile_name
        self._debug_port = debug_port
        self._started = True
        try:
            record_launch(profile_dir, debug_port, profile_name)
        except Exception as e:
            logger.debug("BrowserPool: record_launch skipped (%s)", e)
        return context

    async def attach_over_cdp(self, port: int, profile_dir: Optional[str] = None,
                              name: Optional[str] = None):
        """Adopt an already-running Chrome via its loopback DevTools port (the one we launched it
        with, see record_launch). Returns its default context, now stored as the persistent
        context so the normal MCP init path wires listeners onto it. We only ever DISCONNECT from
        a browser we attached to — never close it."""
        from anti_detection.browser_compat import async_playwright
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        browser = await self._playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{int(port)}")
        if not browser.contexts:
            try:
                await browser.close()
            except Exception:
                pass
            raise RuntimeError("attached browser exposes no contexts")
        context = browser.contexts[0]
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

    async def _create_context(''')

open(p, "w").write(s); print("browser_pool.py patched")
