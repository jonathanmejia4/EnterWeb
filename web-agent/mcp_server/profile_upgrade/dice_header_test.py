"""Does signin.allowed=false actually switch Chrome's DICE (X-Chrome-ID-Consistency-Request) off?
Headless, scratch profile, loads accounts.google.com only — no credentials, nothing typed."""
import asyncio, os, sys
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache5"); os.environ["STEALTH_PROFILE_DIR"] = os.path.abspath("wa_cache5/chrome_profile")
os.environ["BROWSER_VISIBLE"] = "0"; os.environ["BROWSER_CHANNEL"] = "chrome"; os.environ["BROWSER_ENGINE"] = "patchright"
sys.path.insert(0, os.path.abspath("wa_test")); import anti_detection.browser_pool as bp; bp.HEADLESS = True
from anti_detection.browser_pool import BrowserPool
async def run(block):
    os.environ["STEALTH_BLOCK_CHROME_SIGNIN"] = "1" if block else "0"
    os.environ["STEALTH_PROFILE_DIR"] = os.path.abspath(f"wa_cache5/prof_{int(block)}")
    BrowserPool._instance = None
    pool = await BrowserPool.get(); ctx = await pool.create_persistent_context()
    seen = {}
    async def on_req(req):
        if "accounts.google.com" in req.url and not seen:
            try:
                h = await req.all_headers()
                seen["dice"] = any(k.lower() == "x-chrome-id-consistency-request" for k in h)
                seen["x_chrome_connected"] = any(k.lower() == "x-chrome-connected" for k in h)
            except Exception as e:
                seen["err"] = str(e)[:80]
    pg = await ctx.new_page(); pg.on("request", lambda r: asyncio.ensure_future(on_req(r)))
    await pg.goto("https://accounts.google.com/", wait_until="domcontentloaded"); await asyncio.sleep(2)
    await pool.stop(); await asyncio.sleep(1)
    return seen
async def main():
    a = await run(block=True); b = await run(block=False)
    print("block=1 (signin.allowed=false):", a); print("block=0 (default):", b)
asyncio.run(main())
