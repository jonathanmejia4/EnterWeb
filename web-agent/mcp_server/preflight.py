"""mcp_server.preflight — the pilot's checklist as pure, injectable instruments.

The instruments in INSTRUMENT_NAMES (that tuple is the count), each sensing ONE thing that has to be true before a
browser-touching call can succeed: the interpreter, the two library lines this
server is pinned against (fastmcp 2.x, mcp 1.x), the engine x channel matrix,
the real browser binary, the bundled fallback browser, psutil, node for the
injection scanner, the pinned state directory, the host layer's profile-lock
classifier, and the profile pool.  Each takes its sensing as an INJECTABLE
keyword argument whose default senses for real, so the same instrument set is
reusable unmodified by `mcp_server/doctor.py`, by the `doctor` MCP tool, and by
the launch-path refusal — this module is their single owner.

WHY IT EXISTS
-------------
Every failure this server has shipped in the field imported fine and broke on the
first real call: a fastmcp 4 that answered a different API, a patchright with no
browser unpacked, a launcher whose parent had died.  The remedy is EnterCad's
shape (see cad-agent/cadmcp/preflight.py): sense first, then REFUSE WITH A
REMEDY — never hang, never half-attach.

Every instrument returns exactly six keys:

    {"instrument", "state", "reason", "observed", "remedy", "evaluated_at"}

    state    'green' | 'yellow' | 'red'
    reason   a short, stable, machine-readable slug a caller can branch on
             ("no_viable_engine", "state_dir_unpinned", ...). "" iff green.
    observed the human string — what was actually seen.
    remedy   the exact command or action that fixes it. "" iff green.

RULES THIS MODULE OBEYS (they are load-bearing, not style)
----------------------------------------------------------
* NO SIDE EFFECTS on anything that outlives the call or lives under the state
  dir.  No instrument creates a directory or writes a probe file there, and none
  launches anything.  (host_lock_selftest is the one that touches disk at all: a
  throwaway system-temp dir it removes in a finally — it can never flip this
  module's own verdict.)  `browser_pool.profiles_root()` and `app_paths.cache_dir()`
  both end in `os.makedirs`, so calling either from here would CREATE
  `<web-agent>/.session_cache/profiles`, which makes `.session_cache` exist,
  which flips `app_paths.data_dir()` from the machine-wide app-data dir to the
  repo dir — the diagnostic would change its own verdict between run 1 and run 2.
  `profile_pool` therefore joins the path itself and `state_dir` asks
  `os.path.isdir` / `os.access`, never a probe write.  That is also why an
  explicit state dir which does not exist yet is YELLOW and never a refusal: the
  launch path creates it, this module only reports that it will.
* NO ENV HOOK THAT FAKES A FAILURE.  A `FORCE_RED` variable would be a hole in
  the refusal gate shipped to the owner's box.  Tests force a red by injecting
  (`engine_matrix(matrix=lambda: [])`), exactly as cadmcp does.
* NO OS BRANCHING.  Every per-OS fact comes from `hosts` (`browser_executable`,
  `bundled_browsers_root`, `lock_names`, `lock_state`).
"""

import importlib.util
import os
import shutil
import sys
import tempfile
import time

# `hosts` and `engines` live at web-agent/, the parent of this package. This
# module is imported both as `mcp_server.preflight` and as `preflight` (doctor.py
# run as a script), so put web-agent on the path defensively — the same guard
# browser_pool and engines use.
_WEB_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WEB_AGENT_DIR not in sys.path:
    sys.path.insert(0, _WEB_AGENT_DIR)

import engines as _engines            # noqa: E402
import hosts as _hosts                # noqa: E402

try:                                   # imported as mcp_server.preflight
    from . import _pins
    from . import app_paths as _app_paths
except ImportError:                    # imported as preflight (script run)
    import _pins                       # type: ignore[no-redef]
    import app_paths as _app_paths     # type: ignore[no-redef]

#: how long run_all() may reuse an instrument's answer (seconds).
TTL_SECONDS = 30

#: the minimum interpreter this server is written against.
MIN_PYTHON = (3, 11)

#: Of the eleven, only these five can REFUSE a browser launch at the call site.
#: The other six are informative: a yellow psutil or a missing node degrades a
#: feature, it does not make the browser unusable, and refusing on it would
#: remove a capability that works today.
REFUSAL_INSTRUMENTS = ("python_version", "fastmcp_line", "engine_matrix",
                       "browser_executable", "state_dir")


class PreflightRefusal(Exception):
    """Raised on the launch path when a REFUSAL instrument is red.

    Carries the envelope (see make_envelope) as `.envelope`; the four
    `_ensure_session` call sites in stealth_browser.py catch it and return that
    envelope as the tool's result.
    """

    def __init__(self, envelope):
        super().__init__(envelope.get("observed") or envelope.get("reason") or "preflight refused")
        self.envelope = envelope


def make_envelope(result) -> dict:
    """The refusal payload a tool returns instead of doing the work.

    `refused: True` is the DISCRIMINATOR — it is what tells a client this is a
    preflight refusal (a precondition it can fix) and not
    `_dead_browser_error()`'s payload (a browser that died and can be restarted);
    that one carries `error`/`recovery` and never `refused`.
    """
    return {
        "refused": True,
        "instrument": result["instrument"],
        "reason": result["reason"],
        "observed": result["observed"],
        "remedy": result["remedy"],
    }


def _result(instrument, state, reason="", observed="", remedy="") -> dict:
    return {
        "instrument": instrument,
        "state": state,
        "reason": reason,
        "observed": observed,
        "remedy": remedy,
        "evaluated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
    }


def _dist_version(name):
    """The installed version string for a distribution, or None."""
    try:
        from importlib import metadata
        return metadata.version(name)
    except Exception:
        return None


def _major(version_string):
    """The leading integer of a version string, or None."""
    digits = ""
    for ch in str(version_string).strip():
        if ch.isdigit():
            digits += ch
        else:
            break
    return int(digits) if digits else None


# ── the instruments ──────────────────────────────────────────────────────────

def python_version(version_info=sys.version_info):
    """The interpreter running the server. REFUSAL: below 3.11 the codebase's own
    syntax (PEP 604 unions in annotations, tomllib) does not load."""
    major, minor = version_info[0], version_info[1]
    seen = f"Python {major}.{minor} (need >= {MIN_PYTHON[0]}.{MIN_PYTHON[1]})"
    if (major, minor) >= MIN_PYTHON:
        return _result("python_version", "green", observed=seen)
    return _result(
        "python_version", "red", reason="python_too_old", observed=seen,
        remedy=f"run this server on Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer "
               f"(point .mcp.json's `command` at that interpreter), then reconnect it",
    )


def fastmcp_line(version=None):
    """fastmcp must be on the 2.x line. REFUSAL: this is the failure that cost an
    hour — fastmcp 3/4 import cleanly and then answer a DIFFERENT decorator and
    transport API, so every tool call fails at runtime, not at import."""
    version = version if version is not None else _dist_version("fastmcp")
    pin = 'pip install "fastmcp>=2.14,<3"'
    if version is None:
        return _result("fastmcp_line", "red", reason="fastmcp_missing",
                       observed="fastmcp is not installed for this interpreter",
                       remedy=pin)
    major = _major(version)
    if major == 2:
        return _result("fastmcp_line", "green", observed=f"fastmcp {version} (2.x line)")
    return _result(
        "fastmcp_line", "red", reason="fastmcp_major_unsupported",
        observed=f"fastmcp {version} — this server is written against the 2.x API",
        remedy=pin,
    )


def mcp_line(version=None):
    """The `mcp` SDK under fastmcp must stay on the 1.x line. Informative, not a
    refusal: fastmcp pins its own compatible mcp, so a surprise here is a warning
    to act on before it becomes a runtime error."""
    version = version if version is not None else _dist_version("mcp")
    pin = 'pip install "mcp>=1.30,<2"'
    if version is None:
        return _result("mcp_line", "yellow", reason="mcp_missing",
                       observed="the mcp SDK is not installed for this interpreter",
                       remedy=pin)
    major = _major(version)
    if major is not None and major < 2:
        return _result("mcp_line", "green", observed=f"mcp {version} (1.x line)")
    return _result(
        "mcp_line", "red", reason="mcp_major_unsupported",
        observed=f"mcp {version} — fastmcp 2.x is written against the 1.x SDK",
        remedy=pin,
    )


def engine_matrix(matrix=None, preferred=None):
    """The engine x channel grid from `engines.matrix()`. REFUSAL when NO row is
    viable — there is then nothing to launch, and every browser tool would fail
    on its first call."""
    rows = (matrix or _engines.matrix)()
    viable = [r for r in rows if r["viable"]]
    if not viable:
        hints = sorted({r["install_hint"] for r in rows}) or ["pip install patchright"]
        return _result(
            "engine_matrix", "red", reason="no_viable_engine",
            observed=f"no viable (engine, channel) row in {len(rows)} — "
                     + "; ".join(f"{r['engine']}/{r['channel']}: {r['reason']}" for r in rows[:6]),
            remedy=" or ".join(hints),
        )
    pref = preferred if preferred is not None else _engines.preferred_engine_name()
    pref_key = str(pref).strip().lower()
    pref_viable = [r for r in viable if r["engine"] == pref_key]
    listing = ", ".join(f"{r['engine']}/{r['channel']}" for r in viable)
    if pref_key in _engines.ENGINES and not pref_viable:
        fallback = viable[0]
        hint = next((r["install_hint"] for r in rows if r["engine"] == pref_key), "")
        return _result(
            "engine_matrix", "yellow", reason="preferred_engine_unavailable",
            observed=f"preferred engine {pref_key!r} has no viable row; falling back to "
                     f"{fallback['engine']}/{fallback['channel']}. viable: {listing}",
            remedy=hint or f"install {pref_key}, or set BROWSER_ENGINE={fallback['engine']}",
        )
    return _result("engine_matrix", "green",
                   observed=f"{len(viable)}/{len(rows)} rows viable ({listing})")


def browser_executable(host=None, channel=None, bundled_present=None):
    """The binary the resolved channel names, via `host.browser_executable` — the
    ONE per-OS browser search table (hosts/base.py).

    RED only when there is nothing to launch AT ALL: the preferred channel's
    binary is missing AND the bundled fallback browser is not unpacked either.
    A missing real Chrome with a bundled Chromium behind it is YELLOW, because
    that configuration LAUNCHES today (channels.order() always keeps 'bundled'
    behind the preferred channel) — refusing it would remove a working
    capability.
    """
    host = host if host is not None else _hosts.resolve()
    channel = channel if channel is not None else _engines.preferred_channel_name()
    if channel == _engines.channels.BUNDLED:
        return _result("browser_executable", "green",
                       observed=f"channel {channel!r} — the automation package's own browser, "
                                f"no separately-installed binary needed")
    path = host.browser_executable(channel)
    if path:
        return _result("browser_executable", "green",
                       observed=f"channel {channel!r} -> {path} (host={host.name})")
    have_bundled = (bundled_present if bundled_present is not None
                    else bool(_bundled_browser_dirs(host.bundled_browsers_root())))
    seen = (f"channel {channel!r}: host.browser_executable found no binary on this "
            f"{host.name} box")
    if have_bundled:
        return _result(
            "browser_executable", "yellow", reason="browser_binary_not_found",
            observed=seen + " — the bundled browser is present and will be used instead",
            remedy=f'install the {channel} browser, or set BROWSER_CHANNEL="" to use the '
                   f'bundled browser deliberately',
        )
    return _result(
        "browser_executable", "red", reason="no_browser_binary",
        observed=seen + " and no bundled browser is unpacked either — nothing to launch",
        remedy=f"install the {channel} browser, or unpack the bundled one with "
               f"`python -m patchright install chromium`",
    )


def _bundled_browser_dirs(root):
    """The unpacked bundled-browser directories under `root` (never creates it)."""
    try:
        names = os.listdir(str(root))
    except OSError:
        return []
    return sorted(n for n in names if n.startswith("chromium"))


def headless_shell(browsers_root=None):
    """The fallback browser the automation package unpacked for itself.

    Yellow, never red: with a real Chrome present this is only the fallback, and
    `browser_executable` already refuses when BOTH are missing.
    """
    root = browsers_root if browsers_root is not None else _hosts.resolve().bundled_browsers_root()
    found = _bundled_browser_dirs(root)
    if found:
        return _result("headless_shell", "green",
                       observed=f"{', '.join(found)} under {root}")
    return _result(
        "headless_shell", "yellow", reason="bundled_browser_missing",
        observed=f"no chromium* directory under {root}",
        remedy="python -m patchright install chromium",
    )


def psutil(find_spec=importlib.util.find_spec):
    """psutil backs the orphan reaper, the profile-lock process table and the
    memory/CPU pressure probes. Yellow when absent: every one of those degrades
    to a documented fallback rather than failing."""
    try:
        spec = find_spec("psutil")
    except (ImportError, ValueError):
        spec = None
    if spec is not None:
        return _result("psutil", "green",
                       observed=f"psutil {_dist_version('psutil') or '(version unknown)'}")
    return _result(
        "psutil", "yellow", reason="psutil_missing",
        observed="psutil has no import spec — orphan reaping, profile-lock detection and "
                 "the pressure probes fall back to their reduced paths",
        remedy="pip install psutil",
    )


def node_for_injection_scan(which=shutil.which, script=None):
    """The prompt-injection scanner is a .cjs file this server injects into the
    page; node is what the STANDALONE behaviour test runs it under. Yellow — the
    in-page path works without node."""
    script = script if script is not None else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "injection_scan.cjs")
    node = which("node")
    if not os.path.isfile(script):
        return _result("node_for_injection_scan", "yellow", reason="injection_scan_missing",
                       observed=f"{script} not found — the in-page injection scan is disabled",
                       remedy="restore mcp_server/injection_scan.cjs from the repo")
    if not node:
        return _result("node_for_injection_scan", "yellow", reason="node_missing",
                       observed="node is not on PATH — the injection-scan behaviour test "
                                "cannot run (the in-page scan itself is unaffected)",
                       remedy="install Node and put it on PATH")
    return _result("node_for_injection_scan", "green",
                   observed=f"node at {node}; {os.path.basename(script)} present "
                            f"({os.path.getsize(script)} bytes)")


def _nearest_existing_ancestor(path, isdir):
    """The closest ancestor of `path` that IS a directory now, or None.

    Answers "would the launch path be able to create this tree?" without
    creating anything: `mkdir(parents=True)` succeeds exactly when the deepest
    directory that already exists is writable.
    """
    probe = os.path.abspath(path)
    while True:
        parent = os.path.dirname(probe)
        if parent == probe:                 # reached the root
            return parent if isdir(parent) else None
        if isdir(parent):
            return parent
        probe = parent


def state_dir(pinned=None, isdir=os.path.isdir, access=os.access, exists=os.path.exists):
    """The state directory the server will actually use — cookies, fingerprint
    snapshot, profiles, arsenal. REFUSAL, and the reason this instrument exists:

    `app_paths.data_dir()` falls through to the machine-wide app-data dir
    whenever ENTERJOBS_DATA_DIR is unset AND `<web-agent>/.session_cache/` does
    not exist, so an unpinned run silently shares one cookie jar across every
    copy of the workspace.  `launch.py` closes that by pinning (and creating) the
    repo-relative dir; a bare CLI run does not, which is exactly what
    `state_dir_unpinned` reports.  This instrument NEVER creates the directory —
    doing so would fix its own verdict behind the operator's back.  It resolves
    the pin exactly as `app_paths.data_dir()` does, `~` expansion included.

    WHAT IS RED AND WHAT IS ONLY YELLOW — the load-bearing distinction:

      green   the resolved dir exists and is writable.
      yellow  `state_dir_missing_creatable`: an EXPLICIT pin that does not exist
              yet, whose nearest existing ancestor is writable.  This is NOT a
              refusal.  The launch path has always created that tree on first
              use (`launch.py` mkdirs its pins; `browser_pool._resolve_profile_dir`
              and `app_paths.cache_dir` create on demand), so refusing it would
              take away a configuration that launches today — mcp_client_test
              points ENTERJOBS_DATA_DIR at a `wa_cacheN` it never creates before
              spawning the server.  The instrument says "it will be created"; it
              does not create it.
      red     only the states no launch can fix by itself:
              `state_dir_unpinned`        nothing pinned — data_dir() would fall
                                          through to the machine-wide app-data dir;
              `state_dir_uncreatable`     the nearest existing ancestor is not
                                          writable, so the tree cannot be made;
              `state_dir_not_a_directory` the pin exists and is a file;
              `state_dir_not_writable`    the dir exists and cannot be written.
    """
    target = pinned if pinned is not None else os.environ.get("ENTERJOBS_DATA_DIR")
    if not target:
        target = str(_pins.CACHE)
    # `~` is a supported input shape: app_paths.data_dir() and profile_dir() both
    # expanduser() their override, so an instrument that read the variable RAW
    # would call a working `ENTERJOBS_DATA_DIR=~/state` box red and — state_dir
    # being a REFUSAL instrument — refuse every browser tool on it.  This is
    # `Path(x).expanduser()`'s rule (data_dir()'s exact line) minus its
    # RuntimeError on an unresolvable `~user`: an instrument reports, never raises.
    target = os.path.expanduser(str(target))
    if isdir(target):
        if not access(target, os.W_OK):
            return _result(
                "state_dir", "red", reason="state_dir_not_writable",
                observed=f"{target} exists but is not writable by this process",
                remedy=f"grant write access to {target}, or point ENTERJOBS_DATA_DIR at a "
                       f"writable directory",
            )
        return _result("state_dir", "green", observed=f"{target} exists and is writable")

    if exists(target):
        return _result(
            "state_dir", "red", reason="state_dir_not_a_directory",
            observed=f"{target} exists but is not a directory",
            remedy=f"remove {target} or point ENTERJOBS_DATA_DIR at a directory",
        )

    # It does not exist. Nothing pinned it -> the fall-through this instrument
    # was written for; that one is red however creatable the path is.
    if os.path.abspath(target) == os.path.abspath(str(_pins.CACHE)):
        fallthrough = _hosts.resolve().platform_data_dir("EnterJobs")
        return _result(
            "state_dir", "red", reason="state_dir_unpinned",
            observed=f"{target} does not exist, so app_paths.data_dir() falls through to the "
                     f"machine-wide {fallthrough} — every copy of this workspace would share "
                     f"one cookie jar",
            remedy="start the server through web-agent/mcp_server/launch.py (it creates and "
                   "pins this directory), or set ENTERJOBS_DATA_DIR yourself",
        )

    # An explicit pin that is not there YET. The launch path creates it on the
    # way, exactly as it always has — so this is a note, not a refusal, as long
    # as the tree can actually be made.
    ancestor = _nearest_existing_ancestor(target, isdir)
    if ancestor is None or not access(ancestor, os.W_OK):
        return _result(
            "state_dir", "red", reason="state_dir_uncreatable",
            observed=f"ENTERJOBS_DATA_DIR={target} does not exist and cannot be created: "
                     + (f"its nearest existing ancestor {ancestor} is not writable"
                        if ancestor is not None else "no ancestor of it exists"),
            remedy=f"create {target} yourself, grant write access to its parent, or point "
                   f"ENTERJOBS_DATA_DIR at a writable location",
        )
    return _result(
        "state_dir", "yellow", reason="state_dir_missing_creatable",
        observed=f"ENTERJOBS_DATA_DIR={target} does not exist yet; the first launch creates it "
                 f"({ancestor} exists and is writable). This instrument does not create it.",
        remedy=f"nothing to do — start the server and it is created; run `mkdir -p {target}` "
               f"first if you want it there before the launch",
    )


def host_lock_selftest(host=None, workdir=None):
    """Does the host layer still classify a profile lock correctly?

    The lock classifier is what stops two browsers from opening one profile, and
    its truth is per-OS (a symlink on POSIX, a lock file plus the process table
    on Windows).  This self-test runs it on a THROWAWAY temp directory — never on
    a real profile: an empty dir must read 'free', and the same dir must read
    'stale' once this host's own lock names are planted in it.  The temp dir is
    removed again; nothing under the state dir is touched.
    """
    host = host if host is not None else _hosts.resolve()
    own = workdir is None
    workdir = workdir if workdir is not None else tempfile.mkdtemp(prefix="ew_lock_selftest_")
    try:
        empty = host.lock_state(workdir)
        for name in host.lock_names():
            try:
                with open(os.path.join(workdir, name), "w", encoding="utf-8") as fh:
                    fh.write("")
            except OSError:
                pass
        planted = host.lock_state(workdir)
        if empty == "free" and planted == "stale":
            return _result("host_lock_selftest", "green",
                           observed=f"host={host.name}: empty -> 'free', lock planted -> 'stale'")
        return _result(
            "host_lock_selftest", "red", reason="lock_state_selftest_failed",
            observed=f"host={host.name}: empty dir read {empty!r} (expected 'free'), "
                     f"dir with {', '.join(host.lock_names())} read {planted!r} "
                     f"(expected 'stale')",
            remedy="a profile lock cannot be classified on this host — report this with the "
                   "output of `python web-agent/mcp_server/doctor.py`; until it is fixed, close "
                   "any browser holding a profile before attaching to it",
        )
    finally:
        if own:
            shutil.rmtree(workdir, ignore_errors=True)


def profile_pool(data_dir=None):
    """The named-profile pool under the state dir. Informative only.

    Computes `<data_dir>/profiles` ITSELF and stats it. It must never call
    `browser_pool.profiles_root()`, which ends in `os.makedirs` — see this
    module's docstring.
    """
    base = data_dir if data_dir is not None else str(_app_paths.data_dir())
    root = os.path.join(base, "profiles")
    if not os.path.isdir(root):
        return _result("profile_pool", "green",
                       observed=f"{root} does not exist yet (0 profiles) — the first "
                                f"attach_profile creates it")
    try:
        names = sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)))
    except OSError as e:
        return _result("profile_pool", "yellow", reason="profile_pool_unreadable",
                       observed=f"{root} could not be listed: {e}",
                       remedy=f"grant read access to {root}")
    return _result("profile_pool", "green",
                   observed=f"{len(names)} profile(s) in {root}"
                            + (f": {', '.join(names[:8])}" if names else ""))


# ── the ordered set, the cache, and the refusal gate ─────────────────────────

#: evaluation order. Looked up BY NAME (never as captured function objects) so a
#: test's `setattr(preflight, "engine_matrix", ...)` is honoured by run_all().
INSTRUMENT_NAMES = (
    "python_version",
    "fastmcp_line",
    "mcp_line",
    "engine_matrix",
    "browser_executable",
    "headless_shell",
    "psutil",
    "node_for_injection_scan",
    "state_dir",
    "host_lock_selftest",
    "profile_pool",
)

#: each instrument's injectable sensing kwargs, as {run_all key: the instrument's
#: own parameter name}. THE KEYS ARE UNIQUE ACROSS THE WHOLE TABLE — that is what
#: makes `run_all(browser_host=...)` drive exactly one instrument. Two of them
#: used to collide: `host` named a parameter of BOTH browser_executable and
#: host_lock_selftest, and `version` one of BOTH fastmcp_line and mcp_line, so a
#: targeted injection silently drove two instruments at once. The functions keep
#: their natural parameter names (`host=`, `version=`) for a direct call; only the
#: run_all-level key is prefixed. `doctor_test` asserts the uniqueness.
INSTRUMENT_PARAMS = {
    "python_version": {"version_info": "version_info"},
    "fastmcp_line": {"fastmcp_version": "version"},
    "mcp_line": {"mcp_version": "version"},
    "engine_matrix": {"matrix": "matrix", "preferred": "preferred"},
    "browser_executable": {"browser_host": "host", "channel": "channel",
                           "bundled_present": "bundled_present"},
    "headless_shell": {"browsers_root": "browsers_root"},
    "psutil": {"find_spec": "find_spec"},
    "node_for_injection_scan": {"which": "which", "script": "script"},
    "state_dir": {"pinned": "pinned", "isdir": "isdir", "access": "access",
                  "exists": "exists"},
    "host_lock_selftest": {"lock_host": "host", "workdir": "workdir"},
    "profile_pool": {"data_dir": "data_dir"},
}

#: every legal run_all() injection key, for the unknown-key guard below.
INJECTION_KEYS = frozenset(k for params in INSTRUMENT_PARAMS.values() for k in params)

STATES = ("green", "yellow", "red")

# {name: (result, monotonic_time_of_evaluation)}
_CACHE = {}

# (envelope, monotonic_time) for the refusal currently standing, or None.
_STANDING = None


def run_all(fresh=False, **injections) -> list:
    """Every instrument, in order, as a list of results.

    Each answer is cached for TTL_SECONDS so the launch-path check costs nothing
    on a warm server; `fresh=True` re-senses everything.  Passing an instrument's
    own injectable kwarg always re-senses THAT instrument, which is how a test
    forces a state without an env hook — and that INJECTED answer is deliberately
    NOT written to the shared cache: a fake red must never be served to the next
    non-fresh caller (i.e. to the real launch path) for the rest of the TTL.

    The injection keys are INSTRUMENT_PARAMS' keys, unique across the table (see
    it), and an unrecognised one raises TypeError rather than being dropped — a
    misspelled injection that silently sensed for real would make a test claim to
    have forced a state it never forced.
    """
    unknown = sorted(set(injections) - INJECTION_KEYS)
    if unknown:                             # a typo must not silently sense for real
        raise TypeError(f"run_all() got unknown injection key(s) {unknown}; "
                        f"the legal keys are {sorted(INJECTION_KEYS)}")
    now = time.monotonic()
    results = []
    for name in INSTRUMENT_NAMES:
        kwargs = {param: injections[key]
                  for key, param in INSTRUMENT_PARAMS[name].items() if key in injections}
        if not fresh and not kwargs:
            cached = _CACHE.get(name)
            if cached is not None and (now - cached[1]) < TTL_SECONDS:
                results.append(cached[0])
                continue
        result = globals()[name](**kwargs)
        if not kwargs:                      # never cache an injected answer
            _CACHE[name] = (result, now)
        results.append(result)
    return results


def clear_cache() -> None:
    """Drop every cached answer and any standing refusal (tests; restart_browser)."""
    global _STANDING
    _CACHE.clear()
    _STANDING = None


def refusal_for(results) -> "dict | None":
    """The envelope for the first RED refusal instrument in `results`, or None."""
    for result in results:
        if result["instrument"] in REFUSAL_INSTRUMENTS and result["state"] == "red":
            return make_envelope(result)
    return None


def raise_if_refused(results=None, fresh=False, **injections) -> None:
    """The launch-path gate: run the checklist and raise PreflightRefusal on a red
    refusal instrument, caching it as the STANDING refusal so every tool that
    only calls `_require_alive_browser()` gets the same envelope."""
    global _STANDING
    results = results if results is not None else run_all(fresh=fresh, **injections)
    envelope = refusal_for(results)
    if envelope is None:
        _STANDING = None
        return
    _STANDING = (envelope, time.monotonic())
    raise PreflightRefusal(envelope)


def standing_refusal() -> "dict | None":
    """The refusal envelope currently standing, or None — with NO sensing on the
    healthy path (that is what keeps this off the cost of every tool call).

    Once a refusal is older than TTL_SECONDS it is re-sensed ONCE, so a box the
    operator has since fixed stops being refused without a restart. That re-sense
    only ever happens while already refusing.
    """
    global _STANDING
    if _STANDING is None:
        return None
    envelope, at = _STANDING
    if (time.monotonic() - at) < TTL_SECONDS:
        return envelope
    fresh_envelope = refusal_for(run_all(fresh=True))
    _STANDING = None if fresh_envelope is None else (fresh_envelope, time.monotonic())
    return fresh_envelope


def set_standing_refusal(envelope) -> None:
    """Install (or clear, with None) the standing refusal. Used by the tests that
    exercise `_require_alive_browser()` without breaking the box."""
    global _STANDING
    _STANDING = None if envelope is None else (envelope, time.monotonic())


def counts(results) -> dict:
    """{'green': n, 'yellow': n, 'red': n} over `results`."""
    return {state: sum(1 for r in results if r["state"] == state) for state in STATES}


def health_summary(results=None) -> dict:
    """What `get_system_health()` reports under its 'preflight' key: the state
    counts, the refusing instrument if any, and every non-green instrument."""
    results = results if results is not None else run_all()
    envelope = refusal_for(results)
    return {
        "counts": counts(results),
        "refusing": (envelope or {}).get("instrument"),
        "reason": (envelope or {}).get("reason"),
        "attention": [{"instrument": r["instrument"], "state": r["state"],
                       "reason": r["reason"], "remedy": r["remedy"]}
                      for r in results if r["state"] != "green"],
    }


def summary(results) -> str:
    """One line: 'preflight: 11/11 green' or 'preflight: RED <i>; YELLOW <i>'."""
    total = len(results)
    reds = [r["instrument"] for r in results if r["state"] == "red"]
    yellows = [r["instrument"] for r in results if r["state"] == "yellow"]
    if not reds and not yellows:
        return f"preflight: {total}/{total} green"
    parts = []
    if reds:
        parts.append("RED " + ", ".join(reds))
    if yellows:
        parts.append("YELLOW " + ", ".join(yellows))
    return "preflight: " + "; ".join(parts)
