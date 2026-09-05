import asyncio, json, urllib.request
from patchright.async_api import async_playwright
PORT = 63597
async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        for ctx in browser.contexts:
            for pg in ctx.pages:
                if pg.url.startswith("chrome://"):
                    info = await pg.evaluate("""() => { const out={buttons:[], text:''}; const walk=(root)=>{ for (const el of root.querySelectorAll('*')) { const t=(el.tagName||'').toLowerCase(); if (t==='cr-button'||t==='button'||t==='cr-checkbox') out.buttons.push({tag:t, id:el.id, text:(el.innerText||el.textContent||'').trim().slice(0,50), disabled: !!el.disabled, checked: el.checked}); if (el.shadowRoot) walk(el.shadowRoot);} }; walk(document); const tw=(root)=>{ let s=''; for (const el of root.querySelectorAll('h1,h2,h3,p,div[id*=title],div[id*=subtitle],.title,.subtitle')) { const x=(el.innerText||'').trim(); if (x && x.length<200 && !s.includes(x)) s+=x+' | '; if (el.shadowRoot) s+=tw(el.shadowRoot);} return s; }; out.text = tw(document).slice(0,500); return out; }""")
                    print(pg.url, "->", json.dumps(info)[:900])
        await browser.close()
asyncio.run(main())
