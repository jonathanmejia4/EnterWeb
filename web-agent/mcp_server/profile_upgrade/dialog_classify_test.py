import os, sys
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache8"); sys.path.insert(0, os.path.abspath("wa_test"))
import anti_detection.browser_pool as bp
R = []
def ok(n, c, x=""): R.append(bool(c)); print(("PASS " if c else "FAIL ") + n, x)
T = [
 {"type": "page", "url": "chrome://managed-user-profile-notice/", "title": "Your organization will manage this profile", "id": "A"},
 {"type": "page", "url": "https://docs.google.com/spreadsheets/u/0/", "title": "Google Sheets", "id": "B"},
 {"type": "iframe", "url": "https://accounts.google.com/RotateCookiesPage", "title": "", "id": "C"},
 {"type": "browser_ui", "url": "chrome://omnibox-popup.top-chrome/", "title": "Omnibox Popup", "id": "D"},
 {"type": "page", "url": "chrome://newtab/", "title": "New Tab", "id": "E"},
 {"type": "page", "url": "chrome://settings/", "title": "Settings", "id": "F"},
 {"type": "page", "url": "chrome://some-unknown-webui/", "title": "?", "id": "G"},
 {"type": "page", "url": "chrome://version/", "title": "About Version", "id": "H"},
 {"type": "service_worker", "url": "chrome-extension://x/sw.js", "title": "", "id": "I"},
]
d = bp.classify_chrome_dialogs(T, open_tab_urls=["https://docs.google.com/spreadsheets/u/0/", "chrome://newtab/"])
urls = [x["url"] for x in d]
ok("managed notice detected (known)", "chrome://managed-user-profile-notice/" in urls and next(x for x in d if x["url"].startswith("chrome://managed"))["known"] is True)
ok("unknown chrome:// page not owned as a tab is flagged (unknown)", "chrome://some-unknown-webui/" in urls and next(x for x in d if "unknown" in x["url"])["known"] is False)
ok("newtab / settings / version / omnibox / iframe / sw not flagged", not any(u in urls for u in ("chrome://newtab/", "chrome://settings/", "chrome://version/", "chrome://omnibox-popup.top-chrome/", "chrome-extension://x/sw.js")))
ok("https page never flagged", not any(u.startswith("https") for u in urls))
d2 = bp.classify_chrome_dialogs(T, open_tab_urls=["chrome://some-unknown-webui/"]); ok("unknown chrome:// page that IS an open tab is not flagged", "chrome://some-unknown-webui/" not in [x["url"] for x in d2])
ok("kind = base name", next(x for x in d if x["known"])["kind"] == "managed-user-profile-notice")
ok("empty / garbage input safe", bp.classify_chrome_dialogs([], []) == [] and bp.classify_chrome_dialogs([{"type": "page"}], None) == [])
print("RESULT:", sum(R), "/", len(R))
