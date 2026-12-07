# Mouse buttons (right/middle click, double-click) on click_element / click_in_iframe /
# mouse_in_iframe, and the origin-scoped grant_permissions / clear_permissions tools.
#
# Launches a THROWAWAY headless Patchright Chromium (no profile, no .session_cache, never the
# owner's browser) against a local http.server fixture on 127.0.0.1. The cross-origin iframe is
# served from http://localhost:<same port> — a different site from 127.0.0.1, so Chromium puts it
# in its own process (OOPIF). Every event is read back from the page: button / isTrusted / type.
import asyncio
import functools
import http.server
import os
import sys
import threading
import types

import pytest

_MCP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mcp_server")
if _MCP not in sys.path:
    sys.path.insert(0, _MCP)

_RECORDER = """
<script>
window.__ev = [];
['mousedown', 'mouseup', 'click', 'dblclick', 'auxclick', 'contextmenu'].forEach(function (t) {
  document.addEventListener(t, function (e) {
    window.__ev.push({type: e.type, button: e.button, trusted: e.isTrusted,
                      target: (e.target && e.target.id) || ''});
    document.documentElement.setAttribute('data-ev', JSON.stringify(window.__ev));
    if (t === 'contextmenu') e.preventDefault();
  }, true);
});
</script>
"""

_FRAME_HTML = """<!doctype html><html><body style="margin:0">
<div id="target" style="position:absolute;left:0;top:0;width:300px;height:160px;background:#eee">t</div>
""" + _RECORDER + "</body></html>"

_MAIN_HTML = """<!doctype html><html><body style="margin:0">
<button id="btn" style="position:absolute;left:20px;top:20px;width:160px;height:50px">btn</button>
<iframe id="same" src="/frame.html"
  style="position:absolute;left:20px;top:100px;width:300px;height:160px;border:0"></iframe>
<iframe id="cross" src="http://localhost:{port}/frame.html" allow="clipboard-read; clipboard-write"
  style="position:absolute;left:20px;top:300px;width:300px;height:160px;border:0"></iframe>
""" + _RECORDER + "</body></html>"


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    pytest.importorskip("patchright")
    import stealth_browser as sb
    from patchright.async_api import async_playwright

    root = tmp_path_factory.mktemp("mouse_fixture")
    srv = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_Quiet, directory=str(root)))
    port = srv.server_address[1]
    (root / "frame.html").write_text(_FRAME_HTML, encoding="utf-8")
    (root / "main.html").write_text(_MAIN_HTML.replace("{port}", str(port)), encoding="utf-8")
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    loop = asyncio.new_event_loop()

    async def _start():
        pw = await async_playwright().start()
        browser = await pw.chromium.launch(headless=True)
        ctx = await browser.new_context(viewport={"width": 800, "height": 700})
        page = await ctx.new_page()
        return pw, browser, ctx, page

    pw, browser, ctx, page = loop.run_until_complete(_start())
    saved = (sb._page, sb._context, sb._require_alive_browser)

    async def _alive():  # never let the guard's self-heal reach restart_browser()
        return None

    sb._page, sb._context, sb._require_alive_browser = page, ctx, _alive
    try:
        yield types.SimpleNamespace(sb=sb, loop=loop, page=page, ctx=ctx, port=port,
                       origin=f"http://127.0.0.1:{port}")
    finally:
        sb._page, sb._context, sb._require_alive_browser = saved

        async def _stop():
            await ctx.close()
            await browser.close()
            await pw.stop()

        loop.run_until_complete(_stop())
        loop.close()
        srv.shutdown()
        srv.server_close()


def _tool(sb, name):
    t = getattr(sb, name)
    return getattr(t, "fn", t)  # FastMCP may wrap the function in a FunctionTool


def _frame(env, which):
    host = "127.0.0.1" if which == "same" else "localhost"
    for f in env.page.frames:
        if f.url.startswith(f"http://{host}:{env.port}/frame.html"):
            return f
    raise AssertionError(f"{which} frame not found: {[f.url for f in env.page.frames]}")


def _load(env):
    async def go():
        await env.page.goto(f"{env.origin}/main.html")
        await env.page.wait_for_load_state("load")
    env.loop.run_until_complete(go())


def _events(env, where):
    target = env.page if where == "main" else _frame(env, where)
    # Patchright evaluates in an isolated world, so the recorder mirrors its log into the DOM.
    return env.loop.run_until_complete(target.evaluate(
        "() => JSON.parse(document.documentElement.getAttribute('data-ev') || '[]')"))


def _run(env, coro):
    return env.loop.run_until_complete(coro)


# ── click_element ──────────────────────────────────────────────────────────────────────────────

def test_click_element_default_is_trusted_left_click(env):
    _load(env)
    r = _run(env, _tool(env.sb, "click_element")(selector="#btn"))
    assert r.get("clicked") is True, r
    ev = _events(env, "main")
    clicks = [e for e in ev if e["type"] == "click"]
    assert len(clicks) == 1 and clicks[0]["button"] == 0 and clicks[0]["trusted"] is True
    assert not [e for e in ev if e["type"] in ("contextmenu", "dblclick", "auxclick")]


def test_click_element_right_click_fires_trusted_contextmenu(env):
    _load(env)
    r = _run(env, _tool(env.sb, "click_element")(selector="#btn", button="right"))
    assert r.get("clicked") is True, r
    ev = _events(env, "main")
    cm = [e for e in ev if e["type"] == "contextmenu"]
    assert len(cm) == 1 and cm[0]["button"] == 2 and cm[0]["trusted"] is True
    assert cm[0]["target"] == "btn"
    assert not [e for e in ev if e["type"] == "click"]  # a right click is never a left click


def test_click_element_double_click(env):
    _load(env)
    r = _run(env, _tool(env.sb, "click_element")(selector="#btn", click_count=2))
    assert r.get("clicked") is True, r
    dbl = [e for e in _events(env, "main") if e["type"] == "dblclick"]
    assert len(dbl) == 1 and dbl[0]["button"] == 0 and dbl[0]["trusted"] is True


def test_click_element_middle_click(env):
    _load(env)
    r = _run(env, _tool(env.sb, "click_element")(selector="#btn", button="middle"))
    assert r.get("clicked") is True, r
    aux = [e for e in _events(env, "main") if e["type"] == "auxclick"]
    assert len(aux) == 1 and aux[0]["button"] == 1 and aux[0]["trusted"] is True


def test_click_element_rejects_bad_button_and_count(env):
    f = _tool(env.sb, "click_element")
    r = _run(env, f(selector="#btn", button="back"))
    assert r["clicked"] is False and "button" in r["error"]
    r = _run(env, f(selector="#btn", click_count=0))
    assert r["clicked"] is False and "click_count" in r["error"]
    r = _run(env, f(selector="#btn", button="right", commit_select=True))
    assert r["clicked"] is False and "commit_select" in r["error"]


# ── click_in_iframe ────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("which", ["same", "cross"])
def test_click_in_iframe_default_is_left_click(env, which):
    _load(env)
    r = _run(env, _tool(env.sb, "click_in_iframe")(f"#{which}", "#target"))
    assert r == {"clicked": True, "error": None}
    ev = _events(env, which)
    clicks = [e for e in ev if e["type"] == "click"]
    assert len(clicks) == 1 and clicks[0]["button"] == 0 and clicks[0]["trusted"] is True
    assert not [e for e in ev if e["type"] == "contextmenu"]


@pytest.mark.parametrize("which", ["same", "cross"])
def test_click_in_iframe_right_click(env, which):
    _load(env)
    r = _run(env, _tool(env.sb, "click_in_iframe")(f"#{which}", "#target", button="right"))
    assert r == {"clicked": True, "error": None}
    cm = [e for e in _events(env, which) if e["type"] == "contextmenu"]
    assert len(cm) == 1 and cm[0]["button"] == 2 and cm[0]["trusted"] is True
    assert cm[0]["target"] == "target"
    assert not [e for e in _events(env, "main") if e["type"] == "contextmenu"]


def test_click_in_iframe_double_click(env):
    _load(env)
    r = _run(env, _tool(env.sb, "click_in_iframe")("#same", "#target", click_count=2))
    assert r == {"clicked": True, "error": None}
    dbl = [e for e in _events(env, "same") if e["type"] == "dblclick"]
    assert len(dbl) == 1 and dbl[0]["trusted"] is True


def test_click_in_iframe_rejects_bad_button(env):
    r = _run(env, _tool(env.sb, "click_in_iframe")("#same", "#target", button="x"))
    assert r["clicked"] is False and "button" in r["error"]


# ── mouse_in_iframe ────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("which", ["same", "cross"])
def test_mouse_in_iframe_default_click_is_left(env, which):
    _load(env)
    r = _run(env, _tool(env.sb, "mouse_in_iframe")(f"#{which}", "click", 50, 50))
    assert r == {"done": True, "error": None}
    ev = _events(env, which)
    clicks = [e for e in ev if e["type"] == "click"]
    assert len(clicks) == 1 and clicks[0]["button"] == 0 and clicks[0]["trusted"] is True
    assert not [e for e in ev if e["type"] == "contextmenu"]


@pytest.mark.parametrize("which", ["same", "cross"])
def test_mouse_in_iframe_right_click(env, which):
    _load(env)
    r = _run(env, _tool(env.sb, "mouse_in_iframe")(f"#{which}", "click", 50, 50, button="right"))
    assert r == {"done": True, "error": None}
    cm = [e for e in _events(env, which) if e["type"] == "contextmenu"]
    assert len(cm) == 1 and cm[0]["button"] == 2 and cm[0]["trusted"] is True


def test_mouse_in_iframe_right_down_up_sequence(env):
    _load(env)
    f = _tool(env.sb, "mouse_in_iframe")
    assert _run(env, f("#same", "down", 60, 60, button="right")) == {"done": True, "error": None}
    assert _run(env, f("#same", "up", 60, 60, button="right")) == {"done": True, "error": None}
    ev = _events(env, "same")
    downs = [e for e in ev if e["type"] == "mousedown"]
    ups = [e for e in ev if e["type"] == "mouseup"]
    cm = [e for e in ev if e["type"] == "contextmenu"]
    assert len(downs) == 1 and downs[0]["button"] == 2
    assert len(ups) == 1 and ups[0]["button"] == 2
    assert len(cm) == 1 and cm[0]["button"] == 2 and cm[0]["trusted"] is True


def test_mouse_in_iframe_default_down_up_is_left(env):
    _load(env)
    f = _tool(env.sb, "mouse_in_iframe")
    _run(env, f("#same", "down", 60, 60))
    _run(env, f("#same", "up", 60, 60))
    ev = _events(env, "same")
    assert [e["button"] for e in ev if e["type"] in ("mousedown", "mouseup")] == [0, 0]
    assert not [e for e in ev if e["type"] == "contextmenu"]


def test_mouse_in_iframe_double_click(env):
    _load(env)
    r = _run(env, _tool(env.sb, "mouse_in_iframe")("#cross", "click", 40, 40, click_count=2))
    assert r == {"done": True, "error": None}
    dbl = [e for e in _events(env, "cross") if e["type"] == "dblclick"]
    assert len(dbl) == 1 and dbl[0]["trusted"] is True


def test_mouse_in_iframe_rejects_bad_button(env):
    r = _run(env, _tool(env.sb, "mouse_in_iframe")("#same", "click", 1, 1, button="left2"))
    assert r["done"] is False and "button" in r["error"]


# ── grant_permissions / clear_permissions ──────────────────────────────────────────────────────

_PERM_STATE = "() => navigator.permissions.query({name: 'clipboard-read'}).then(s => s.state)"
_ROUND_TRIP = """async (text) => {
  const timeout = new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 3000));
  try {
    await Promise.race([navigator.clipboard.writeText(text), timeout]);
    const got = await Promise.race([navigator.clipboard.readText(), timeout]);
    return {ok: true, got: got};
  } catch (e) {
    return {ok: false, err: String(e && e.name || e)};
  }
}"""


def _clip(env, text):
    return _run(env, env.page.evaluate(_ROUND_TRIP, text))


def test_clipboard_denied_before_grant_then_works_after(env):
    _load(env)
    _run(env, _tool(env.sb, "clear_permissions")())
    assert _run(env, env.page.evaluate(_PERM_STATE)) != "granted"
    before = _clip(env, "before-grant")
    assert before["ok"] is False, before

    r = _run(env, _tool(env.sb, "grant_permissions")(env.origin))
    assert r == {"granted": True, "origin": env.origin,
                 "permissions": ["clipboard-read", "clipboard-write"], "error": None}
    assert _run(env, env.page.evaluate(_PERM_STATE)) == "granted"
    after = _clip(env, "enterweb-clip-roundtrip")
    assert after == {"ok": True, "got": "enterweb-clip-roundtrip"}

    c = _run(env, _tool(env.sb, "clear_permissions")())
    assert c == {"cleared": True, "error": None}
    assert _run(env, env.page.evaluate(_PERM_STATE)) != "granted"


def test_grant_is_origin_scoped(env):
    _load(env)
    _run(env, _tool(env.sb, "clear_permissions")())
    r = _run(env, _tool(env.sb, "grant_permissions")(f"http://localhost:{env.port}"))
    assert r["granted"] is True, r
    assert _run(env, env.page.evaluate(_PERM_STATE)) != "granted"  # 127.0.0.1 untouched
    _run(env, _tool(env.sb, "clear_permissions")())


def test_cross_origin_iframe_clipboard_follows_top_origin_grant(env):
    # Chrome delegates an iframe's clipboard permission to the TOP-level origin (Excel Online
    # runs in a cross-origin frame inside SharePoint): the frame-origin grant alone does nothing.
    g = _tool(env.sb, "grant_permissions")
    _load(env)
    _run(env, _tool(env.sb, "clear_permissions")())
    assert _run(env, g(f"http://localhost:{env.port}"))["granted"] is True
    _run(env, _tool(env.sb, "click_in_iframe")("#cross", "#target"))  # focus the frame
    assert _run(env, _frame(env, "cross").evaluate(_ROUND_TRIP, "frame-only"))["ok"] is False
    assert _run(env, g(env.origin))["granted"] is True
    got = _run(env, _frame(env, "cross").evaluate(_ROUND_TRIP, "via-top-grant"))
    assert got == {"ok": True, "got": "via-top-grant"}
    _run(env, _tool(env.sb, "clear_permissions")())


def test_grant_accepts_full_url_and_defaults_to_current_tab_origin(env):
    _load(env)
    g = _tool(env.sb, "grant_permissions")
    r = _run(env, g(f"{env.origin}/main.html?x=1#y"))
    assert r["granted"] is True and r["origin"] == env.origin, r
    _run(env, _tool(env.sb, "clear_permissions")())
    r = _run(env, g())
    assert r["granted"] is True and r["origin"] == env.origin, r
    assert _run(env, env.page.evaluate(_PERM_STATE)) == "granted"
    _run(env, _tool(env.sb, "clear_permissions")())


_STATES = """async () => { const o = {};
  for (const n of ['clipboard-read', 'geolocation', 'notifications', 'camera']) {
    o[n] = (await navigator.permissions.query({name: n})).state; }
  return o; }"""


def test_grant_is_an_override_that_denies_unlisted_until_cleared(env):
    # Pinned Chromium behaviour the docstring warns about: a clipboard-only grant flips every
    # other permission of that origin from "prompt" to "denied" until clear_permissions().
    _load(env)
    g = _tool(env.sb, "grant_permissions")
    _run(env, _tool(env.sb, "clear_permissions")())
    fresh = _run(env, env.page.evaluate(_STATES))
    assert set(fresh.values()) == {"prompt"}, fresh
    assert _run(env, g(env.origin))["granted"] is True
    after = _run(env, env.page.evaluate(_STATES))
    assert after == {"clipboard-read": "granted", "geolocation": "denied",
                     "notifications": "denied", "camera": "denied"}, after
    assert _run(env, g(env.origin, ["geolocation"]))["granted"] is True  # adds to the set
    more = _run(env, env.page.evaluate(_STATES))
    assert more["clipboard-read"] == "granted" and more["geolocation"] == "granted"
    _run(env, _tool(env.sb, "clear_permissions")())
    assert _run(env, env.page.evaluate(_STATES)) == fresh


def test_bad_origin_rejected_before_liveness_guard(env, monkeypatch):
    calls = []

    async def _guard():
        calls.append(1)
        return None

    monkeypatch.setattr(env.sb, "_require_alive_browser", _guard)
    g = _tool(env.sb, "grant_permissions")
    for bad in ("*", "ftp://x.com", "http://[bad", "nonsense"):
        r = _run(env, g(bad))
        assert r["granted"] is False and r["error"], (bad, r)
    r = _run(env, g(env.origin, [["clipboard-read"]]))
    assert r["granted"] is False and "list of names" in r["error"]
    assert calls == []


def test_grant_rejects_global_and_unknown(env):
    g = _tool(env.sb, "grant_permissions")
    for bad in ("*", "not a url", "file:///C:/x", "chrome://settings"):
        r = _run(env, g(bad))
        assert r["granted"] is False and r["error"], (bad, r)
    r = _run(env, g(env.origin, ["clipboard-read", "teleport"]))
    assert r["granted"] is False and "teleport" in r["error"]
    r = _run(env, g(env.origin, []))
    assert r["granted"] is False and r["error"]
