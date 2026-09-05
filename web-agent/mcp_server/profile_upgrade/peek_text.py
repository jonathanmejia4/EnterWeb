import asyncio, json
from patchright.async_api import async_playwright
async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://127.0.0.1:63597")
        for c in browser.contexts:
            for pg in c.pages:
                if pg.url.startswith("chrome://"):
                    txt = await pg.evaluate("""() => { const seen=new Set(); const out=[]; const walk=(root)=>{ for (const el of root.querySelectorAll('*')) { if (el.shadowRoot) walk(el.shadowRoot); for (const n of el.childNodes) { if (n.nodeType===3) { const t=n.textContent.replace(/\\s+/g,' ').trim(); if (t && t.length>1 && !seen.has(t)) { seen.add(t); out.push(t); } } } } }; walk(document); return out; }""")
                    print(pg.url); print(" | ".join(txt)[:1500])
        await browser.close()
asyncio.run(main())
