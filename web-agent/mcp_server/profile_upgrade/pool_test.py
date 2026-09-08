import asyncio, json, os, sqlite3, sys, tempfile, time, urllib.request
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache")
os.environ["STEALTH_PROFILE_DIR"] = os.path.abspath("wa_cache/chrome_profile")
os.environ["BROWSER_VISIBLE"] = "0"; os.environ["BROWSER_CHANNEL"] = "chrome"; os.environ["BROWSER_ENGINE"] = "patchright"
sys.path.insert(0, os.path.abspath("wa_test"))
import anti_detection.browser_pool as bp
bp.HEADLESS = True
from anti_detection.browser_pool import BrowserPool
R = []
def ok(name, cond, extra=""): R.append((name, bool(cond))); print(("PASS " if cond else "FAIL ") + name, extra)

def fake_cookies_db(profile_dir, n):
    os.makedirs(os.path.join(profile_dir, "Default"), exist_ok=True)
    con = sqlite3.connect(os.path.join(profile_dir, "Default", "Cookies"))
    con.execute("create table if not exists cookies (host_key text, name text)")
    con.executemany("insert into cookies values (?,?)", [(f"h{i}", f"n{i}") for i in range(n)]); con.commit(); con.close()

async def main():
    root = bp.profiles_root()
    # --- resolution helpers (no browser) ---
    fake_cookies_db(os.path.join(root, "t1_old"), 5); fake_cookies_db(os.path.join(root, "t1_new"), 40)
    ok("resolve picks most cookies among t1_*", bp.resolve_named_profile("t1").endswith("t1_new"))
    fake_cookies_db(os.path.join(root, "t1"), 1)
    ok("resolve prefers exact profiles/<name>", os.path.basename(bp.resolve_named_profile("t1")) == "t1")
    ok("resolve unknown -> None", bp.resolve_named_profile("nope") is None)
    bp.set_default_profile_name("t1"); ok("default.json round-trip", bp.read_default_profile_name() == "t1"); bp.set_default_profile_name(None)
    # --- rescue instead of delete ---
    tmpd = tempfile.mkdtemp(prefix="stealth_profile_fallback_"); fake_cookies_db(tmpd, 25)
    bp._wipe_stale_fallback_profiles()
    rescued = [d for d in os.listdir(root) if d.startswith("rescued_")]
    ok("logged-in fallback profile rescued (not deleted)", rescued and not os.path.exists(tmpd), str(rescued))
    tmpd2 = tempfile.mkdtemp(prefix="stealth_profile_fallback_"); fake_cookies_db(tmpd2, 2)
    bp._wipe_stale_fallback_profiles(); ok("near-empty fallback profile still deleted", not os.path.exists(tmpd2))
    # --- launch 1: default resolution (explicit STEALTH_PROFILE_DIR) + debug port + registry + signin prefs ---
    pool = await BrowserPool.get()
    ok("BrowserPool.get() is a singleton", (await BrowserPool.get()) is pool)
    t0 = time.time(); ctx = await pool.create_persistent_context(); dt = time.time() - t0
    prof = pool._persistent_profile_dir; port = pool._debug_port
    ok("launched on explicit profile dir", prof and prof.endswith("chrome_profile"), f"{prof} in {dt:.1f}s")
    ok("debug port assigned", isinstance(port, int) and port > 0, str(port))
    try:
        ver = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5).read()); ok("debug port answers", True, ver.get("Browser"))
    except Exception as e: ok("debug port answers", False, str(e))
    reg = bp.registry().get(os.path.realpath(prof), {}); ok("registry has pid+port", reg.get("port") == port and isinstance(reg.get("pid"), int), str(reg))
    argv = bp.chrome_argv_for_pid(reg.get("pid") or -1)
    ok("chrome argv carries the port + mock keychain", f"--remote-debugging-port={port}" in argv and "--use-mock-keychain" in argv)
    prefs = json.load(open(os.path.join(prof, "Default", "Preferences")))
    ok("signin.allowed=false written", prefs.get("signin", {}).get("allowed") is False and prefs["signin"].get("allowed_on_next_startup") is False)
    page = await ctx.new_page(); await page.goto("data:text/html,<title>owner</title>x")
    # --- simulate a wedged driver: drop the ref WITHOUT closing, then attach over CDP ---
    pool._persistent_chrome_context = None
    ctx2 = await asyncio.wait_for(pool.attach_over_cdp(port, prof, "chrome_profile"), 20)
    titles = [await p.title() for p in ctx2.pages]
    ok("attach_over_cdp sees the owner's pages", "owner" in titles, str(titles))
    p2 = await ctx2.new_page(); await p2.goto("data:text/html,<title>via-attach</title>y")
    ok("attached client can drive it", "via-attach" in [await p.title() for p in ctx2.pages])
    ok("create_persistent_context now returns the attached ctx", (await pool.create_persistent_context()) is ctx2)
    # --- live-lock guard for a requested named profile ---
    pool._requested_profile_dir = prof; pool._requested_profile_name = "chrome_profile"
    pool._persistent_chrome_context = None
    try:
        await pool._ensure_persistent_chrome_context(); ok("live-locked requested profile raises", False)
    except RuntimeError as e: ok("live-locked requested profile raises", "locked by a live Chrome" in str(e))
    pool._persistent_chrome_context = ctx2
    await pool.stop()                      # disconnects attached client + stops playwright (kills launched Chrome)
    await asyncio.sleep(1.5)
    ok("after stop: chrome gone", bp.find_chrome_pid_for_profile(prof) is None)
    # --- launch 2: named profile via default.json, gates OFF ---
    fake_cookies_db(os.path.join(root, "work_t"), 3); bp.set_default_profile_name("work_t")
    os.environ["STEALTH_DEBUG_PORT"] = "0"; os.environ["STEALTH_BLOCK_CHROME_SIGNIN"] = "0"
    BrowserPool._instance = None
    pool = await BrowserPool.get(); ctx = await pool.create_persistent_context()
    prof2 = pool._persistent_profile_dir
    ok("default.json routes launch to profiles/work_t", os.path.basename(prof2) == "work_t", prof2)
    ok("STEALTH_DEBUG_PORT=0 -> no port", pool._debug_port is None and not any(a.startswith("--remote-debugging-port") for a in bp.chrome_argv_for_pid(bp.find_chrome_pid_for_profile(prof2) or -1)))
    prefs2 = json.load(open(os.path.join(prof2, "Default", "Preferences")))
    ok("STEALTH_BLOCK_CHROME_SIGNIN=0 -> signin pref untouched", "signin" not in prefs2 or prefs2["signin"].get("allowed") is not False)
    await pool.stop(); bp.set_default_profile_name(None)
    print("\nRESULT:", sum(1 for _, c in R if c), "/", len(R), "passed"); print("FAILED:", [n for n, c in R if not c] or "none")

asyncio.run(main())
