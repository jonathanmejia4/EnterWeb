import asyncio, json, os, sys, time
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
HERE = os.path.abspath("."); WA = os.path.join(HERE, "wa_test"); CACHE = os.path.join(HERE, "wa_cache2")
env = dict(os.environ); env.update({
    "ENTERJOBS_DATA_DIR": CACHE, "STEALTH_PROFILE_DIR": os.path.join(CACHE, "chrome_profile"),
    "BROWSER_VISIBLE": "0", "BROWSER_CHANNEL": "chrome", "BROWSER_ENGINE": "patchright", "SNAPSHOT_V2": "1",
    "ARSENAL_LOCAL": "1", "ARSENAL_DB": os.path.join(CACHE, "arsenal.db"), "ARSENAL_MD": os.path.join(CACHE, "arsenal.md"),
})
R = []
def ok(name, cond, extra=""): R.append((name, bool(cond))); print(("PASS " if cond else "FAIL ") + name, (str(extra)[:220]))
def data(res):
    # fastmcp CallToolResult -> dict
    if hasattr(res, "data") and res.data is not None: return res.data
    if hasattr(res, "content"):
        for c in res.content:
            t = getattr(c, "text", None)
            if t:
                try: return json.loads(t)
                except Exception: return t
    return res
async def main():
    t = PythonStdioTransport(script_path=os.path.join(WA, "mcp_server", "launch.py"), env=env, python_cmd=sys.executable)
    async with Client(t, timeout=180) as c:
        tools = {x.name for x in await c.list_tools()}
        ok("new tools registered", {"list_profiles","attach_profile","save_profile","attach_pid","set_default_profile"} <= tools, f"{len(tools)} tools")
        d = data(await c.call_tool("list_profiles", {})); ok("list_profiles (no browser yet)", d.get("current",{}).get("dir") is None and "profiles_root" in d, d.get("profiles_root"))
        d = data(await c.call_tool("attach_profile", {"name": "t1"})); ok("attach_profile unknown name -> clean error", d.get("attached") is False and "no profile named" in d.get("error",""), d.get("error"))
        os.makedirs(os.path.join(CACHE, "profiles", "t1"), exist_ok=True)
        t0=time.time(); d = data(await c.call_tool("attach_profile", {"name": "t1"})); ok("attach_profile t1 launches", d.get("attached") and os.path.basename(d.get("dir","")) == "t1" and d.get("debug_port"), f"{d.get('pid')} port={d.get('debug_port')} in {time.time()-t0:.1f}s notes={d.get('notes')}")
        pid1, port1 = d.get("pid"), d.get("debug_port")
        d = data(await c.call_tool("stealth_navigate", {"url": "data:text/html,<title>t1-page</title>hi"})); ok("navigate works on t1", d.get("title") == "t1-page", d)
        d = data(await c.call_tool("list_profiles", {})); cur = d.get("current",{}); ok("list_profiles shows t1 current + registry", cur.get("name")=="t1" and any(p["name"]=="t1" and p["is_current"] and (p.get("registry") or {}).get("port")==port1 for p in d["profiles"]), cur)
        d = data(await c.call_tool("save_profile", {"name": "t2"})); ok("save_profile t2", d.get("saved") and os.path.isdir(os.path.join(CACHE,"profiles","t2")), d)
        d = data(await c.call_tool("attach_pid", {"pid": pid1})); ok("attach_pid to our own live chrome (recovery path)", d.get("attached") and d.get("port")==port1, d)
        d = data(await c.call_tool("list_tabs", {})); ok("tabs visible after attach_pid", d.get("count",0) >= 1 and any("t1-page" in (x.get("title") or "") for x in d.get("tabs",[])), d)
        d = data(await c.call_tool("stealth_navigate", {"url": "data:text/html,<title>after-attach</title>ok"})); ok("navigate after attach_pid", d.get("title")=="after-attach", d)
        d = data(await c.call_tool("attach_pid", {"pid": 1})); ok("attach_pid bogus pid -> clean error", d.get("attached") is False, d.get("error"))
        d = data(await c.call_tool("set_default_profile", {"name": "t2"})); ok("set_default_profile t2", d.get("default")=="t2", d)
        t0=time.time(); d = data(await c.call_tool("attach_profile", {"name": "t2"})); ok("attach_profile t2 (switch away from t1)", d.get("attached") and os.path.basename(d.get("dir","")) == "t2" and d.get("is_default"), f"pid={d.get('pid')} in {time.time()-t0:.1f}s notes={d.get('notes')}")
        d = data(await c.call_tool("list_profiles", {})); ok("t1 released (lock free) after switch", any(p["name"]=="t1" and p["lock"]!="live" for p in d["profiles"]), [(p["name"],p["lock"],p["is_current"]) for p in d["profiles"]])
        d = data(await c.call_tool("restart_browser", {})); ok("restart_browser still works (stays on t2 via default.json)", d.get("restarted") and (d.get("url") or True), d.get("notes"))
        d = data(await c.call_tool("list_profiles", {})); ok("after restart current is t2", d.get("current",{}).get("name")=="t2", d.get("current"))
        try:
            d = data(await c.call_tool("audit_detectability", {})); 
            score = d.get("score") or d.get("passed") or d
            ok("audit_detectability ran", bool(d), f"{str(d)[:300]}")
        except Exception as e:
            ok("audit_detectability ran", False, repr(e)[:200])
        d = data(await c.call_tool("close_browser", {})); ok("close_browser", d.get("closed"), d)
    print("\nRESULT:", sum(1 for _, x in R if x), "/", len(R), "passed"); print("FAILED:", [n for n, x in R if not x] or "none")
asyncio.run(main())
