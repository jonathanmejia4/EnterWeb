import asyncio, json, os, sys
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache3"); os.environ["STEALTH_PROFILE_DIR"] = os.path.abspath("wa_cache3/chrome_profile")
os.environ["BROWSER_VISIBLE"] = "0"; os.environ["BROWSER_CHANNEL"] = "chrome"; os.environ["BROWSER_ENGINE"] = "patchright"
sys.path.insert(0, os.path.abspath("wa_test")); import anti_detection.browser_pool as bp; bp.HEADLESS = True
from anti_detection.browser_pool import BrowserPool
async def main():
    R = []
    def ok(n, c, x=""): R.append(c); print(("PASS " if c else "FAIL ") + n, x)
    # 1. force a launch on "Profile 1" (simulates what Chrome's managed flow leaves behind), set a cookie, close
    os.environ["STEALTH_PROFILE_DIRECTORY"] = "Profile 1"
    pool = await BrowserPool.get(); ctx = await pool.create_persistent_context()
    udd = pool._persistent_profile_dir
    argv = bp.chrome_argv_for_pid(bp.find_chrome_pid_for_profile(udd) or -1)
    ok("explicit STEALTH_PROFILE_DIRECTORY lands in argv", "--profile-directory=Profile 1" in argv)
    await ctx.add_cookies([{"name": "probe", "value": "42", "domain": "example.com", "path": "/", "expires": 4102444800}])
    pg = await ctx.new_page(); await pg.goto("https://example.com/", wait_until="domcontentloaded")
    await asyncio.sleep(1.5)
    await pool.stop(); await asyncio.sleep(1.5)
    ok("Profile 1 dir + cookies exist on disk", os.path.isdir(os.path.join(udd, "Profile 1")) and bp.profile_cookie_count(udd) >= 1, f"count={bp.profile_cookie_count(udd)} detect={bp.detect_profile_directory(udd)}")
    # 2. relaunch with NO override: auto-detect must pick Profile 1 and the cookie must be there
    os.environ.pop("STEALTH_PROFILE_DIRECTORY", None); BrowserPool._instance = None
    pool = await BrowserPool.get(); ctx = await pool.create_persistent_context()
    argv = bp.chrome_argv_for_pid(bp.find_chrome_pid_for_profile(udd) or -1)
    ok("auto-detect relaunches on Profile 1", "--profile-directory=Profile 1" in argv and pool._profile_directory == "Profile 1")
    names = [c["name"] for c in await ctx.cookies()]
    ok("cookie set in Profile 1 survives the relaunch", "probe" in names, str(names))
    reg = bp.registry().get(os.path.realpath(udd), {}); ok("registry records profile_directory", reg.get("profile_directory") == "Profile 1", str(reg))
    prefs = json.load(open(os.path.join(udd, "Profile 1", "Preferences"))); ok("signin block written into the sub-profile too", prefs.get("signin", {}).get("allowed") is False)
    await pool.stop(); await asyncio.sleep(1)
    # 3. gate off -> plain Default again
    os.environ["STEALTH_AUTO_PROFILE_DIRECTORY"] = "0"; BrowserPool._instance = None
    pool = await BrowserPool.get(); ctx = await pool.create_persistent_context()
    argv = bp.chrome_argv_for_pid(bp.find_chrome_pid_for_profile(udd) or -1)
    ok("STEALTH_AUTO_PROFILE_DIRECTORY=0 -> no --profile-directory", not any(a.startswith("--profile-directory") for a in argv))
    await pool.stop()
    print("RESULT:", sum(R), "/", len(R))
asyncio.run(main())
