"""End-to-end via a standalone patched server: attach_profile merges profiles/<name>.cookies.json into
the live jar, snapshots refresh the JSON, and a poorer jar never clobbers a richer JSON."""
import asyncio, json, os, sys, time
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
HERE = os.path.abspath("."); WA = os.path.join(HERE, "wa_test"); CACHE = os.path.join(HERE, "wa_cache6")
env = dict(os.environ); env.update({
    "ENTERJOBS_DATA_DIR": CACHE, "STEALTH_PROFILE_DIR": os.path.join(CACHE, "chrome_profile"),
    "BROWSER_VISIBLE": "0", "BROWSER_CHANNEL": "chrome", "BROWSER_ENGINE": "patchright", "SNAPSHOT_V2": "1",
    "ARSENAL_LOCAL": "1", "ARSENAL_DB": os.path.join(CACHE, "arsenal.db"), "ARSENAL_MD": os.path.join(CACHE, "arsenal.md"),
})
R = []
def ok(name, cond, extra=""): R.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, str(extra)[:200])
def data(res):
    if hasattr(res, "data") and res.data is not None: return res.data
    for c in getattr(res, "content", []) or []:
        t = getattr(c, "text", None)
        if t:
            try: return json.loads(t)
            except Exception: return t
    return res
async def main():
    os.makedirs(os.path.join(CACHE, "profiles", "t3"), exist_ok=True)
    cj = os.path.join(CACHE, "profiles", "t3.cookies.json")
    json.dump([{"name": "probe_saved", "value": "1", "domain": "example.com", "path": "/", "expires": 4102444800, "httpOnly": False, "secure": False, "sameSite": "Lax"}], open(cj, "w"))
    t = PythonStdioTransport(script_path=os.path.join(WA, "mcp_server", "launch.py"), env=env, python_cmd=sys.executable)
    async with Client(t, timeout=180) as c:
        d = data(await c.call_tool("attach_profile", {"name": "t3"}))
        ok("attach_profile t3 launches and merges the saved cookie", d.get("attached") and d.get("cookies_imported") == 1, f"imported={d.get('cookies_imported')} notes={d.get('notes')}")
        d = data(await c.call_tool("cookie_export", {}))
        names = [x["name"] for x in d.get("cookies", [])]
        ok("saved cookie is in the live jar", "probe_saved" in names, names)
        saved = json.load(open(cj)); ok("cookie_export refreshed t3.cookies.json (mode 600)", any(x["name"] == "probe_saved" for x in saved) and (os.name == "nt" or oct(os.stat(cj).st_mode & 0o777) == "0o600"), f"{len(saved)} entries")  # NTFS has no POSIX mode bits
        d = data(await c.call_tool("list_profiles", {}))
        ok("list_profiles reports cookie_json count", any(p["name"] == "t3" and p.get("cookie_json") == len(saved) for p in d["profiles"]), [(p["name"], p.get("cookie_json")) for p in d["profiles"]])
        # guard: a richer JSON must survive a snapshot from a poorer jar
        big = [{"name": f"c{i}", "value": "v", "domain": "example.com", "path": "/", "expires": 4102444800, "httpOnly": False, "secure": False, "sameSite": "Lax"} for i in range(36)]
        json.dump(big, open(cj, "w"))
        d = data(await c.call_tool("stealth_navigate", {"url": "data:text/html,<title>snap</title>x"}))
        await asyncio.sleep(1)
        ok("snapshot from a 1-cookie jar did NOT clobber the 36-entry JSON", len(json.load(open(cj))) == 36, f"{len(json.load(open(cj)))} entries")
        # second attach on the same profile: merge brings the 36 back into the jar without touching probe_saved
        d = data(await c.call_tool("attach_profile", {"name": "t3"})); ok("attach_profile already_current short-circuits", d.get("already_current") is True, d)
        os.makedirs(os.path.join(CACHE, "profiles", "t4"), exist_ok=True)
        d = data(await c.call_tool("attach_profile", {"name": "t4"})); ok("switch to t4 (no JSON) imports nothing", d.get("attached") and d.get("cookies_imported") == 0, d.get("notes"))
        t0 = time.time(); d = data(await c.call_tool("attach_profile", {"name": "t3"})); ok("back to t3: merge restores the 36 the jar lacked", d.get("attached") and d.get("cookies_imported") == 36, f"imported={d.get('cookies_imported')} in {time.time()-t0:.1f}s")
        d = data(await c.call_tool("cookie_export", {})); ok("live jar now has probe_saved + c0..c35", sum(1 for x in d.get("cookies", []) if x["name"].startswith("c")) == 36 and any(x["name"] == "probe_saved" for x in d.get("cookies", [])), d.get("count"))
        d = data(await c.call_tool("close_browser", {})); ok("close_browser", d.get("closed") is not False, d)
    print("RESULT:", sum(R), "/", len(R))
asyncio.run(main())
