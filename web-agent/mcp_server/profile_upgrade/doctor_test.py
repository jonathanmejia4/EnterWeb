"""Unit checks (no browser) for the preflight instruments, the doctor CLI and the
refusal envelope: web-agent/mcp_server/{_pins,preflight,doctor}.py.

Nothing here launches a browser and nothing here writes outside its own throwaway
dirs. It asserts the four properties the unit exists for:

  * SHAPE — every instrument answers all six keys, with a valid state and a
    stable machine slug on anything that is not green;
  * HONESTY — on THIS box the five refusal instruments are green, and the ONLY
    way to see a red is to inject one (`engine_matrix(matrix=lambda: [])`), which
    is what proves there is no env hook faking failures in production;
  * NO SIDE EFFECTS — running the whole checklist twice creates no directory
    under the state dir, because an instrument that created `.session_cache`
    would flip its own `state_dir` verdict between run 1 and run 2;
  * THE REFUSAL PATH — a standing refusal makes `_require_alive_browser()` (the
    guard 39 tools share) return the envelope instead of the "browser died"
    payload, and the CLI exits 1.
"""
import asyncio, io, os, subprocess, sys, tempfile

os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache11")
os.makedirs(os.environ["ENTERJOBS_DATA_DIR"], exist_ok=True)
# keep the server import off the real ~/Downloads
os.environ["STEALTH_DOWNLOAD_DIR"] = tempfile.mkdtemp(prefix="ew_doctor_dl_")
sys.path.insert(0, os.path.abspath("wa_test"))

import engines                                    # noqa: E402
import hosts                                      # noqa: E402
from mcp_server import _pins, app_paths, doctor, preflight   # noqa: E402

CACHE = os.environ["ENTERJOBS_DATA_DIR"]
R = []
def ok(n, c, x=""): R.append(bool(c)); print(("PASS " if c else "FAIL ") + n, str(x)[:200])

KEYS = {"instrument", "state", "reason", "observed", "remedy", "evaluated_at"}

# ── a. _pins: the launcher's pinning, shared, and creating nothing on create=False ──
env = {}
rec = _pins.apply_pins(create=False, environ=env)
ok("apply_pins(create=False) pins the four launcher variables",
   set(env) == set(_pins.PINNED_VARS) == set(rec["values"]) and rec["created"] == [],
   sorted(env))
ok("apply_pins pins ENTERJOBS_DATA_DIR at <web-agent>/.session_cache, self-relative",
   env["ENTERJOBS_DATA_DIR"] == str(_pins.CACHE)
   and str(_pins.CACHE) == os.path.join(str(_pins.WEB_AGENT), ".session_cache")
   and str(_pins.PROFILE) == os.path.join(str(_pins.CACHE), "chrome_profile")
   and str(_pins.WEB_AGENT) == os.path.dirname(str(_pins.HERE))
   and str(_pins.PROJECT) == os.path.dirname(str(_pins.WEB_AGENT)),
   env["ENTERJOBS_DATA_DIR"])
env2 = {"ENTERJOBS_DATA_DIR": "/already/set"}
rec2 = _pins.apply_pins(create=False, environ=env2)
ok("an explicit value still wins (setdefault), and is not reported as pinned by us",
   env2["ENTERJOBS_DATA_DIR"] == "/already/set" and "ENTERJOBS_DATA_DIR" not in rec2["pinned"],
   rec2["pinned"])

# ── b. shape: six keys, a valid state, a slug on every non-green ─────────────
before = sorted(os.listdir(CACHE))
# the directory whose creation would flip data_dir() — and therefore the
# diagnostic's own verdict — between run 1 and run 2. It must NOT appear.
pinned_cache_before = os.path.isdir(str(_pins.CACHE))
results = preflight.run_all(fresh=True)
ok("run_all returns every instrument, in the documented order",
   [r["instrument"] for r in results] == list(preflight.INSTRUMENT_NAMES),
   [r["instrument"] for r in results])
for r in results:
    ok(f"{r['instrument']}: exactly the six documented keys",
       set(r) == KEYS, sorted(set(r) ^ KEYS) or "")
    ok(f"{r['instrument']}: state is green/yellow/red",
       r["state"] in preflight.STATES, r["state"])
    ok(f"{r['instrument']}: {r['state']} carries the right reason/remedy",
       (r["reason"] == "" and r["remedy"] == "") if r["state"] == "green"
       else (bool(r["reason"].strip()) and " " not in r["reason"] and bool(r["remedy"].strip())),
       f"reason={r['reason']!r} remedy={r['remedy'][:60]!r}")

# ── c. no side effects: two full runs create nothing under the state dir ─────
preflight.run_all(fresh=True)
after = sorted(os.listdir(CACHE))
pinned_cache_after = os.path.isdir(str(_pins.CACHE))
ok("running every instrument TWICE creates nothing under the state dir",
   before == after == [], f"{before} -> {after}")
ok("no instrument created the launcher-pinned <web-agent>/.session_cache "
   "(creating it would flip data_dir() and the diagnostic's own verdict)",
   pinned_cache_before == pinned_cache_after,
   f"{str(_pins.CACHE)}: {pinned_cache_before} -> {pinned_cache_after}")
ok("no instrument called profiles_root()/cache_dir() (no 'profiles' dir appeared)",
   not os.path.isdir(os.path.join(CACHE, "profiles")))

# ── d. this box: the five refusal instruments are green ─────────────────────
by_name = {r["instrument"]: r for r in results}
ok("the refusal set is the five documented instruments",
   preflight.REFUSAL_INSTRUMENTS
   == ("python_version", "fastmcp_line", "engine_matrix", "browser_executable", "state_dir"))
for name in preflight.REFUSAL_INSTRUMENTS:
    ok(f"{name} is green on this box", by_name[name]["state"] == "green",
       by_name[name]["reason"] or by_name[name]["observed"][:80])
ok("nothing refuses on this box", preflight.refusal_for(results) is None,
   preflight.refusal_for(results))
ok("engine_matrix names the viable rows; the matrix itself carries camoufox's hint",
   "patchright/" in by_name["engine_matrix"]["observed"]
   and all(row["install_hint"] for row in engines.matrix() if not row["viable"]),
   by_name["engine_matrix"]["observed"][:90])

# ── e. an INJECTED red — the only way to see one (no env hook) ───────────────
red = preflight.engine_matrix(matrix=lambda: [])
ok("engine_matrix(matrix=lambda: []) is red with the documented slug",
   red["state"] == "red" and red["reason"] == "no_viable_engine", red["reason"])
ok("its remedy names the fix (an install command)",
   "install" in red["remedy"], red["remedy"])
envelope = preflight.make_envelope(red)
ok("make_envelope produces the five-key refusal envelope with refused=True",
   envelope == {"refused": True, "instrument": "engine_matrix", "reason": "no_viable_engine",
                "observed": red["observed"], "remedy": red["remedy"]},
   sorted(envelope))
ok("run_all(matrix=...) re-senses ONLY that instrument, bypassing its cache",
   preflight.refusal_for(preflight.run_all(matrix=lambda: []))["instrument"] == "engine_matrix")
ok("...and the INJECTED answer is not written to the shared cache "
   "(a fake red must never be served to the real launch path)",
   preflight.refusal_for(preflight.run_all()) is None,
   preflight.refusal_for(preflight.run_all()))
try:
    preflight.raise_if_refused(fresh=True, matrix=lambda: [])
    raised = None
except preflight.PreflightRefusal as exc:
    raised = exc
ok("a red REFUSAL instrument raises PreflightRefusal carrying the envelope",
   raised is not None and raised.envelope["instrument"] == "engine_matrix"
   and raised.envelope["refused"] is True,
   raised and raised.envelope["reason"])

# state_dir's two red slugs, forced by injection (never by touching the disk)
sd_unpinned = preflight.state_dir(pinned=str(_pins.CACHE), isdir=lambda p: False)
ok("state_dir is red/state_dir_unpinned when the launcher's dir is absent",
   sd_unpinned["state"] == "red" and sd_unpinned["reason"] == "state_dir_unpinned"
   and "launch.py" in sd_unpinned["remedy"], sd_unpinned["reason"])
sd_missing = preflight.state_dir(pinned=os.path.join(CACHE, "nope"), isdir=lambda p: False)
ok("state_dir is red/state_dir_missing for an explicit pin that does not exist",
   sd_missing["state"] == "red" and sd_missing["reason"] == "state_dir_missing", sd_missing["reason"])
sd_ro = preflight.state_dir(pinned=CACHE, access=lambda p, m: False)
ok("state_dir is red/state_dir_not_writable when the dir is not writable",
   sd_ro["state"] == "red" and sd_ro["reason"] == "state_dir_not_writable", sd_ro["reason"])

# a `~`-containing pin is a SUPPORTED input shape (app_paths.data_dir() and
# profile_dir() both expanduser their override, and `~/...` is the natural way to
# write the var in .mcp.json). Reading it raw would make this REFUSAL instrument
# red on a box that launches fine, i.e. refuse every browser tool.
_home = os.path.expanduser("~")
sd_tilde = preflight.state_dir(pinned="~")
ok("a ~ pin is expanded, not read raw (it must not be a false red)",
   sd_tilde["state"] == "green" and _home in sd_tilde["observed"], sd_tilde["observed"][:90])
_prev_data_dir = os.environ["ENTERJOBS_DATA_DIR"]
os.environ["ENTERJOBS_DATA_DIR"] = "~"
try:
    sd_env_tilde = preflight.state_dir()
    ok("state_dir resolves ENTERJOBS_DATA_DIR exactly as app_paths.data_dir() does",
       sd_env_tilde["state"] == "green"
       and os.path.abspath(str(app_paths.data_dir())) == os.path.abspath(_home)
       and _home in sd_env_tilde["observed"],
       sd_env_tilde["observed"][:90])
finally:
    os.environ["ENTERJOBS_DATA_DIR"] = _prev_data_dir

# browser_executable stays YELLOW while a bundled browser can still launch
class _NoBrowsersHost:
    name = "nobrowsers"
    def browser_executable(self, channel="chrome"): return None
be_y = preflight.browser_executable(host=_NoBrowsersHost(), channel="chrome", bundled_present=True)
be_r = preflight.browser_executable(host=_NoBrowsersHost(), channel="chrome", bundled_present=False)
ok("a missing real Chrome with a bundled browser behind it is YELLOW (it still launches)",
   be_y["state"] == "yellow" and be_y["reason"] == "browser_binary_not_found", be_y["state"])
ok("no real browser AND no bundled browser is RED — nothing to launch",
   be_r["state"] == "red" and be_r["reason"] == "no_browser_binary"
   and "patchright install" in be_r["remedy"], be_r["state"])
ok('BROWSER_CHANNEL="" (bundled) never asks the host for a binary',
   preflight.browser_executable(host=_NoBrowsersHost(),
                                channel=engines.channels.BUNDLED)["state"] == "green")

# host_lock_selftest exercises the real host on a throwaway dir and cleans up
_selftest_dir = tempfile.mkdtemp(prefix="ew_doctor_lock_")
ls = preflight.host_lock_selftest(workdir=_selftest_dir)
ok("host_lock_selftest classifies free -> stale through the host layer",
   ls["state"] == "green", ls["observed"])
ok("host_lock_selftest planted only lock names the host itself declares",
   set(os.listdir(_selftest_dir)) <= set(hosts.resolve().lock_names()),
   sorted(os.listdir(_selftest_dir)))

# ── f. the cache: 30s reuse, fresh=True re-senses ───────────────────────────
preflight.clear_cache()
first = preflight.run_all()
second = preflight.run_all()
ok("run_all() reuses the cached result objects within the TTL",
   all(a is b for a, b in zip(first, second)) and preflight.TTL_SECONDS == 30)
third = preflight.run_all(fresh=True)
ok("run_all(fresh=True) re-senses every instrument (new objects)",
   all(a is not b for a, b in zip(first, third)))
ok("counts()/summary() read the states",
   preflight.counts(third)["green"] + preflight.counts(third)["yellow"]
   + preflight.counts(third)["red"] == len(third)
   and preflight.summary(third).startswith("preflight:"), preflight.summary(third))

# ── g. the CLI: prints the three blocks, exits 1 on an injected red ──────────
buf = io.StringIO()
code_green = doctor.main(argv=[], results=[r for r in results], stream=buf)
out = buf.getvalue()
ok("doctor.main() exits 0 when nothing is red", code_green == 0, code_green)
ok("it prints the instrument table, the engine matrix and the host block",
   "PREFLIGHT" in out and "ENGINE MATRIX" in out and "HOST" in out
   and all(r["instrument"] in out for r in results))
ok("every remedy it holds is printed (a fix line per non-green instrument)",
   out.count("fix:") == sum(1 for r in results if r["remedy"]), out.count("fix:"))

buf2 = io.StringIO()
code_red = doctor.main(argv=[], results=[red] + [r for r in results if r["instrument"] != "engine_matrix"],
                       stream=buf2)
ok("doctor.main() exits 1 on an injected red", code_red == 1, code_red)
ok("...and says which envelope a browser tool would return",
   "REFUSING" in buf2.getvalue() and "no_viable_engine" in buf2.getvalue())

buf3 = io.StringIO()
doctor.main(argv=["--json"], results=[r for r in results], stream=buf3)
import json as _json
_parsed = _json.loads(buf3.getvalue())
ok("--json emits the same three blocks as parseable JSON",
   sorted(_parsed) == ["exit_code", "host", "matrix", "preflight", "summary"]
   and len(_parsed["preflight"]) == len(results), sorted(_parsed))

# the real CLI, in a subprocess, against a throwaway state dir
_cli_dir = tempfile.mkdtemp(prefix="ew_doctor_cli_")
_env = dict(os.environ); _env["ENTERJOBS_DATA_DIR"] = _cli_dir
_cli = subprocess.run([sys.executable, os.path.join("wa_test", "mcp_server", "doctor.py")],
                      capture_output=True, text=True, env=_env, timeout=120)
ok("`python mcp_server/doctor.py` exits 0 on this box with a pinned state dir",
   _cli.returncode == 0, (_cli.stdout or _cli.stderr).strip().splitlines()[-1:] )
ok("its state_dir row reports the pinned dir", _cli_dir in _cli.stdout)
ok("the CLI created nothing under the pinned state dir", os.listdir(_cli_dir) == [],
   os.listdir(_cli_dir))
_cli_m = subprocess.run([sys.executable, "-m", "mcp_server.doctor"], cwd=os.path.abspath("wa_test"),
                        capture_output=True, text=True, env=_env, timeout=120)
ok("`python -m mcp_server.doctor` works from web-agent/ too", _cli_m.returncode == 0,
   (_cli_m.stdout or _cli_m.stderr).strip().splitlines()[-1:])

# ── h. the refusal reaches the 39 tools through _require_alive_browser ───────
import mcp_server.stealth_browser as sb              # noqa: E402

preflight.set_standing_refusal(None)
alive = sb._require_alive_browser()
ok("with no refusal standing, the guard returns the browser-died payload (unchanged shape)",
   isinstance(alive, dict) and "refused" not in alive
   and alive.get("error") and "recovery" in alive, sorted(alive or {}))
preflight.set_standing_refusal(envelope)
refused = sb._require_alive_browser()
ok("with a refusal standing, EVERY tool guarded by it gets the envelope instead",
   refused == envelope and refused["refused"] is True, refused)
# ...and through a REAL TOOL, not just the helper: audit_detectability's whole
# body is `err = _require_alive_browser(); if err: return err` before it touches
# the page, so under a standing refusal it must answer the envelope and never
# reach the browser. (FastMCP wraps tools as FunctionTool; .fn is the coroutine.)
tool_refused = asyncio.run(sb.audit_detectability.fn())
ok("a tool guarded only by _require_alive_browser (audit_detectability) returns "
   "the envelope under a standing refusal",
   tool_refused == envelope and tool_refused["refused"] is True, tool_refused)
ok("the two shapes are distinguishable by the 'refused' key alone",
   "refused" in refused and "refused" not in alive)
preflight.set_standing_refusal(None)
ok("clearing the standing refusal restores the normal guard",
   "refused" not in sb._require_alive_browser())

_src = io.open(os.path.join("wa_test", "mcp_server", "stealth_browser.py"), encoding="utf-8").read()
ok("_do_init_session gates on preflight BEFORE the pool is touched",
   _src.index("_preflight.raise_if_refused()") < _src.index("_pool = await BrowserPool.get()"))
ok("all four _ensure_session call sites return the envelope on PreflightRefusal",
   _src.count("except _preflight.PreflightRefusal as refusal:") == 4,
   _src.count("except _preflight.PreflightRefusal as refusal:"))
ok("the doctor tool and the preflight health key are registered",
   "async def doctor()" in _src and 'health["preflight"] = _preflight.health_summary()' in _src)
ok("restart_browser really does clear the preflight cache (the recovery gesture "
   "its docstring promises), before it respawns",
   "_preflight.clear_cache()" in _src
   and _src.index("_preflight.clear_cache()") < _src.index("# 5. Respawn"),
   "_preflight.clear_cache()" in _src)
_pre_src = io.open(os.path.join("wa_test", "mcp_server", "preflight.py"), encoding="utf-8").read()
ok("no environment hook can fake a preflight failure: the ONLY env var any "
   "instrument reads is the pinned state dir",
   _pre_src.count("os.environ") == 1
   and 'os.environ.get("ENTERJOBS_DATA_DIR")' in _pre_src
   and "os.getenv" not in _pre_src,
   _pre_src.count("os.environ"))

hs = preflight.health_summary(results)
ok("health_summary carries the state counts and the refusing instrument",
   sorted(hs) == ["attention", "counts", "reason", "refusing"]
   and sum(hs["counts"].values()) == len(results) and hs["refusing"] is None, hs["counts"])

print("RESULT:", sum(R), "/", len(R))
sys.exit(0 if all(R) else 1)
