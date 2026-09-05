import asyncio, json, urllib.request
from patchright.async_api import async_playwright
PORT = 63597
async def main():
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = b.contexts[0]
        # A) reproduce the failure
        try:
            pg = await ctx.new_page(); print("A) new_page worked directly:", pg.url)
        except Exception as e:
            print("A) new_page failed:", str(e).splitlines()[0][:120])
            # B) create the page at the CDP level inside the same browser context, then let Playwright discover it
            sess = await b.new_browser_cdp_session()
            tg = await sess.send("Target.getTargets")
            infos = tg["targetInfos"]
            page_t = [t for t in infos if t["type"] == "page"]
            print("   page targets:", [(t["url"][:40], t.get("browserContextId","")[:8]) for t in page_t])
            bcid = page_t[0].get("browserContextId") if page_t else None
            created = await sess.send("Target.createTarget", {"url": "about:blank", **({"browserContextId": bcid} if bcid else {})})
            await asyncio.sleep(1.5)
            print("   created target", created["targetId"][:8], "| playwright now sees pages:", [pg.url[:40] for pg in ctx.pages])
            pg = next((x for x in ctx.pages if x.url.startswith("about:blank")), None)
            if pg is None:
                # C) last resort: close the stranded target and retry new_page
                for t in page_t: await sess.send("Target.closeTarget", {"targetId": t["targetId"]})
                await asyncio.sleep(1)
                pg = await ctx.new_page(); print("C) new_page after closing strays:", pg.url)
        await pg.goto("https://docs.google.com/spreadsheets/u/0/", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2)
        print("RESULT: url=", pg.url[:70], "| title=", await pg.title())
        await b.close()
asyncio.run(main())
