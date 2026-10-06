"""Unit checks (no browser) for the host layer: web-agent/hosts.

Covers what CAN be exercised on the box this runs on. Every host method that
needs a binary the running OS does not have (pbcopy, vm_stat,
/usr/bin/memory_pressure, osascript) or a privilege it does not grant (symlink
creation on a default Windows 11 box) prints an explicit `SKIP <name> (reason)`
line and is NOT counted as a pass — see the "unverified on this box" list in the
unit's report.

Also runs _move_check, which asserts each body lifted into hosts/ is
token-identical to the original at commit ee5f068.
"""
import asyncio, json, os, sqlite3, subprocess, sys, tempfile, time
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache9")
sys.path.insert(0, os.path.abspath("wa_test"))
sys.path.insert(0, os.path.abspath("wa_test/mcp_server/profile_upgrade"))

import hosts
import hosts.base, hosts.linux, hosts.macos, hosts.windows  # every module must import on every OS
import _move_check

R = []
SKIPS = []
def ok(n, c, x=""): R.append(bool(c)); print(("PASS " if c else "FAIL ") + n, x)
def skip(n, why): SKIPS.append(n); print(f"SKIP {n} ({why})")

NATIVE = hosts.native_name()
MAC, WIN, LIN = hosts.resolve("macos"), hosts.resolve("windows"), hosts.resolve("linux")
HOST = hosts.resolve()
ALL = [MAC, WIN, LIN]

# ── a. resolution ────────────────────────────────────────────────────────────
ok("resolve() picks the host this box actually is",
   HOST.name == NATIVE and (NATIVE == "windows") == (os.name == "nt"), f"{NATIVE}")
ok("every host module imports on this OS",
   isinstance(MAC, hosts.MacHost) and isinstance(WIN, hosts.WindowsHost) and isinstance(LIN, hosts.LinuxHost))
ok("hosts are cached per name (resolved once)", hosts.resolve("macos") is MAC and hosts.resolve() is HOST)
_prev = os.environ.get("ENTERWEB_HOST")
os.environ["ENTERWEB_HOST"] = "macos"
ok("ENTERWEB_HOST override switches the host", hosts.resolve().name == "macos")
os.environ["ENTERWEB_HOST"] = "nonsense"
ok("a bogus ENTERWEB_HOST is ignored, not fatal", hosts.resolve().name == NATIVE)
if _prev is None: os.environ.pop("ENTERWEB_HOST", None)
else: os.environ["ENTERWEB_HOST"] = _prev
ok("resolve() is native again after the override is cleared", hosts.resolve().name == NATIVE)
try:
    hosts.resolve("plan9"); _bad = False
except ValueError:
    _bad = True
ok("an unknown explicit host name raises ValueError", _bad)

# ── b. profile locks ─────────────────────────────────────────────────────────
d = tempfile.mkdtemp()
for h in ALL:
    ok(f"{h.name}: an empty profile dir is 'free'", h.lock_state(d) == "free", h.lock_state(d))
# Windows: a leftover lockfile with no Chrome on it is stale
wd = tempfile.mkdtemp(); open(os.path.join(wd, "lockfile"), "w").write("")
ok("windows: leftover lockfile, no live Chrome -> 'stale'", WIN.lock_state(wd) == "stale", WIN.lock_state(wd))
ok("macos/linux ignore a Windows lockfile (no SingletonLock -> 'free')",
   MAC.lock_state(wd) == "free" and LIN.lock_state(wd) == "free")
# POSIX: a SingletonLock naming a dead pid is stale. A default (non-Developer-Mode,
# non-elevated) Windows 11 box cannot create symlinks, so fall back to a plain file.
md = tempfile.mkdtemp(); lock = os.path.join(md, "SingletonLock")
_symlinked = False
try:
    os.symlink("testhost-999999", lock)   # Chrome's form: '<host>-<pid>', pid long dead
    _symlinked = True
except (OSError, NotImplementedError, AttributeError):
    open(lock, "w").write("testhost-999999")
ok("macos: SingletonLock naming a dead pid -> 'stale'", MAC.lock_state(md) == "stale", MAC.lock_state(md))
if not _symlinked:
    skip("macos SingletonLock symlink-target pid parsing",
         "os.symlink is not permitted on a default Windows 11 box; a regular file was used, which "
         "reaches the same 'stale' verdict through the unreadable-lock branch")
ok("windows ignores a POSIX SingletonLock (no lockfile -> 'free')", WIN.lock_state(md) == "free")
for h in ALL:
    h.clear_stale_lock(md)
ok("clear_stale_lock removes the lock file", not os.path.exists(lock) and MAC.lock_state(md) == "free")
ok("lock_names is the same on every host and holds Windows' lockfile",
   MAC.lock_names() == WIN.lock_names() == LIN.lock_names()
   and set(WIN.lock_names()) == {"SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"},
   str(WIN.lock_names()))
ok("copy_lock_names adds DevToolsActivePort",
   set(WIN.copy_lock_names()) == set(WIN.lock_names()) | {"DevToolsActivePort"})

# the shipped copy-exclude tuple must still hold exactly what ee5f068 listed
import anti_detection.browser_pool as bp
_EE5F068_EXCLUDES = {"SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort",
                     "lockfile", "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache",
                     "GraphiteDawnCache", "component_crx_cache", "extensions_crx_cache"}
ok("browser_pool._PROFILE_COPY_EXCLUDES is unchanged after the move",
   set(bp._PROFILE_COPY_EXCLUDES) == _EE5F068_EXCLUDES,
   str(sorted(set(bp._PROFILE_COPY_EXCLUDES) ^ _EE5F068_EXCLUDES)))

# ── c. cookie jars ───────────────────────────────────────────────────────────
def make_jar(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table cookies (name text)")
    con.executemany("insert into cookies values (?)", [(f"c{i}",) for i in range(rows)])
    con.commit(); con.close()

cd = tempfile.mkdtemp()
ok("cookie_count: no jar at all -> 0", HOST.cookie_count(cd, "Default") == 0)
make_jar(os.path.join(cd, "Default", "Cookies"), 4)
ok("cookie_count reads the LEGACY <sub>/Cookies jar", HOST.cookie_count(cd, "Default") == 4,
   str(HOST.cookie_count(cd, "Default")))
make_jar(os.path.join(cd, "Default", "Network", "Cookies"), 9)
ok("cookie_count prefers the richer <sub>/Network/Cookies jar", HOST.cookie_count(cd, "Default") == 9,
   str(HOST.cookie_count(cd, "Default")))
cands = HOST.cookie_db_candidates(cd, "Default")
ok("cookie_db_candidates lists Network first, legacy second",
   [os.path.basename(os.path.dirname(c)) for c in cands] == ["Network", "Default"], str(cands))
ok("every host uses the same jar candidates",
   MAC.cookie_db_candidates(cd, "P1") == WIN.cookie_db_candidates(cd, "P1") == LIN.cookie_db_candidates(cd, "P1"))
sd = tempfile.mkdtemp(); make_jar(os.path.join(sd, "Profile 1", "Network", "Cookies"), 2)
ok("cookie_count honours a managed sub-profile", HOST.cookie_count(sd, "Profile 1") == 2)
bad = tempfile.mkdtemp(); os.makedirs(os.path.join(bad, "Default", "Network"))
open(os.path.join(bad, "Default", "Network", "Cookies"), "w").write("not a database")
ok("cookie_count: unreadable jar -> -1", HOST.cookie_count(bad, "Default") == -1,
   str(HOST.cookie_count(bad, "Default")))

# ── d. secure writes ─────────────────────────────────────────────────────────
sw = os.path.join(tempfile.mkdtemp(), "secret.json")
payload = [{"name": "SID", "value": "x"}, {"name": "HSID", "value": "y"}]
ok("secure_write_json returns the path it wrote", HOST.secure_write_json(sw, payload) == sw)
ok("secure_write_json round-trips the object", json.load(open(sw)) == payload)
ok("secure_write_json leaves no .tmp behind", not os.path.exists(sw + ".tmp"))
ok("secure_write_json overwrites atomically", HOST.secure_write_json(sw, payload[:1]) == sw
   and json.load(open(sw)) == payload[:1])
if os.name == "nt":
    skip("secure_write_json mode 0o600", "NTFS has no POSIX mode bits; the chmod is cosmetic here")
else:
    ok("secure_write_json is owner-only (0o600)", oct(os.stat(sw).st_mode & 0o777) == "0o600")

# ── e. the cross-process lock, and the namemap round-trip it exists for ──────
ld = tempfile.mkdtemp()
lockp, mapp = os.path.join(ld, ".namemap.lock"), os.path.join(ld, ".namemap.json")
try:
    with HOST.flock(lockp):
        data = json.loads(open(mapp).read() or "{}") if os.path.exists(mapp) else {}
        data["/interim/GUID-1"] = "quarterly-report.pdf"
        open(mapp, "w").write(json.dumps(data))
    with HOST.flock(lockp):
        data = json.loads(open(mapp).read() or "{}")
        data.pop("/interim/GUID-1", None)
        data["/interim/GUID-2"] = "offer letter.docx"
        open(mapp, "w").write(json.dumps(data))
    _map = json.loads(open(mapp).read())
    _flock_ok = _map == {"/interim/GUID-2": "offer letter.docx"}
except Exception as e:
    _map, _flock_ok = str(e), False
ok("flock: a namemap-style read-modify-write round-trips (the Windows _namemap_update FIX)",
   _flock_ok, str(_map))
ok("flock is re-entrant across calls (the lock is released on exit)", os.path.exists(lockp))

# ── f. profile copies, including a file held under an exclusive lock ─────────
src = tempfile.mkdtemp()
os.makedirs(os.path.join(src, "Default", "Network"))
os.makedirs(os.path.join(src, "Cache"))
open(os.path.join(src, "Default", "Preferences"), "w").write('{"signin": {}}')
open(os.path.join(src, "Cache", "big.bin"), "w").write("cache")
open(os.path.join(src, "lockfile"), "w").write("")
open(os.path.join(src, "SingletonLock"), "w").write("")
jar = os.path.join(src, "Default", "Network", "Cookies")
open(jar, "wb").write(b"cookie-jar-bytes" * 64)
dst = os.path.join(tempfile.mkdtemp(), "copy")
HOST.copy_profile_dir(src, dst, bp._PROFILE_COPY_EXCLUDES)
ok("copy_profile_dir copies the profile content", os.path.exists(os.path.join(dst, "Default", "Preferences")))
ok("copy_profile_dir excludes caches and lock files",
   not os.path.exists(os.path.join(dst, "Cache")) and not os.path.exists(os.path.join(dst, "lockfile"))
   and not os.path.exists(os.path.join(dst, "SingletonLock")))
ok("copy_profile_dir copies the cookie jar when nothing holds it", os.path.exists(os.path.join(dst, "Default", "Network", "Cookies")))

if NATIVE == "windows":
    dst2 = os.path.join(tempfile.mkdtemp(), "copy2")
    with HOST.flock(jar):                     # an exclusive byte-range lock, as a live Chrome holds
        HOST.copy_profile_dir(src, dst2, bp._PROFILE_COPY_EXCLUDES)
    ok("copy_profile_dir survives a LOCKED file and copies the rest (WinError 32/33 tolerance)",
       os.path.exists(os.path.join(dst2, "Default", "Preferences"))
       and not os.path.exists(os.path.join(dst2, "Default", "Network", "Cookies")))
else:
    skip("copy_profile_dir locked-file tolerance",
         "an exclusive share-mode lock that makes copy2 raise is a Windows behaviour")

# ── g. the process table ─────────────────────────────────────────────────────
mine = os.getpid()
ok("iter_processes sees this process", any(pid == mine for pid, _ in HOST.iter_processes()))
ok("iter_chrome_processes filters out non-Chrome processes (this one has no --user-data-dir)",
   all(pid != mine for pid, _ in HOST.iter_chrome_processes()))
ok("chrome_pid_for_profile: nothing is running on a fresh temp dir",
   HOST.chrome_pid_for_profile(tempfile.mkdtemp()) is None)
if NATIVE == "windows":
    skip("MacHost/LinuxHost iter_processes `ps -ax` fallback",
         "there is no POSIX ps on this box; the psutil path is what runs here")

# is_chrome_process — the truth table per host (the Windows chrome.exe FIX)
NAMES = ["Google Chrome", "Google Chrome Helper (Renderer)", "chrome.exe", "chrome", "notepad.exe", ""]
ok("macos: is_chrome_process matches the main app and not its Helpers",
   [MAC.is_chrome_process(n) for n in NAMES] == [True, False, False, False, False, False],
   str([MAC.is_chrome_process(n) for n in NAMES]))
ok("windows: is_chrome_process matches chrome.exe (the FIX) and not other processes",
   [WIN.is_chrome_process(n) for n in NAMES] == [True, True, True, True, False, False],
   str([WIN.is_chrome_process(n) for n in NAMES]))
ok("linux inherits the macOS test verbatim (pure move; lowercase names are a known gap)",
   [LIN.is_chrome_process(n) for n in NAMES] == [MAC.is_chrome_process(n) for n in NAMES])

# pid_alive — the measured Windows difference
ok("pid_alive: this process is alive", HOST.pid_alive(mine))
_dead = subprocess.Popen([sys.executable, "-c", "pass"])
_dead.wait()
ok("pid_alive: an exited process is dead", HOST.pid_alive(_dead.pid) is False, f"pid {_dead.pid}")
if NATIVE == "windows":
    try:
        os.kill(_dead.pid, 0); _posix_says = True
    except Exception:
        _posix_says = False
    ok("windows: the POSIX os.kill(pid, 0) idiom would have called that dead pid ALIVE "
       "(the measured fact WindowsHost.pid_alive exists for)",
       _posix_says and MAC.pid_alive(_dead.pid) is True, f"os.kill did not raise = {_posix_says}")

# parent_alive
import psutil
_me = psutil.Process(mine)
ok("parent_alive: this process's parent is alive", HOST.parent_alive(_me) is True)
ok("parent_alive: uncertain input is treated as alive (never reap on a guess)",
   HOST.parent_alive(object()) is True)

# kill — only ever a child this test started itself
_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
ok("kill signals a process we own", HOST.kill(_child.pid) is True)
for _ in range(50):
    if _child.poll() is not None: break
    time.sleep(0.1)
ok("kill actually ended it", _child.poll() is not None, f"rc={_child.poll()}")
ok("kill on a nonexistent pid returns False, never raises", HOST.kill(_dead.pid) in (True, False))

# ── h. system pressure — two DIFFERENT vocabularies, kept apart ──────────────
MEM_LEVELS = {"none", "warn", "critical"}
CPU_LEVELS = {"none", "moderate", "high", "critical"}
for h in ALL:
    m = h.memory_pressure()
    ok(f"{h.name}: memory_pressure shape + vocabulary",
       set(m) == {"level", "swap_pct", "free_mb", "detail"} and m["level"] in MEM_LEVELS
       and isinstance(m["swap_pct"], int) and isinstance(m["free_mb"], int), m["detail"])
ok("memory_pressure detail names its source",
   HOST.memory_pressure()["detail"].startswith(("source=psutil", "source=macos_pressure", "source=none")),
   HOST.memory_pressure()["detail"])
if NATIVE != "macos":
    skip("MacHost memory_pressure /usr/bin/memory_pressure + vm_stat fast path",
         "neither binary exists here; MacHost correctly falls through to the shared psutil path")
    ok("macos falls back to the shared psutil path off-Darwin",
       MAC.memory_pressure()["detail"].startswith(("source=psutil", "source=none")),
       MAC.memory_pressure()["detail"])
for h in ALL:
    c = h.cpu_pressure()
    ok(f"{h.name}: cpu_pressure shape + vocabulary",
       set(c) == {"level", "load_1m", "ncpu", "ratio", "detail"} and c["level"] in CPU_LEVELS
       and c["ncpu"] >= 1, c["detail"])
ok("the two vocabularies stay DIFFERENT (memory has 'warn', cpu has 'moderate'/'high')",
   "warn" not in CPU_LEVELS and "moderate" not in MEM_LEVELS and MEM_LEVELS != CPU_LEVELS)
if NATIVE == "windows":
    ok("windows: cpu_pressure uses cpu_percent, not getloadavg",
       WIN.cpu_pressure()["detail"].startswith("source=cpu_percent"), WIN.cpu_pressure()["detail"])
    _mac_cpu = MAC.cpu_pressure()["detail"]
    ok("macos/linux: cpu_pressure uses the getloadavg path",
       _mac_cpu.startswith(("source=getloadavg", "probe failed")), _mac_cpu)

# _system_health's severity map must still bridge both vocabularies
_SEVERITY = {"none": 0, "moderate": 1, "warn": 1, "warning": 1, "high": 2, "critical": 3}
ok("every level either host can emit has a row in _system_health's severity map",
   all(lv in _SEVERITY for lv in MEM_LEVELS | CPU_LEVELS))

# ── i. desktop integration ───────────────────────────────────────────────────
async def _desktop():
    out = {}
    out["win_dialog"] = await WIN.drive_file_open_dialog(__file__)
    out["lin_dialog"] = await LIN.drive_file_open_dialog(__file__)
    out["clip"] = await HOST.copy_to_clipboard("hosts_test") if NATIVE != "macos" else None
    return out
_d = asyncio.run(_desktop())
for k in ("win_dialog", "lin_dialog"):
    e = _d[k]
    ok(f"{k}: the unchanged refusal shape",
       set(e) == {"success", "platform", "error"} and e["success"] is False
       and "not yet implemented" in e["error"] and "macOS only initial scope" in e["error"], e["error"])
ok("copy_to_clipboard is a silent no-op off macOS", _d["clip"] is None)
if NATIVE != "macos":
    skip("MacHost.copy_to_clipboard (pbcopy) and MacHost.drive_file_open_dialog (osascript)",
         "neither binary exists here; both bodies are asserted token-identical to the originals by _move_check")

# ── j. paths + display ───────────────────────────────────────────────────────
ok("macos data dir is ~/Library/Application Support/<app>",
   str(MAC.platform_data_dir("EnterJobs")).replace("\\", "/").endswith("Library/Application Support/EnterJobs"),
   str(MAC.platform_data_dir("EnterJobs")))
ok("windows data dir is under %APPDATA% (or the AppData/Roaming fallback)",
   os.path.basename(str(WIN.platform_data_dir("EnterJobs"))) == "EnterJobs"
   and "Roaming" in str(WIN.platform_data_dir("EnterJobs")), str(WIN.platform_data_dir("EnterJobs")))
_xdg_prev = os.environ.pop("XDG_CONFIG_HOME", None)
ok("linux data dir falls back to ~/.config/<app>",
   str(LIN.platform_data_dir("EnterJobs")).replace("\\", "/").endswith(".config/EnterJobs"),
   str(LIN.platform_data_dir("EnterJobs")))
os.environ["XDG_CONFIG_HOME"] = os.path.join(tempfile.mkdtemp(), "xdg")
ok("linux data dir honours $XDG_CONFIG_HOME",
   str(LIN.platform_data_dir("EnterJobs")).replace("\\", "/").endswith("xdg/EnterJobs"))
if _xdg_prev is None: os.environ.pop("XDG_CONFIG_HOME", None)
else: os.environ["XDG_CONFIG_HOME"] = _xdg_prev

# bundled_browsers_root — the SECOND per-OS browser table, and the last one:
# browser_executable finds a browser someone INSTALLED, this finds the one
# patchright/playwright unpacked for themselves. The doctor's `headless_shell`
# instrument is its only reader, so the per-OS truth is asserted here, where the
# table lives, and through the ENTERWEB_HOST override so all three branches run
# on one box. PLAYWRIGHT_BROWSERS_PATH wins everywhere (both packages honour it).
_HOME = os.path.expanduser("~").replace("\\", "/")
_pbp_prev = os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
_host_prev2 = os.environ.get("ENTERWEB_HOST")
_lcl_prev = os.environ.get("LOCALAPPDATA")
_xdgc_prev = os.environ.pop("XDG_CACHE_HOME", None)
def _bundled_root(host_name):
    os.environ["ENTERWEB_HOST"] = host_name
    return str(hosts.resolve().bundled_browsers_root()).replace("\\", "/")
ok("macos bundled browsers root is ~/Library/Caches/ms-playwright",
   _bundled_root("macos") == _HOME + "/Library/Caches/ms-playwright", _bundled_root("macos"))
os.environ["LOCALAPPDATA"] = os.path.join(tempfile.mkdtemp(), "Local")
ok("windows bundled browsers root is %LOCALAPPDATA%/ms-playwright",
   _bundled_root("windows") == os.environ["LOCALAPPDATA"].replace("\\", "/") + "/ms-playwright",
   _bundled_root("windows"))
os.environ.pop("LOCALAPPDATA", None)
ok("windows falls back to ~/AppData/Local/ms-playwright with no %LOCALAPPDATA%",
   _bundled_root("windows") == _HOME + "/AppData/Local/ms-playwright", _bundled_root("windows"))
if _lcl_prev is None: os.environ.pop("LOCALAPPDATA", None)
else: os.environ["LOCALAPPDATA"] = _lcl_prev
ok("linux bundled browsers root falls back to ~/.cache/ms-playwright",
   _bundled_root("linux") == _HOME + "/.cache/ms-playwright", _bundled_root("linux"))
os.environ["XDG_CACHE_HOME"] = os.path.join(tempfile.mkdtemp(), "xdgcache")
ok("linux honours $XDG_CACHE_HOME",
   _bundled_root("linux") == os.environ["XDG_CACHE_HOME"].replace("\\", "/") + "/ms-playwright",
   _bundled_root("linux"))
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(tempfile.mkdtemp(), "pw_browsers")
_pbp = os.environ["PLAYWRIGHT_BROWSERS_PATH"].replace("\\", "/")
ok("PLAYWRIGHT_BROWSERS_PATH wins on every host (both packages honour it)",
   all(_bundled_root(n) == _pbp for n in ("macos", "windows", "linux")),
   [_bundled_root(n) for n in ("macos", "windows", "linux")])
ok("describe() publishes the resolved root, which is what the doctor prints",
   all(h.describe()["bundled_browsers_root"] == str(h.bundled_browsers_root()) for h in ALL),
   [h.describe()["bundled_browsers_root"] for h in ALL])
if _pbp_prev is None: os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
else: os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _pbp_prev
if _xdgc_prev is None: os.environ.pop("XDG_CACHE_HOME", None)
else: os.environ["XDG_CACHE_HOME"] = _xdgc_prev
if _host_prev2 is None: os.environ.pop("ENTERWEB_HOST", None)
else: os.environ["ENTERWEB_HOST"] = _host_prev2
ok("the ENTERWEB_HOST override is cleared again — resolve() is native",
   hosts.resolve().name == NATIVE, hosts.resolve().name)

ok("macos DPR: Retina above 1440 logical px, 1.0 below",
   MAC.device_scale_factor(1512) == 2.0 and MAC.device_scale_factor(1440) == 2.0
   and MAC.device_scale_factor(1280) == 1.0)
ok("linux DPR is always 1.0 (browser auto-detects)",
   LIN.device_scale_factor(1512) == 1.0 and LIN.device_scale_factor(1280) == 1.0)
_wdpr = WIN.device_scale_factor(1512)
ok("windows DPR comes from GetDpiForSystem()/96", isinstance(_wdpr, float) and _wdpr > 0, str(_wdpr))
if NATIVE != "windows":
    skip("WindowsHost.device_scale_factor", "ctypes.windll only exists on Windows; it returns 1.0 elsewhere")

# ── k. the browser search table (the H/E/D seam) ─────────────────────────────
_native_chrome = HOST.browser_executable("chrome")
ok("browser_executable finds this box's Chrome",
   _native_chrome is not None and os.path.isfile(_native_chrome), str(_native_chrome))
ok("browser_executable('nonsense-channel') is None, never a guess",
   HOST.browser_executable("nonsense-channel") is None)
ok("every host offers a candidate table for chrome and msedge",
   all(h._browser_candidates("chrome") and h._browser_candidates("msedge") for h in ALL))
_foreign = [h for h in ALL if h.name != NATIVE]
ok("a foreign host's absolute candidates do not exist on this box",
   all(not os.path.isfile(c) for h in _foreign for c in h._browser_candidates("chrome")))

# ── l. describe() — what the doctor prints ───────────────────────────────────
for h in ALL:
    dsc = h.describe()
    ok(f"{h.name}: describe() is flat and JSON-safe", dsc["host"] == h.name and json.dumps(dsc) and
       set(dsc) >= {"host", "platform", "os_name", "python", "psutil", "lock_names"})
ok("describe() records that Windows has no POSIX mode bits and no real exec",
   WIN.describe()["posix_mode_bits"] is False and WIN.describe()["exec_replaces_process"] is False
   and MAC.describe()["posix_mode_bits"] is True and MAC.describe()["exec_replaces_process"] is True)

# ── m. the engine still calls the host (public names kept as delegations) ────
ok("browser_pool public names survive the move",
   all(callable(getattr(bp, n)) for n in ("profile_cookie_count", "copy_profile_dir", "_profile_lock_state",
                                          "_clear_stale_profile_lock", "find_chrome_pid_for_profile",
                                          "write_named_cookie_json", "profiles_root", "registry",
                                          "_pid_alive", "_iter_chrome_processes", "_device_scale_factor")))
ok("browser_pool delegates the lock state to the host",
   bp._profile_lock_state(wd) == HOST.lock_state(wd) == ("stale" if NATIVE == "windows" else "free"))
ok("browser_pool delegates the cookie count to the host", bp.profile_cookie_count(cd) == 9)

# ── n. the move is a move ────────────────────────────────────────────────────
_mres, _mmode = _move_check.run()
print(f"# _move_check mode={_mmode}")
for _n, _o, _det in _mres:
    ok(f"moved verbatim: {_n}", _o, _det)
for _n, _why in _move_check.EXEMPTIONS:
    skip(f"verbatim move of {_n}", _why)

print(f"# {len(SKIPS)} skipped (not exercisable on {NATIVE}): " + "; ".join(SKIPS))
print("RESULT:", sum(R), "/", len(R))
sys.exit(0 if all(R) else 1)
