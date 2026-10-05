#!/usr/bin/env python3
"""End-to-end check of the EnterWeb stealth-browser MCP server on a Pi / arm64 Linux, over real stdio MCP.

Spawns platform/pi/bin/stealth-mcp exactly as an MCP client would, then:
  1. lists tools, 2. stealth_navigate(https://example.com), 3. audit_detectability,
  4. samples total RSS of the server + its Chromium tree, 5. close_browser.
Run (from the EnterWeb checkout, with the project wired by install.sh --pi):
  .venv-pi/bin/python platform/pi/mcp_selftest.py /path/to/project [--deep] [--keep]
"""
import asyncio, json, os, sys, time
from pathlib import Path
import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent            # <EnterWeb>/platform/pi
PROJECT = next((a for a in sys.argv[1:] if not a.startswith("--")), os.environ.get("ENTERWEB_PROJECT", os.getcwd()))


def tree_rss_mb(root_pid: int) -> float:
    try:
        p = psutil.Process(root_pid)
        procs = [p] + p.children(recursive=True)
    except psutil.Error:
        return 0.0
    rss = pss = 0
    for q in procs:
        try:
            m = q.memory_full_info()
            rss += m.rss
            pss += m.pss
        except psutil.Error:
            pass
    return f"RSS-sum {rss/1048576:.0f} / PSS {pss/1048576:.0f}"



def text_of(res):
    out = []
    for c in res.content:
        out.append(getattr(c, "text", str(c)))
    return "\n".join(out)


async def main(deep: bool):
    params = StdioServerParameters(command=str(HERE / "bin/stealth-mcp"), args=[str(PROJECT)], env=dict(os.environ))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print(f"tools: {len(tools.tools)}")
            server = [p for p in psutil.process_iter(["pid", "cmdline"])
                      if "stealth_browser.py" in " ".join(p.info["cmdline"] or []) or "launch.py" in " ".join(p.info["cmdline"] or [])]
            spid = server[0].info["pid"] if server else None
            print(f"server pid: {spid}  idle RSS: {tree_rss_mb(spid) if spid else '?'} ")
            t = time.time()
            nav = await s.call_tool("stealth_navigate", {"url": "https://example.com"})
            print(f"navigate ({time.time()-t:.1f}s): {text_of(nav)[:300]}")
            print(f"RSS after launch+nav: {tree_rss_mb(spid)} ")
            aud = await s.call_tool("audit_detectability", {"deep": deep}, read_timeout_seconds=None)
            body = text_of(aud)
            try:
                j = json.loads(body)
                print("AUDIT passed:", j.get("passed"), "|", j.get("summary"))
                print("hard_failures:", json.dumps(j.get("hard_failures"), indent=1)[:1500])
                print("warnings:", json.dumps(j.get("warnings"))[:800])
                for c in j.get("checks", []):
                    print(f"  {'ok ' if c.get('ok') else 'BAD'} {c.get('name')}: {str(c.get('value'))[:90]}")
            except Exception:
                print(body[:3000])
            print(f"RSS after audit: {tree_rss_mb(spid)} ")
            if "--keep" not in sys.argv:
                await s.call_tool("close_browser", {})
                print("closed")


asyncio.run(main("--deep" in sys.argv))
