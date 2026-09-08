"""_move_check — prove the host layer is a MOVE, not a rewrite.

Unit H lifted nine OS-branching sites out of browser_pool.py, stealth_browser.py,
launch.py and app_paths.py into web-agent/hosts/. "The critic diffs the moved
bodies" is a verify that passes with half the diff wrong, so this module does it
mechanically instead: for each moved function it extracts the ORIGINAL body from
git (`git show <ref>:<path>`), extracts the NEW body from the checked-out
hosts/ file, applies a small set of DECLARED transforms (renames, self-call
rewrites, expression substitutions — every one of them written down in
MOVES below, so nothing is normalised away silently), and asserts the two
abstract syntax trees are IDENTICAL.

Two modes, because the suite runs from a throwaway COPY of web-agent that has no
.git alongside it:

  full   — a git repo is reachable: original-vs-moved is compared directly.
           This is the real assertion. Run it this way from the checkout:
               .venv/Scripts/python web-agent/mcp_server/profile_upgrade/_move_check.py
  fixture— no git: each moved body is compared against the sha256 recorded in
           _moved_bodies.json, which was generated from git and is refreshed (and
           re-verified against git) by every full run.

A body that could NOT be moved verbatim is listed in EXEMPTIONS with the reason;
exemptions are printed but never counted as passes.
"""

import ast
import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_AGENT = os.path.dirname(os.path.dirname(HERE))
FIXTURE = os.path.join(HERE, "_moved_bodies.json")


# ── the moved set ────────────────────────────────────────────────────────────
# src_select / dst_select: a list of STEPS whose results are concatenated; each
# step is a list of selectors applied in sequence (chained) to narrow down.
#   body            all statements
#   after:N         statements from index N on
#   pick:a,b,c      those statement indices, in that order
#   ifbody:<test>   the body of the first `if` whose test unparses to <test>
#   trybody         the body of the first `try` in the selection
# Docstring CONTINUATION lines are re-indented to a common margin on both sides
# before comparing, because a function that moved into a class sits four spaces
# deeper; nothing else about a docstring is normalised.
# renames   : {old_name: new_name}     applied to the ORIGINAL side
# selfcalls : {func: attr}             f(x) -> self.attr(x), on the ORIGINAL side
# exprsub   : {unparsed: replacement}  whole-expression swap, on the ORIGINAL side
MOVES = [
    # ---- browser_pool.py -> hosts/base.py -------------------------------------
    {"name": "base._pid_alive",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_pid_alive"),
     "src_select": [["body"]],
     "dst": ("hosts/base.py", "_pid_alive"), "dst_select": [["body"]]},

    {"name": "base._profile_lock_state",
     "src": ("ee5f068^", "web-agent/anti_detection/browser_pool.py", "_profile_lock_state"),
     "src_select": [["body"]],
     "dst": ("hosts/base.py", "_profile_lock_state"), "dst_select": [["body"]],
     "note": "ee5f068^ = the body BEFORE the Windows branch was inserted; that branch is WindowsHost.lock_state"},

    {"name": "Host.clear_stale_lock",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_clear_stale_profile_lock"),
     "src_select": [["after:1"]],
     "dst": ("hosts/base.py", "Host.clear_stale_lock"), "dst_select": [["after:1"]],
     "exprsub": {"('SingletonLock', 'SingletonCookie', 'SingletonSocket', 'lockfile')": "self.lock_names()"}},

    {"name": "Host.copy_profile_dir",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "copy_profile_dir"),
     "src_select": [["after:1"]],
     "dst": ("hosts/base.py", "Host.copy_profile_dir"), "dst_select": [["after:1"]],
     "renames": {"_PROFILE_COPY_EXCLUDES": "excludes"}},

    {"name": "Host.cookie_count",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "profile_cookie_count"),
     "src_select": [["pick:4,5,6,7,8"]],
     "dst": ("hosts/base.py", "Host.cookie_count"), "dst_select": [["after:2"]],
     "note": "the dropped head is `sub = detect_profile_directory(...)`, which stays in browser_pool, "
             "and the candidates list, which is Host.cookie_db_candidates"},

    {"name": "Host.secure_write_json",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "write_named_cookie_json"),
     "src_select": [["pick:4", "trybody", "after:1"]],
     "dst": ("hosts/base.py", "Host.secure_write_json"), "dst_select": [["after:1"]],
     "renames": {"cookies": "obj"},
     "note": "the .bak / razed-jar guard above it stays in browser_pool.write_named_cookie_json"},

    {"name": "Host.chrome_pid_for_profile",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "find_chrome_pid_for_profile"),
     "src_select": [["body"]],
     "dst": ("hosts/base.py", "Host.chrome_pid_for_profile"), "dst_select": [["after:1"]],
     "selfcalls": {"_iter_chrome_processes": "iter_chrome_processes"}},

    {"name": "Host.platform_data_dir",
     "src": ("ee5f068", "web-agent/mcp_server/app_paths.py", "_platform_data_dir"),
     "src_select": [["pick:2,3"]],
     "dst": ("hosts/base.py", "Host.platform_data_dir"), "dst_select": [["after:1"]],
     "renames": {"_APP_NAME": "app_name"}},

    {"name": "Host.device_scale_factor",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_device_scale_factor"),
     "src_select": [["pick:3"]],
     "dst": ("hosts/base.py", "Host.device_scale_factor"), "dst_select": [["after:1"]]},

    {"name": "Host.spawn_server",
     "src": ("ee5f068", "web-agent/mcp_server/launch.py", "module"),
     "src_select": [["pick:18"]],
     "dst": ("hosts/base.py", "Host.spawn_server"), "dst_select": [["after:1"]],
     "exprsub": {"[sys.executable, str(TARGET), *sys.argv[1:]]": "argv",
                 "sys.executable": "argv[0]"}},

    # ---- stealth_browser.py -> hosts/base.py ----------------------------------
    {"name": "Host.memory_pressure",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_check_memory_pressure"),
     "src_select": [["pick:1,2,4,8,9,10,11,12"]],
     "dst": ("hosts/base.py", "Host.memory_pressure"), "dst_select": [["after:1"]],
     "note": "the macOS-only statements (3,5,6,7) are MacHost.memory_pressure; compressed_mb is now the parameter"},

    {"name": "Host.cpu_pressure",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_check_cpu_pressure"),
     "src_select": [["pick:1,2,3,4,5,7,8,9,10"]],
     "dst": ("hosts/base.py", "Host.cpu_pressure"), "dst_select": [["after:1"]],
     "note": "statement 6 is the win32 block, now WindowsHost.cpu_pressure"},

    {"name": "Host.drive_file_open_dialog",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "upload_file_os_dialog"),
     "src_select": [["pick:1,2"], ["ifbody:plat != 'Darwin'"]],
     "dst": ("hosts/base.py", "Host.drive_file_open_dialog"), "dst_select": [["after:1"]]},

    # ---- hosts/macos.py -------------------------------------------------------
    {"name": "macos._run_probe",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_run_probe"),
     "src_select": [["body"]],
     "dst": ("hosts/macos.py", "_run_probe"), "dst_select": [["body"]]},

    {"name": "macos._get_macos_pressure",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_get_macos_pressure"),
     "src_select": [["body"]],
     "dst": ("hosts/macos.py", "_get_macos_pressure"), "dst_select": [["body"]]},

    {"name": "macos._copy_to_clipboard",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_copy_to_clipboard"),
     "src_select": [["body"]],
     "dst": ("hosts/macos.py", "_copy_to_clipboard"), "dst_select": [["body"]]},

    {"name": "macos._ps_ax_processes",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_iter_chrome_processes"),
     "src_select": [["pick:2,3,4"]],
     "dst": ("hosts/macos.py", "_ps_ax_processes"), "dst_select": [["after:1"]]},

    {"name": "MacHost.memory_pressure",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_check_memory_pressure"),
     "src_select": [["pick:1,2,3,4,5,6,7"]],
     "dst": ("hosts/macos.py", "MacHost.memory_pressure"), "dst_select": [["pick:1,2,3,4,5,6,7"]],
     "note": "the added tail `return Host.memory_pressure(self, compressed_mb=compressed_mb)` is the "
             "spec-mandated split and is listed in EXEMPTIONS"},

    {"name": "MacHost.drive_file_open_dialog",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "upload_file_os_dialog"),
     "src_select": [["pick:1,2,4,5,6,7,8"]],
     "dst": ("hosts/macos.py", "MacHost.drive_file_open_dialog"), "dst_select": [["after:1"]]},

    {"name": "MacHost.platform_data_dir",
     "src": ("ee5f068", "web-agent/mcp_server/app_paths.py", "_platform_data_dir"),
     "src_select": [["ifbody:sys.platform == 'darwin'"]],
     "dst": ("hosts/macos.py", "MacHost.platform_data_dir"), "dst_select": [["after:1"]],
     "renames": {"_APP_NAME": "app_name"}},

    {"name": "MacHost.device_scale_factor",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_device_scale_factor"),
     "src_select": [["ifbody:sys.platform == 'darwin'"]],
     "dst": ("hosts/macos.py", "MacHost.device_scale_factor"), "dst_select": [["after:1"]],
     "renames": {"_SCREEN_W": "screen_w"}},

    # ---- hosts/windows.py -----------------------------------------------------
    {"name": "WindowsHost.lock_state",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_profile_lock_state"),
     "src_select": [["ifbody:os.name == 'nt'"]],
     "dst": ("hosts/windows.py", "WindowsHost.lock_state"), "dst_select": [["after:1"]],
     "selfcalls": {"find_chrome_pid_for_profile": "chrome_pid_for_profile"}},

    {"name": "WindowsHost.spawn_server",
     "src": ("ee5f068", "web-agent/mcp_server/launch.py", "module"),
     "src_select": [["ifbody:os.name == 'nt'"]],
     "dst": ("hosts/windows.py", "WindowsHost.spawn_server"), "dst_select": [["after:1"]],
     "exprsub": {"[sys.executable, str(TARGET), *sys.argv[1:]]": "argv"}},

    {"name": "WindowsHost.cpu_pressure",
     "src": ("ee5f068", "web-agent/mcp_server/stealth_browser.py", "_check_cpu_pressure"),
     "src_select": [["pick:1,2,3,4,5"], ["ifbody:sys.platform == 'win32'"]],
     "dst": ("hosts/windows.py", "WindowsHost.cpu_pressure"), "dst_select": [["after:1"]]},

    {"name": "WindowsHost.platform_data_dir",
     "src": ("ee5f068", "web-agent/mcp_server/app_paths.py", "_platform_data_dir"),
     "src_select": [["ifbody:os.name == 'nt'"]],
     "dst": ("hosts/windows.py", "WindowsHost.platform_data_dir"), "dst_select": [["after:1"]],
     "renames": {"_APP_NAME": "app_name"}},

    {"name": "WindowsHost.device_scale_factor",
     "src": ("ee5f068", "web-agent/anti_detection/browser_pool.py", "_device_scale_factor"),
     "src_select": [["ifbody:sys.platform == 'win32'"]],
     "dst": ("hosts/windows.py", "WindowsHost.device_scale_factor"), "dst_select": [["after:1"]]},

]

# Bodies that could NOT be moved token-for-token, each with the reason. These are
# NOT counted as passes; every one is covered by a behavioural check in
# hosts_test.py instead.
EXEMPTIONS = [
    ("Host.iter_processes + Host.iter_chrome_processes",
     "_iter_chrome_processes was split into enumeration (per-host, so WindowsHost can refuse the "
     "POSIX `ps` fallback) and the main-process filter (shared). The filter predicate is preserved "
     "verbatim; hosts_test asserts it against this process's own argv."),
    ("MacHost.memory_pressure tail",
     "the spec mandates the psutil path live once in base.Host, so MacHost ends with "
     "`return Host.memory_pressure(self, compressed_mb=compressed_mb)` where the original fell "
     "through. Statements 1-7 are checked verbatim above; the detail= strings are asserted "
     "character-for-character by hosts_test."),
    ("Host.is_chrome_process",
     "lifted out of _server_owns_browser's loop as a predicate (an expression, not a statement "
     "block). hosts_test asserts the full truth table for all three hosts, including the Windows "
     "chrome.exe FIX."),
    ("Host.parent_alive",
     "the original read `ppid` from the caller's loop variable; the method takes the process and "
     "reads it via Host._ppid. The POSIX predicate `ppid > 1 and psutil.pid_exists(ppid)` is "
     "otherwise unchanged. WindowsHost.parent_alive is a new implementation (a documented FIX)."),
    ("Host.kill",
     "new: the original was an inline `os.kill(pid, _signal.SIGTERM)` at the call site with no "
     "function to move. WindowsHost.kill is a documented FIX (soft == hard on Windows)."),
    ("LinuxHost.* fall-back overrides",
     "LinuxHost delegates memory_pressure / copy_to_clipboard / drive_file_open_dialog / "
     "platform_data_dir / device_scale_factor back to base.Host rather than repeating its "
     "bodies, so there is nothing to compare; hosts_test asserts each returns base.Host's "
     "answer (DPR 1.0, XDG data dir, no clipboard, the dialog refusal envelope)."),
    ("Host.flock",
     "new: the original was an inline `import fcntl` inside stealth_browser._namemap_update whose "
     "ImportError was swallowed on Windows. base.Host.flock is that fcntl structure; "
     "WindowsHost.flock is a msvcrt implementation and a documented Windows FIX."),
]

# Methods with no original at all — new interface, not moves.
NEW_METHODS = ["Host.lock_names", "Host.copy_lock_names", "Host.cookie_db_candidates",
               "Host.browser_executable / _browser_candidates", "Host.describe", "Host._ppid",
               "WindowsHost.pid_alive", "WindowsHost.is_chrome_process", "WindowsHost.parent_alive",
               "WindowsHost.kill", "WindowsHost.flock", "WindowsHost.iter_processes",
               "MacHost.iter_processes", "LinuxHost.* (explicit fall-back overrides)"]


# ── extraction ───────────────────────────────────────────────────────────────
def _find_def(tree, dotted):
    """The FunctionDef/AsyncFunctionDef (or Module, for 'module') named `dotted`."""
    if dotted == "module":
        return tree
    parts = dotted.split(".")
    node = tree
    for part in parts:
        found = None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and child.name == part:
                found = child
                break
        if found is None:
            raise KeyError(f"{dotted!r}: no {part!r}")
        node = found
    return node


def _apply_selector(stmts, sel):
    if sel == "body":
        return list(stmts)
    if sel == "trybody":
        for st in stmts:
            for n in ast.walk(st):
                if isinstance(n, ast.Try):
                    return list(n.body)
        raise KeyError("trybody: no try statement in selection")
    if sel.startswith("after:"):
        return list(stmts[int(sel.split(":", 1)[1]):])
    if sel.startswith("pick:"):
        return [stmts[int(i)] for i in sel.split(":", 1)[1].split(",")]
    if sel.startswith("ifbody:"):
        want = sel.split(":", 1)[1]
        for st in stmts:
            for n in ast.walk(st):
                if isinstance(n, ast.If) and ast.unparse(n.test) == want:
                    return list(n.body)
        raise KeyError(f"ifbody: no `if {want}` in selection")
    raise ValueError(f"unknown selector {sel!r}")


def _select(node, steps):
    out = []
    for chain in steps:
        stmts = list(node.body)
        for sel in chain:
            stmts = _apply_selector(stmts, sel)
        out.extend(stmts)
    return out


class _Rewriter(ast.NodeTransformer):
    def __init__(self, renames, selfcalls, exprsub):
        self.renames = renames or {}
        self.selfcalls = selfcalls or {}
        # longest first so a nested expression is replaced before its parts
        self.exprsub = sorted((exprsub or {}).items(), key=lambda kv: -len(kv[0]))

    def visit(self, node):
        if isinstance(node, ast.expr) and self.exprsub:
            try:
                text = ast.unparse(node)
            except Exception:
                text = None
            if text is not None:
                for old, new in self.exprsub:
                    if text == old:
                        return ast.parse(new, mode="eval").body
        return super().visit(node)

    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id in self.selfcalls:
            node.func = ast.Attribute(value=ast.Name(id="self", ctx=ast.Load()),
                                      attr=self.selfcalls[node.func.id], ctx=ast.Load())
        return node

    def visit_Name(self, node):
        if node.id in self.renames:
            node.id = self.renames[node.id]
        return node


def _dedent_docstrings(mod):
    """Re-indent docstring continuation lines to a common margin.

    A function moved into a class sits four spaces deeper, so its docstring's
    2nd..nth lines gain four spaces. That is indentation, not logic, and the
    spec asks for indentation to be normalised. Nothing else is touched, and
    non-docstring string literals (e.g. the AppleScript block) are left exactly
    as written so a real change inside one still shows up.
    """
    for node in ast.walk(mod):
        body = getattr(node, "body", None)
        if not isinstance(body, list) or not body:
            continue
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        first = body[0]
        if not (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            continue
        lines = first.value.value.split("\n")
        if len(lines) < 2:
            continue
        rest = [ln for ln in lines[1:] if ln.strip()]
        if not rest:
            continue
        margin = min(len(ln) - len(ln.lstrip()) for ln in rest)
        first.value.value = "\n".join(
            [lines[0]] + [(ln[margin:] if ln.strip() else ln.strip()) for ln in lines[1:]])
    return mod


def _normalise(stmts, renames=None, selfcalls=None, exprsub=None):
    mod = ast.Module(body=[ast.parse(ast.unparse(st)).body[0] for st in stmts], type_ignores=[])
    if renames or selfcalls or exprsub:
        mod = _Rewriter(renames, selfcalls, exprsub).visit(mod)
        ast.fix_missing_locations(mod)
    return ast.dump(_dedent_docstrings(mod))


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── sources ──────────────────────────────────────────────────────────────────
def _repo_root():
    """A checkout that can answer `git show ee5f068:...`, or None."""
    for cand in (os.environ.get("ENTERWEB_REPO"), os.path.dirname(WEB_AGENT),
                 os.path.dirname(os.path.realpath(WEB_AGENT)), os.getcwd()):
        if not cand:
            continue
        try:
            r = subprocess.run(["git", "-C", cand, "cat-file", "-e", "ee5f068^{commit}"],
                               capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                return cand
        except Exception:
            continue
    return None


def _git_source(repo, ref, path):
    r = subprocess.run(["git", "-C", repo, "show", f"{ref}:{path}"],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"git show {ref}:{path} failed: {r.stderr.strip()[:200]}")
    return r.stdout


def _dst_dump(entry):
    rel, dotted = entry["dst"]
    src = open(os.path.join(WEB_AGENT, rel), encoding="utf-8").read()
    node = _find_def(ast.parse(src), dotted)
    return _normalise(_select(node, entry["dst_select"]))


def _src_dump(entry, repo):
    ref, path, func = entry["src"]
    node = _find_def(ast.parse(_git_source(repo, ref, path)), func)
    return _normalise(_select(node, entry["src_select"]),
                      entry.get("renames"), entry.get("selfcalls"), entry.get("exprsub"))


# ── the check ────────────────────────────────────────────────────────────────
def run(write_fixture=False):
    """Returns (results, mode) where results is [(name, ok, detail)].

    write_fixture stays False when hosts_test calls this, so running the suite
    never writes into the checkout; the standalone CLI passes True to refresh
    _moved_bodies.json from git."""
    repo = _repo_root()
    mode = "full" if repo else "fixture"
    try:
        fixture = json.load(open(FIXTURE, encoding="utf-8"))
    except Exception:
        fixture = {}

    results = []
    refreshed = {}
    for entry in MOVES:
        name = entry["name"]
        try:
            dst = _dst_dump(entry)
        except Exception as e:
            results.append((name, False, f"could not extract the moved body: {type(e).__name__}: {e}"))
            continue
        if repo:
            try:
                src = _src_dump(entry, repo)
            except Exception as e:
                results.append((name, False, f"could not extract the original: {type(e).__name__}: {e}"))
                continue
            ok = src == dst
            results.append((name, ok, "identical to the original" if ok
                            else f"DIFFERS from {entry['src'][0]}:{entry['src'][1]}::{entry['src'][2]}"))
            refreshed[name] = _sha(src)
        else:
            want = fixture.get(name)
            if not want:
                results.append((name, False, "no recorded sha in _moved_bodies.json (run with a git checkout)"))
                continue
            ok = want == _sha(dst)
            results.append((name, ok, "matches the recorded original" if ok
                            else "DIFFERS from the sha recorded in _moved_bodies.json"))
    if repo and refreshed and write_fixture:
        with open(FIXTURE, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(refreshed, fh, indent=1, sort_keys=True)
            fh.write("\n")
    return results, mode


def main():
    results, mode = run(write_fixture=True)
    print(f"# _move_check mode={mode} ({'git' if mode == 'full' else 'recorded shas'})")
    for name, ok, detail in results:
        print(("PASS " if ok else "FAIL ") + f"moved verbatim: {name} — {detail}")
    for name, reason in EXEMPTIONS:
        print(f"EXEMPT {name} — {reason}")
    for name in NEW_METHODS:
        print(f"NEW    {name} — no original to move")
    print("RESULT:", sum(1 for _, ok, _ in results if ok), "/", len(results))
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
