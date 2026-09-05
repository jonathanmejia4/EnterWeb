"""End-to-end: a REAL chrome://managed-user-profile-notice/ target is created through a second CDP client (the
same layer the enterprise dialog lives on); the patched server must detect it, relay it in list_tabs, read its
text/buttons, refuse the destructive button, and report it gone after the target is closed."""
import asyncio, json, os, sys
from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport
from patchright.async_api import async_playwright
HERE = os.path.abspath("."); WA = os.path.join(HERE, "wa_test"); CACHE = os.path.join(HERE, "wa_cache7")
env = dict(os.environ); env.update({
    "ENTERJOBS_DATA_DIR": CACHE, "STEALTH_PROFILE_DIR": os.path.join(CACHE, "chrome_profile"),
    "BROWSER_VISIBLE": "0", "BROWSER_CHANNEL": "chrome", "BROWSER_ENGINE": "patchright", "SNAPSHOT_V2": "1",
    "ARSENAL_LOCAL": "1", "ARSENAL_DB": os.path.join(CACHE, "arsenal.db"), "ARSENAL_MD": os.path.join(CACHE, "arsenal.md"),
})
R = []
def ok(name, cond, extra=""): R.append(bool(cond)); print(("PASS " if cond else "FAIL ") + name, str(extra)[:260])
def data(res):
    if hasattr(res, "data") and res.data is not None: return res.data
    for c in getattr(res, "content", []) or []:
        t = getattr(c, "text", None)
        if t:
            try: return json.loads(t)
            except Exception: return t
    return res
async def main():
    os.makedirs(os.path.join(CACHE, "profiles", "t5"), exist_ok=True)
    t = PythonStdioTransport(script_path=os.path.join(WA, "mcp_server", "launch.py"), env=env, python_cmd=sys.executable)
    async with Client(t, timeout=180) as c:
        tools = {x.name for x in await c.list_tools()}
        ok("new tools registered", {"chrome_dialogs", "chrome_dialog_click"} <= tools)
        d = data(await c.call_tool("attach_profile", {"name": "t5"})); port = d.get("debug_port"); ok("launch t5 with debug port", d.get("attached") and port, port)
        d = data(await c.call_tool("stealth_navigate", {"url": "data:text/html,<title>base</title>x"})); ok("navigate: no dialog notice when none", "chrome_dialogs" not in d, d)
        d = data(await c.call_tool("chrome_dialogs", {})); ok("chrome_dialogs: none", d.get("count") == 0, d)
        # create a REAL managed-notice WebUI target through a second CDP client
        async with async_playwright() as p:
            br = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            sess = await br.new_browser_cdp_session()
            tgt = await sess.send("Target.createTarget", {"url": "chrome://managed-user-profile-notice/"})
            tid = tgt["targetId"]; await asyncio.sleep(2.0)
            d = data(await c.call_tool("chrome_dialogs", {})); dl = d.get("dialogs", [])
            ok("chrome_dialogs detects the managed notice", d.get("count", 0) >= 1 and any(x["url"].startswith("chrome://managed-user-profile-notice") for x in dl), [(x["url"], x.get("known")) for x in dl])
            hit = next((x for x in dl if x["url"].startswith("chrome://managed")), {})
            ok("dialog was READ (title/text/buttons keys present, no read_error)", "buttons" in hit and "text" in hit and not hit.get("read_error"), f"title={hit.get('title')!r} text={hit.get('text','')[:120]!r} buttons={[(b.get('id'), b.get('text')) for b in hit.get('buttons', [])]}")
            d = data(await c.call_tool("list_tabs", {})); ok("list_tabs relays chrome_dialogs", d.get("chrome_dialogs", {}).get("count", 0) >= 1, d.get("chrome_dialogs"))
            d = data(await c.call_tool("stealth_navigate", {"url": "data:text/html,<title>again</title>y"})); ok("stealth_navigate relays chrome_dialogs", d.get("chrome_dialogs", {}).get("count", 0) >= 1, d.get("chrome_dialogs", {}).get("hint", "")[:80])
            d = data(await c.call_tool("snapshot_page", {})); ok("snapshot_page relays chrome_dialogs", isinstance(d, dict) and d.get("chrome_dialogs", {}).get("count", 0) >= 1, type(d).__name__)
            d = data(await c.call_tool("chrome_dialog_click", {"button": "cancel-button"})); ok("destructive button refused without force", d.get("refused") is True and d.get("clicked") is False, d)
            d = data(await c.call_tool("chrome_dialog_click", {"button": "Use Chrome Without an Account"})); ok("destructive text refused without force", (d.get("refused") is True or d.get("found") is False) and d.get("clicked") is False, d)
            d = data(await c.call_tool("chrome_dialog_click", {"button": "no-such-button-xyz"})); ok("unknown button -> found False, nothing clicked", d.get("found") is False and d.get("clicked") is False, d)
            await sess.send("Target.closeTarget", {"targetId": tid}); await asyncio.sleep(1.0)
            await br.close()
        d = data(await c.call_tool("chrome_dialogs", {})); ok("gone after close", d.get("count") == 0, d)
        d = data(await c.call_tool("list_tabs", {})); ok("list_tabs clean again", "chrome_dialogs" not in d, d.get("count"))
        d = data(await c.call_tool("close_browser", {})); ok("close_browser", d.get("closed") is not False, d)
    print("RESULT:", sum(R), "/", len(R))
asyncio.run(main())
