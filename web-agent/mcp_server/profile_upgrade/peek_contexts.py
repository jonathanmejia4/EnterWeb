import asyncio, json, urllib.request
from patchright.async_api import async_playwright
async def main():
    raw = json.loads(urllib.request.urlopen("http://127.0.0.1:63597/json/list").read())
    print("raw targets:", [(t["type"], t["url"][:50], t.get("id","")[:6]) for t in raw])
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp("http://127.0.0.1:63597")
        for i, c in enumerate(b.contexts):
            pages = [(pg.url[:60]) for pg in c.pages]
            cookies = await c.cookies()
            print(f"context[{i}]: pages={len(pages)} {pages} cookies={len(cookies)} google={sum(1 for k in cookies if 'google' in k['domain'])}")
        await b.close()
asyncio.run(main())
