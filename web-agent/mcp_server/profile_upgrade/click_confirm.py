import asyncio, json, urllib.request, time
from patchright.async_api import async_playwright
PORT = 63597
def targets():
    try: return [(t["type"], t["url"][:60]) for t in json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=5).read()) if t["type"]=="page"]
    except Exception as e: return f"port not answering: {e}"
async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        page = next((pg for c in browser.contexts for pg in c.pages if pg.url.startswith("chrome://managed-user-profile-notice")), None)
        if not page: print("dialog gone"); return
        await page.get_by_text("Continue to work in this profile", exact=False).first.click(timeout=5000)
        await asyncio.sleep(0.5)
        state = await page.evaluate("""() => { const out=[]; const walk=(root)=>{ for (const el of root.querySelectorAll('cr-radio-button')) out.push({name: el.name, checked: el.checked, text: (el.innerText||'').trim().slice(0,45)}); for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot); }; walk(document); return out; }""")
        print("radio state:", state)
        await page.get_by_text("Confirm", exact=True).first.click(timeout=5000)
        print("CLICKED Confirm at", time.strftime("%H:%M:%S"))
        try: await browser.close()
        except Exception: pass
    for i in range(5):
        await asyncio.sleep(2); print(f"t+{2*(i+1)}s pages:", targets())
asyncio.run(main())
