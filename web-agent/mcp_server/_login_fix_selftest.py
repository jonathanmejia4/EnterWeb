#!/usr/bin/env python3.11
"""Self-test dispatcher for the stealth-login-fix epic (units U0–U4).

Usage:
    python3.11 mcp_server/_login_fix_selftest.py <unit_id>

Where <unit_id> is one of: u0a, u0b, u0c, u1a, u1b, u1c, u1d, u1e, u1f, u2,
u3a, u3b, u3c, u4.

Each sub-test is pure / in-process: NO real browser, NO real Chrome, NO real
network, NO psutil.process_iter, NO kill.  All fake state is created in memory
or under a tmpdir that is rmtree'd on exit.

Exits 0 on all PASS, nonzero on any FAIL.
"""
from __future__ import annotations

import os
import pathlib
import sys

# ---------------------------------------------------------------------------
# Make mcp_server importable without importing the heavy module.
# ---------------------------------------------------------------------------
_HERE = pathlib.Path(__file__).parent
_JOBSEARCH = _HERE.parent
for _p in (str(_JOBSEARCH), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# Shared result collector
# ---------------------------------------------------------------------------
_results: list[tuple[str, bool, str]] = []


def _record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    label = "PASS" if ok else "FAIL"
    msg = f"[{label}] {name}"
    if detail:
        msg += f" — {detail}"
    print(msg)


def _assert(name: str, condition: bool, detail: str = "") -> None:
    _record(name, condition, detail)


# ---------------------------------------------------------------------------
# U2 self-test: _detect_security_wall()
#
# The function is extracted from stealth_browser.py without importing the
# heavy module — same strategy as _tz_selftest.py.
# ---------------------------------------------------------------------------

def _load_detect_security_wall():
    """Extract and exec _detect_security_wall + its constants from stealth_browser.py
    without triggering heavy module-level side-effects (MCP server, asyncio loops, etc.).

    Returns the function and the two constant tuples as a 3-tuple:
        (fn, _GOOGLE_SIGNIN_HOST_SUFFIXES, _GOOGLE_WALL_SIGNATURES)
    """
    sb_path = _HERE / "stealth_browser.py"
    source = sb_path.read_text(encoding="utf-8")
    lines = source.splitlines()

    # --- Extract _GOOGLE_SIGNIN_HOST_SUFFIXES constant block ---
    # Find the assignment and collect until we hit the closing ')'.
    _collect_block = lambda start_marker: _extract_block(lines, start_marker)

    signin_block = _collect_block("_GOOGLE_SIGNIN_HOST_SUFFIXES")
    wall_sig_block = _collect_block("_GOOGLE_WALL_SIGNATURES")

    # --- Extract _detect_security_wall function body ---
    # Strategy: collect from `def _detect_security_wall` until we see a
    # zero-indented non-blank, non-comment line that is NOT part of the
    # function definition itself — i.e. we've returned to module scope.
    fn_lines: list[str] = []
    in_fn = False
    seen_indented = False  # have we passed the first indented (body) line?
    for i, line in enumerate(lines):
        if line.startswith("def _detect_security_wall"):
            in_fn = True
        if in_fn:
            # Detect end: after we've seen at least one indented body line,
            # a zero-indented non-blank line (def/class/assignment/decorator/
            # comment block starting at col 0) signals we've left the function.
            stripped = line.lstrip()
            is_blank = stripped == ""
            if not is_blank:
                indented = line[0] in (" ", "\t")
                if indented:
                    seen_indented = True
                elif seen_indented:
                    # Back at col 0 after body — function is done.
                    break
            fn_lines.append(line)

    assert fn_lines, "_detect_security_wall not found in stealth_browser.py"

    fn_src = "\n".join(fn_lines)

    # Build a minimal execution namespace — include everything the function
    # might resolve from the module namespace (Path, os, urllib.parse, etc.)
    import pathlib as _pathlib_mod
    import logging as _logging_mod
    _ns: dict = {
        "os": os,
        "Path": _pathlib_mod.Path,
        "pathlib": _pathlib_mod,
        "logging": _logging_mod,
        "__builtins__": __builtins__,
    }

    # Execute the constant definitions first
    exec("\n".join(signin_block), _ns)
    exec("\n".join(wall_sig_block), _ns)

    # Execute the function definition
    exec(fn_src, _ns)

    fn = _ns["_detect_security_wall"]
    signin_suffixes = _ns["_GOOGLE_SIGNIN_HOST_SUFFIXES"]
    wall_sigs = _ns["_GOOGLE_WALL_SIGNATURES"]
    return fn, signin_suffixes, wall_sigs


def _extract_block(lines: list[str], var_name: str) -> list[str]:
    """Extract a top-level constant assignment block (var_name = (...))."""
    result: list[str] = []
    in_block = False
    paren_depth = 0
    for line in lines:
        if not in_block:
            # Look for the start: `_VAR_NAME = (` or `_VAR_NAME = "..."` etc.
            if line.startswith(var_name + " ") or line.startswith(var_name + "="):
                in_block = True
        if in_block:
            result.append(line)
            paren_depth += line.count("(") - line.count(")")
            if paren_depth <= 0 and result:
                # Assignment complete (balanced parens or single-line)
                break
    return result


def _run_u2() -> None:
    """U2 self-test: _detect_security_wall — pure string function, no browser."""
    print("\n--- U2: _detect_security_wall ---")

    try:
        detect_fn, _signin_suffixes, _wall_sigs = _load_detect_security_wall()
    except Exception as e:
        _record("u2/load", False, f"Failed to load _detect_security_wall: {e}")
        return

    _record("u2/load", True, "function extracted from stealth_browser.py")

    # ── Case 1: wall text on accounts.google.com → structured event ──────────
    WALL_TEXT = (
        "Couldn't sign you in\n"
        "This browser or app may not be secure. "
        "Try using a different browser. If you're already using a supported "
        "browser, you can refresh your screen and try again.\n"
        "Learn more"
    )
    WALL_URL = "https://accounts.google.com/v3/signin/rejected"

    result = detect_fn(WALL_TEXT, WALL_URL)
    _assert(
        "u2/wall_detected_status",
        result is not None and result.get("status") == "blocked_by_security",
        f"got: {result}",
    )
    _assert(
        "u2/wall_detected_signature",
        result is not None and isinstance(result.get("signature"), str) and len(result["signature"]) > 0,
        f"signature: {result.get('signature') if result else None}",
    )
    _assert(
        "u2/wall_detected_snippet",
        result is not None and isinstance(result.get("snippet"), str) and len(result["snippet"]) > 0,
        f"snippet len: {len(result['snippet']) if result and result.get('snippet') else 0}",
    )
    _assert(
        "u2/wall_detected_host",
        result is not None and result.get("host") == "accounts.google.com",
        f"host: {result.get('host') if result else None}",
    )

    # ── Case 2: benign "secure" text on a non-signin host → None ─────────────
    BENIGN_TEXT = (
        "Senior Software Engineer — Make our infrastructure secure. "
        "We care about security and building secure systems. "
        "This role focuses on keeping our platform secure."
    )
    BENIGN_URL = "https://jobs.lever.co/somecompany/abc-123"

    benign_result = detect_fn(BENIGN_TEXT, BENIGN_URL)
    _assert(
        "u2/benign_nonsigin_host_is_none",
        benign_result is None,
        f"expected None, got: {benign_result}",
    )

    # ── Case 3: wall phrase but on a non-signin host → None (host-scoped) ────
    WALL_PHRASE_WRONG_HOST_TEXT = (
        "Couldn't sign you in. This browser or app may not be secure."
    )
    WRONG_HOST_URL = "https://careers.somecompany.com/apply"

    wrong_host_result = detect_fn(WALL_PHRASE_WRONG_HOST_TEXT, WRONG_HOST_URL)
    _assert(
        "u2/wall_phrase_non_signin_host_is_none",
        wrong_host_result is None,
        f"expected None (host-scoped), got: {wrong_host_result}",
    )

    # ── Case 4: empty / None text → None (never crash) ────────────────────────
    _assert(
        "u2/empty_text_is_none",
        detect_fn("", WALL_URL) is None,
        "empty string should return None",
    )
    _assert(
        "u2/none_text_is_none",
        detect_fn(None, WALL_URL) is None,
        "None text should return None",
    )
    _assert(
        "u2/none_url_is_none",
        detect_fn(WALL_TEXT, None) is None,
        "None url should return None",
    )

    # ── Case 5: accounts.youtube.com also fires ───────────────────────────────
    YT_WALL_TEXT = "may not be secure and you need to try a different browser"
    YT_URL = "https://accounts.youtube.com/signin/blocked"

    yt_result = detect_fn(YT_WALL_TEXT, YT_URL)
    _assert(
        "u2/youtube_signin_host_fires",
        yt_result is not None and yt_result.get("status") == "blocked_by_security",
        f"got: {yt_result}",
    )

    # ── Case 6: partial phrase match on 'secure' alone (too short) → None ────
    SHORT_TEXT = "The page is secure and fast."
    _assert(
        "u2/partial_secure_only_is_none",
        detect_fn(SHORT_TEXT, WALL_URL) is None,
        "bare 'secure' not in signature set",
    )

    # ── Case 7: exactly the shortest signature fires on accounts.google.com ──
    SHORTEST_SIG = "browser or app may not be secure"
    _assert(
        "u2/shortest_sig_fires",
        detect_fn(SHORTEST_SIG, WALL_URL) is not None,
        f"shortest known sig should fire on {WALL_URL}",
    )

    print()


# ---------------------------------------------------------------------------
# U3c self-test: resolve_security_wall_login()
#
# Injects a FAKE _pool whose methods are simple recorders; asserts the
# STRICT SEQUENCE (release → spawn → wait → relaunch) and the FAIL-CLOSED
# behaviour when release returns released=False.
#
# NO real browser / NO real Chrome / NO subprocess spawn / NO process kill.
# ---------------------------------------------------------------------------

def _run_u3c() -> None:
    """U3c self-test: resolve_security_wall_login — fake _pool, no real browser."""
    import asyncio
    import types

    print("\n--- U3c: resolve_security_wall_login ---")

    # ------------------------------------------------------------------
    # Extract resolve_security_wall_login from stealth_browser.py WITHOUT
    # importing the heavy module (same strategy as the U2 loader).
    # We collect the async function body between its @mcp.tool decorator
    # and the next @-decorated definition or top-level def/class.
    # ------------------------------------------------------------------
    sb_path = _HERE / "stealth_browser.py"
    source = sb_path.read_text(encoding="utf-8")
    lines = source.splitlines()

    fn_lines: list[str] = []
    in_fn = False
    seen_indented = False
    for line in lines:
        # Look for the async def, but skip decorator lines before it
        if "async def resolve_security_wall_login" in line:
            in_fn = True
        if in_fn:
            stripped = line.lstrip()
            is_blank = stripped == ""
            if not is_blank:
                indented = line[0] in (" ", "\t")
                if indented:
                    seen_indented = True
                elif seen_indented:
                    # Back at col 0 after body — function is done
                    break
            fn_lines.append(line)

    if not fn_lines:
        _record("u3c/load", False, "resolve_security_wall_login not found in stealth_browser.py")
        return
    _record("u3c/load", True, f"function body found ({len(fn_lines)} lines)")

    # Build a minimal async-capable namespace.
    import logging as _logging_mod
    import asyncio as _asyncio_mod

    # ------------------------------------------------------------------
    # Shared call log for ordering assertions
    # ------------------------------------------------------------------
    class _CallLog:
        def __init__(self):
            self.calls: list[str] = []

        def add(self, name: str) -> None:
            self.calls.append(name)

    # ------------------------------------------------------------------
    # CASE 1: HAPPY PATH — release→spawn→wait→relaunch in order
    # ------------------------------------------------------------------
    def _build_ns_happy(call_log: _CallLog, profile_dir: str = "/fake/profile"):
        """Build a namespace where every pool call succeeds."""
        import types as _types

        # Fake pool object
        class _FakePool:
            async def release_profile_for_handoff(self):
                call_log.add("release")
                return {"released": True, "profile_dir": profile_dir, "pid": 111}

            def spawn_plain_chrome_for_login(self, p, handoff):
                call_log.add("spawn")
                return {"spawned": True, "pid": 222, "argv": ["/fake/Chrome", f"--user-data-dir={p}"]}

            def wait_plain_chrome_exit(self, pid, poll_interval=1.0):
                call_log.add("wait")

        # Fake _ensure_session recorder
        async def _fake_ensure_session(url=None):
            call_log.add("relaunch")

        # Fake _cleanup (no-op)
        async def _fake_cleanup():
            pass

        # Fake _sample_health (no-op)
        def _fake_sample_health(event, data=None):
            pass

        # Fake enable_user_interaction (should NOT be called on the happy path)
        async def _fake_enable_user_interaction():
            call_log.add("enable_user_interaction_CALLED")
            return {"enabled": True}

        # Fake logger
        _logger = _logging_mod.getLogger("u3c_selftest")

        _ns: dict = {
            # builtins + stdlib
            "__builtins__": __builtins__,
            "os": os,
            "asyncio": _asyncio_mod,
            "platform": __import__("platform"),
            "logging": _logging_mod,
            # Module-level globals that resolve_security_wall_login accesses
            "_pool": _FakePool(),
            "_last_url": "https://accounts.google.com/sign-in",
            "_page": None,   # no existing page — skip pre-relaunch _cleanup
            "logger": _logger,
            # Functions called by the body
            "_ensure_session": _fake_ensure_session,
            "_cleanup": _fake_cleanup,
            "_sample_health": _fake_sample_health,
            "enable_user_interaction": _fake_enable_user_interaction,
        }
        return _ns

    # ------------------------------------------------------------------
    # CASE 2: FAIL-CLOSED — release returns released=False
    # ------------------------------------------------------------------
    def _build_ns_release_fail(call_log: _CallLog):
        class _FailPool:
            async def release_profile_for_handoff(self):
                call_log.add("release")
                return {"released": False, "reason": "pid_not_confirmed_dead", "profile_dir": "/fake/p"}

            def spawn_plain_chrome_for_login(self, p, handoff):
                # This must NOT be called when released=False
                call_log.add("spawn_FORBIDDEN")
                return {"spawned": True, "pid": 999, "argv": []}

            def wait_plain_chrome_exit(self, pid, poll_interval=1.0):
                call_log.add("wait_FORBIDDEN")

        async def _fake_ensure_session(url=None):
            call_log.add("relaunch_FORBIDDEN")

        async def _fake_cleanup():
            pass

        def _fake_sample_health(event, data=None):
            pass

        async def _fake_enable_user_interaction():
            call_log.add("enable_user_interaction")
            return {"enabled": True}

        _logger = _logging_mod.getLogger("u3c_selftest")

        return {
            "__builtins__": __builtins__,
            "os": os,
            "asyncio": _asyncio_mod,
            "platform": __import__("platform"),
            "logging": _logging_mod,
            "_pool": _FailPool(),
            "_last_url": "https://accounts.google.com/sign-in",
            "_page": None,
            "logger": _logger,
            "_ensure_session": _fake_ensure_session,
            "_cleanup": _fake_cleanup,
            "_sample_health": _fake_sample_health,
            "enable_user_interaction": _fake_enable_user_interaction,
        }

    # ------------------------------------------------------------------
    # Compile and run the function body in a fresh namespace.
    # Because resolve_security_wall_login is decorated with @mcp.tool()
    # and @measure_tool which are NOT available in our minimal ns, we
    # strip decorator lines before compiling (they appear as `@...` lines
    # before the `async def` header).
    # ------------------------------------------------------------------
    def _compile_fn(fn_lines_raw: list[str], ns: dict):
        # Strip leading decorator lines (lines starting with @) before 'async def'
        cleaned: list[str] = []
        past_def = False
        for line in fn_lines_raw:
            stripped = line.strip()
            if not past_def and (stripped.startswith("@") or stripped == ""):
                continue  # skip decorators before the def
            past_def = True
            cleaned.append(line)

        fn_src = "\n".join(cleaned)
        exec(compile(fn_src, "<u3c_selftest>", "exec"), ns)
        fn = ns.get("resolve_security_wall_login")
        return fn

    # ── CASE 1: happy path ────────────────────────────────────────────────────
    log1 = _CallLog()
    ns1 = _build_ns_happy(log1, profile_dir="/fake/warm_profile")
    fn1 = _compile_fn(fn_lines, ns1)

    if fn1 is None:
        _record("u3c/happy/compile", False, "failed to compile or locate function")
        return
    _record("u3c/happy/compile", True)

    result1 = asyncio.run(fn1())

    _assert(
        "u3c/happy/ok_true",
        result1.get("ok") is True,
        f"got: {result1}",
    )
    _assert(
        "u3c/happy/resumed_true",
        result1.get("resumed") is True,
        f"got resumed: {result1.get('resumed')}",
    )
    _assert(
        "u3c/happy/profile_dir",
        result1.get("profile_dir") == "/fake/warm_profile",
        f"got profile_dir: {result1.get('profile_dir')}",
    )

    # ORDER CHECK: release → spawn → wait → relaunch (in that order)
    order_ok = log1.calls == ["release", "spawn", "wait", "relaunch"]
    _assert(
        "u3c/happy/sequence_order",
        order_ok,
        f"call order: {log1.calls} (expected ['release','spawn','wait','relaunch'])",
    )

    # enable_user_interaction must NOT have been called on the happy path
    _assert(
        "u3c/happy/no_fallback",
        "enable_user_interaction_CALLED" not in log1.calls,
        f"full call log: {log1.calls}",
    )

    # ── CASE 2: fail-closed (released=False) ─────────────────────────────────
    log2 = _CallLog()
    ns2 = _build_ns_release_fail(log2)
    fn2 = _compile_fn(fn_lines, ns2)

    if fn2 is None:
        _record("u3c/failclosed/compile", False, "failed to compile")
        return
    _record("u3c/failclosed/compile", True)

    result2 = asyncio.run(fn2())

    _assert(
        "u3c/failclosed/ok_false",
        result2.get("ok") is False,
        f"got: {result2}",
    )
    _assert(
        "u3c/failclosed/stage_release",
        result2.get("stage") == "release",
        f"got stage: {result2.get('stage')}",
    )

    # spawn / wait / relaunch must NOT have been called (fail-closed)
    _assert(
        "u3c/failclosed/no_spawn",
        "spawn_FORBIDDEN" not in log2.calls,
        f"full call log: {log2.calls}",
    )
    _assert(
        "u3c/failclosed/no_wait",
        "wait_FORBIDDEN" not in log2.calls,
        f"full call log: {log2.calls}",
    )
    _assert(
        "u3c/failclosed/no_relaunch",
        "relaunch_FORBIDDEN" not in log2.calls,
        f"full call log: {log2.calls}",
    )
    # enable_user_interaction (in-place fallback) SHOULD have been called
    _assert(
        "u3c/failclosed/fallback_called",
        "enable_user_interaction" in log2.calls,
        f"full call log: {log2.calls}",
    )

    print()


# ---------------------------------------------------------------------------
# U4 self-test: switch_session()
#
# Extracts switch_session from stealth_browser.py WITHOUT importing the heavy
# module (same strategy as u3c).  Injects a FAKE _pool, stubbed
# _profile_lock_state / _pid_alive / _clear_stale_profile_lock /
# _try_claim_lease / _release_pool_slot, and fake _cleanup / _ensure_session.
# Real on-disk .ej_lease markers are created under a mkdtemp scratch dir and
# cleaned up on exit.
#
# Four behaviour cases (from the unit spec):
#   CASE-AVAILABLE    : lock 'free', no live .ej_lease → switched:true,
#                       _release_pool_slot+_try_claim_lease+_cleanup+
#                       _ensure_session all called.
#   CASE-IN-USE-LOCK  : lock 'live' → switched:false reason:'in_use',
#                       current session UNTOUCHED (no release/claim/cleanup/
#                       _ensure_session).
#   CASE-IN-USE-MARKER: lock 'free' but .ej_lease holds a LIVE pid →
#                       switched:false reason:'in_use', current session
#                       UNTOUCHED.
#   CASE-DEAD-RECLAIM : .ej_lease holds a DEAD pid → marker unlinked,
#                       switch proceeds switched:true.
#
# NO real browser / NO real Chrome / NO process scan / NO process kill.
# ---------------------------------------------------------------------------

def _run_u4() -> None:
    """U4 self-test: switch_session — fake pool + marker FS, no real browser."""
    import asyncio
    import tempfile
    import shutil
    import logging as _logging_mod

    print("\n--- U4: switch_session ---")

    # ------------------------------------------------------------------
    # Extract switch_session from stealth_browser.py without importing it.
    # Same strategy as _run_u3c: collect lines from 'async def switch_session'
    # to the next zero-indented non-blank line after the body.
    # ------------------------------------------------------------------
    sb_path = _HERE / "stealth_browser.py"
    source = sb_path.read_text(encoding="utf-8")
    lines = source.splitlines()

    fn_lines: list[str] = []
    in_fn = False
    seen_indented = False
    for line in lines:
        if "async def switch_session" in line:
            in_fn = True
        if in_fn:
            stripped = line.lstrip()
            is_blank = stripped == ""
            if not is_blank:
                indented = line[0] in (" ", "\t")
                if indented:
                    seen_indented = True
                elif seen_indented:
                    break
            fn_lines.append(line)

    if not fn_lines:
        _record("u4/load", False, "switch_session not found in stealth_browser.py")
        return
    _record("u4/load", True, f"function body found ({len(fn_lines)} lines)")

    # ------------------------------------------------------------------
    # Helper: compile the function in a given namespace, stripping the
    # decorator lines (@mcp.tool(), @measure_tool) that are not available
    # in our minimal ns.
    # ------------------------------------------------------------------
    def _compile_switch_session(fn_lines_raw: list[str], ns: dict):
        cleaned: list[str] = []
        past_def = False
        for line in fn_lines_raw:
            stripped = line.strip()
            if not past_def and (stripped.startswith("@") or stripped == ""):
                continue
            past_def = True
            cleaned.append(line)
        fn_src = "\n".join(cleaned)
        exec(compile(fn_src, "<u4_selftest>", "exec"), ns)
        return ns.get("switch_session")

    # ------------------------------------------------------------------
    # Shared call log class
    # ------------------------------------------------------------------
    class _CallLog:
        def __init__(self):
            self.calls: list[str] = []
        def add(self, name: str) -> None:
            self.calls.append(name)

    # ------------------------------------------------------------------
    # Build a namespace for a specific scenario.
    #
    # Parameters:
    #   profile_dir  - the resolved target dir (absolute path under tmpdir)
    #   lock_state   - what _profile_lock_state() returns: 'free'|'dead'|
    #                  'live'|'unknown'
    #   lease_pid    - if not None, write a .ej_lease marker in profile_dir
    #                  holding this pid before the test
    #   pid_alive    - callable(pid)->bool stub (replaces _pid_alive)
    #   call_log     - shared _CallLog instance
    #   current_leased - value of _pool._leased_profile_dir (may be None)
    # ------------------------------------------------------------------
    def _build_ns(
        profile_dir: str,
        lock_state: str,
        call_log: _CallLog,
        pid_alive_fn=lambda pid: False,
        current_leased: str = "/fake/current",
        claim_succeeds: bool = True,
        clear_stale_raises: bool = False,
    ) -> dict:
        import types

        # ── Fake pool ────────────────────────────────────────────────────
        class _FakePool:
            def __init__(self):
                self._leased_profile_dir = current_leased

        _logger = _logging_mod.getLogger("u4_selftest")

        # ── Fake browser_pool helpers ────────────────────────────────────
        # These are injected by the 'from anti_detection.browser_pool import ...'
        # inside switch_session.  We intercept that import by injecting a fake
        # module into sys.modules.
        def _fake_profile_lock_state(d):
            return lock_state

        def _fake_clear_stale_profile_lock(d):
            if clear_stale_raises:
                raise RuntimeError("simulated clear_stale failure")
            call_log.add("clear_stale_profile_lock")

        def _fake_pid_alive(pid):
            return pid_alive_fn(pid)

        def _fake_try_claim_lease(d):
            if claim_succeeds:
                call_log.add("try_claim_lease")
                return True
            call_log.add("try_claim_lease_FAIL")
            return False

        def _fake_release_pool_slot(d):
            call_log.add(f"release_pool_slot:{d}")

        # Build the fake browser_pool module and inject it so the 'from ...
        # import' inside switch_session finds our stubs.
        import sys as _sys
        _fake_bp_mod = types.ModuleType("anti_detection.browser_pool")
        _fake_bp_mod._profile_lock_state = _fake_profile_lock_state
        _fake_bp_mod._clear_stale_profile_lock = _fake_clear_stale_profile_lock
        _fake_bp_mod._pid_alive = _fake_pid_alive
        _fake_bp_mod._try_claim_lease = _fake_try_claim_lease
        _fake_bp_mod._release_pool_slot = _fake_release_pool_slot
        _fake_bp_mod._pool_slots = lambda: [profile_dir]
        _sys.modules["anti_detection"] = types.ModuleType("anti_detection")
        _sys.modules["anti_detection.browser_pool"] = _fake_bp_mod

        # ── Fake _cleanup / _ensure_session ─────────────────────────────
        async def _fake_cleanup():
            call_log.add("cleanup")

        async def _fake_ensure_session(url=None):
            call_log.add("ensure_session")

        def _fake_sample_health(event, data=None):
            pass

        return {
            "__builtins__": __builtins__,
            "os": os,
            "logging": _logging_mod,
            "logger": _logger,
            "_pool": _FakePool(),
            "_last_url": "https://accounts.google.com/sign-in",
            "_page": None,
            "_cleanup": _fake_cleanup,
            "_ensure_session": _fake_ensure_session,
            "_sample_health": _fake_sample_health,
        }

    # ------------------------------------------------------------------
    # mkdtemp scratch pool for real .ej_lease file ops
    # ------------------------------------------------------------------
    scratch = tempfile.mkdtemp(prefix="u4_selftest_")
    try:
        # ── CASE-AVAILABLE: lock 'free', no .ej_lease → switched:true ──────
        target_dir_avail = os.path.join(scratch, "profile_avail")
        os.makedirs(target_dir_avail, exist_ok=True)

        log_avail = _CallLog()
        ns_avail = _build_ns(
            profile_dir=target_dir_avail,
            lock_state="free",
            call_log=log_avail,
            pid_alive_fn=lambda pid: False,
            current_leased="/fake/current_avail",
            claim_succeeds=True,
        )
        fn_avail = _compile_switch_session(fn_lines, ns_avail)
        if fn_avail is None:
            _record("u4/available/compile", False, "failed to compile switch_session")
        else:
            _record("u4/available/compile", True)
            result_avail = asyncio.run(fn_avail(target_dir_avail))

            _assert(
                "u4/available/switched_true",
                result_avail.get("switched") is True,
                f"got: {result_avail}",
            )
            _assert(
                "u4/available/profile_matches",
                result_avail.get("profile") == target_dir_avail,
                f"got profile: {result_avail.get('profile')}",
            )
            # _release_pool_slot must have been called (for the current leased dir)
            release_calls = [c for c in log_avail.calls if c.startswith("release_pool_slot:")]
            _assert(
                "u4/available/release_called",
                len(release_calls) >= 1,
                f"call log: {log_avail.calls}",
            )
            # _try_claim_lease must have been called
            _assert(
                "u4/available/claim_called",
                "try_claim_lease" in log_avail.calls,
                f"call log: {log_avail.calls}",
            )
            # _cleanup must have been called
            _assert(
                "u4/available/cleanup_called",
                "cleanup" in log_avail.calls,
                f"call log: {log_avail.calls}",
            )
            # _ensure_session must have been called
            _assert(
                "u4/available/ensure_session_called",
                "ensure_session" in log_avail.calls,
                f"call log: {log_avail.calls}",
            )

        # ── CASE-IN-USE-LOCK: lock 'live' → switched:false, session untouched ──
        target_dir_lock = os.path.join(scratch, "profile_lock")
        os.makedirs(target_dir_lock, exist_ok=True)

        log_lock = _CallLog()
        ns_lock = _build_ns(
            profile_dir=target_dir_lock,
            lock_state="live",
            call_log=log_lock,
            current_leased="/fake/current_lock",
            claim_succeeds=True,
        )
        fn_lock = _compile_switch_session(fn_lines, ns_lock)
        if fn_lock is None:
            _record("u4/in_use_lock/compile", False, "failed to compile")
        else:
            _record("u4/in_use_lock/compile", True)
            result_lock = asyncio.run(fn_lock(target_dir_lock))

            _assert(
                "u4/in_use_lock/switched_false",
                result_lock.get("switched") is False,
                f"got: {result_lock}",
            )
            _assert(
                "u4/in_use_lock/reason_in_use",
                result_lock.get("reason") == "in_use",
                f"got reason: {result_lock.get('reason')}",
            )
            # ANTI-THEFT: none of these must be called
            release_calls_lock = [c for c in log_lock.calls if c.startswith("release_pool_slot:")]
            _assert(
                "u4/in_use_lock/no_release",
                len(release_calls_lock) == 0,
                f"call log: {log_lock.calls}",
            )
            _assert(
                "u4/in_use_lock/no_claim",
                "try_claim_lease" not in log_lock.calls,
                f"call log: {log_lock.calls}",
            )
            _assert(
                "u4/in_use_lock/no_cleanup",
                "cleanup" not in log_lock.calls,
                f"call log: {log_lock.calls}",
            )
            _assert(
                "u4/in_use_lock/no_ensure_session",
                "ensure_session" not in log_lock.calls,
                f"call log: {log_lock.calls}",
            )

        # ── CASE-IN-USE-MARKER: lock 'free' but .ej_lease holds a LIVE pid ──
        target_dir_marker = os.path.join(scratch, "profile_marker")
        os.makedirs(target_dir_marker, exist_ok=True)
        # Write a .ej_lease with a "live" pid (we'll stub _pid_alive to return True
        # for this specific pid)
        _LIVE_PID = 99991
        lease_path_marker = os.path.join(target_dir_marker, ".ej_lease")
        with open(lease_path_marker, "w") as _lf:
            _lf.write(str(_LIVE_PID))

        log_marker = _CallLog()
        ns_marker = _build_ns(
            profile_dir=target_dir_marker,
            lock_state="free",  # OS lock is free — only the .ej_lease is held
            call_log=log_marker,
            pid_alive_fn=lambda pid: pid == _LIVE_PID,
            current_leased="/fake/current_marker",
            claim_succeeds=True,
        )
        fn_marker = _compile_switch_session(fn_lines, ns_marker)
        if fn_marker is None:
            _record("u4/in_use_marker/compile", False, "failed to compile")
        else:
            _record("u4/in_use_marker/compile", True)
            result_marker = asyncio.run(fn_marker(target_dir_marker))

            _assert(
                "u4/in_use_marker/switched_false",
                result_marker.get("switched") is False,
                f"got: {result_marker}",
            )
            _assert(
                "u4/in_use_marker/reason_in_use",
                result_marker.get("reason") == "in_use",
                f"got reason: {result_marker.get('reason')}",
            )
            # .ej_lease must still exist (not stolen)
            _assert(
                "u4/in_use_marker/lease_still_exists",
                os.path.exists(lease_path_marker),
                ".ej_lease was unlinked when it should have been preserved (ANTI-THEFT)",
            )
            # Current session untouched
            release_calls_marker = [c for c in log_marker.calls if c.startswith("release_pool_slot:")]
            _assert(
                "u4/in_use_marker/no_release",
                len(release_calls_marker) == 0,
                f"call log: {log_marker.calls}",
            )
            _assert(
                "u4/in_use_marker/no_cleanup",
                "cleanup" not in log_marker.calls,
                f"call log: {log_marker.calls}",
            )
            _assert(
                "u4/in_use_marker/no_ensure_session",
                "ensure_session" not in log_marker.calls,
                f"call log: {log_marker.calls}",
            )

        # ── CASE-DEAD-RECLAIM: .ej_lease holds a DEAD pid → unlinked, switch ──
        target_dir_dead = os.path.join(scratch, "profile_dead")
        os.makedirs(target_dir_dead, exist_ok=True)
        _DEAD_PID = 99992
        lease_path_dead = os.path.join(target_dir_dead, ".ej_lease")
        with open(lease_path_dead, "w") as _lf:
            _lf.write(str(_DEAD_PID))

        log_dead = _CallLog()
        ns_dead = _build_ns(
            profile_dir=target_dir_dead,
            lock_state="free",
            call_log=log_dead,
            pid_alive_fn=lambda pid: False,  # DEAD
            current_leased="/fake/current_dead",
            claim_succeeds=True,
        )
        fn_dead = _compile_switch_session(fn_lines, ns_dead)
        if fn_dead is None:
            _record("u4/dead_reclaim/compile", False, "failed to compile")
        else:
            _record("u4/dead_reclaim/compile", True)
            result_dead = asyncio.run(fn_dead(target_dir_dead))

            # .ej_lease must have been unlinked (marker reclaimed)
            _assert(
                "u4/dead_reclaim/marker_unlinked",
                not os.path.exists(lease_path_dead),
                ".ej_lease with dead pid was NOT unlinked (reclaim failed)",
            )
            # Switch must have proceeded
            _assert(
                "u4/dead_reclaim/switched_true",
                result_dead.get("switched") is True,
                f"got: {result_dead}",
            )
            _assert(
                "u4/dead_reclaim/ensure_session_called",
                "ensure_session" in log_dead.calls,
                f"call log: {log_dead.calls}",
            )

    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    print()


# ---------------------------------------------------------------------------
# Dispatch table
# ---------------------------------------------------------------------------

def _run_stub(unit_id: str) -> None:
    """Placeholder for units not yet implemented in this file."""
    print(f"\n--- {unit_id.upper()}: (not yet implemented in this selftest file) ---")
    _record(f"{unit_id}/stub", False,
            f"selftest for {unit_id} not yet implemented; "
            f"this file covers u2 and u3c at this stage")


_DISPATCH = {
    "u2": _run_u2,
    "u3c": _run_u3c,
    "u4": _run_u4,
}


def main() -> None:
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <unit_id>", file=sys.stderr)
        print(f"Known units: {', '.join(_DISPATCH)}", file=sys.stderr)
        sys.exit(1)

    unit_id = sys.argv[1].lower()
    runner = _DISPATCH.get(unit_id)
    if runner is None:
        _run_stub(unit_id)
    else:
        runner()

    # Summary
    print("=" * 60)
    failed = [name for name, ok, _ in _results if not ok]
    total = len(_results)
    passed = total - len(failed)
    print(f"Results: {passed}/{total} PASS")
    if failed:
        print(f"FAILED: {', '.join(failed)}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
