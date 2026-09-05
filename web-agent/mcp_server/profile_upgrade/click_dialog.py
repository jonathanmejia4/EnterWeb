import asyncio, sys, json, urllib.request
from patchright.async_api import async_playwright
PORT = 63597
async def main():
    targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list").read())
    dlg = [t for t in targets if t["url"].startswith("chrome://managed-user-profile-notice")]
    print("dialog targets:", [(t["url"], t["title"]) for t in dlg])
    if not dlg: return
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        page = None
        for ctx in browser.contexts:
            for pg in ctx.pages:
                if pg.url.startswith("chrome://managed-user-profile-notice"): page = pg
        if page is None:
            print("dialog page not exposed as a Playwright page; contexts:", [[pg.url[:50] for pg in c.pages] for c in browser.contexts]); return
        btns = await page.evaluate("""() => { const out=[]; const walk=(root)=>{ for (const el of root.querySelectorAll('*')) { if (el.tagName && (el.tagName.toLowerCase()==='cr-button' || el.tagName.toLowerCase()==='button')) out.push({tag: el.tagName, id: el.id, text: (el.innerText||el.textContent||'').trim().slice(0,40)}); if (el.shadowRoot) walk(el.shadowRoot); } }; walk(document); return out; }""")
        print("buttons in dialog:", btns)
        target = [b for b in btns if "Continue as" in b["text"]]
        if not target: print("no Continue button found"); return
        # click via Playwright's shadow-piercing text locator
        await page.get_by_text("Continue as", exact=False).first.click()
        print("CLICKED:", target[0])
        await asyncio.sleep(4)
        print("targets after click:", [(t["type"], t["url"][:70]) for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list").read()) if t["type"] in ("page","browser_ui")])
        await browser.close()
asyncio.run(main())
