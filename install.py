#!/usr/bin/env python3
"""EnterWeb project wiring — the cross-platform half of install.sh (no rsync, no symlinks, no bash).

    python install.py /path/to/project            wire the stealth-browser MCP into that project
    python install.py --force /path/to/project    overwrite skill files that already exist there
    python install.py --python C:/.../python.exe  interpreter to record in .mcp.json (default: this one)
    python install.py --profiles work,school,fun  pre-create named profiles in the project's pool

What it does (identical to install.sh's wiring step):
  copies web-agent/ (minus .session_cache, __pycache__, *.bak_*, *.pyc) and arsenal/CUSTOM_FORM_ARSENAL.md
  into the project, drops skills/*.md into <project>/.claude/commands/ and <project>/skills/, creates
  <project>/web-agent/.session_cache/chrome_profile (the per-project browser state — never shared,
  never committed), merges the "stealth-browser" server into <project>/.mcp.json without touching other
  servers, and adds the state dirs to the project's .gitignore when it is a git repo.

Per-directory isolation: every project wired this way gets its OWN cookie pool and profiles under its
own web-agent/.session_cache (launch.py pins the paths from its own location). Named profiles inside a
pool (work / school / fun ...) are directories under .session_cache/profiles/<name>/ — attach_profile(name)
launches Chrome on one; save_profile(name) snapshots the live one.

Deps are NOT installed here: run `python -m pip install -r requirements.txt` and
`python -m patchright install chrome` (or install.sh, which does both) in the interpreter you pass.
On Windows use a dedicated venv (python -m venv .venv) — see README "Windows".
"""
import argparse
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
EXCLUDE_DIRS = {".session_cache", "__pycache__"}


def _copy_tree(src, dst):
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        rel = os.path.relpath(root, src)
        out = os.path.join(dst, rel) if rel != "." else dst
        os.makedirs(out, exist_ok=True)
        for f in files:
            if f.endswith(".pyc") or ".bak_" in f:
                continue
            shutil.copy2(os.path.join(root, f), os.path.join(out, f))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project")
    ap.add_argument("--force", action="store_true", help="overwrite existing skill files")
    ap.add_argument("--python", default=sys.executable, help="interpreter recorded in .mcp.json")
    ap.add_argument("--profiles", default="", help="comma-separated named profiles to pre-create")
    ap.add_argument("--visible", default="1", help="BROWSER_VISIBLE (1 = a real window)")
    a = ap.parse_args()

    target = os.path.abspath(a.project)
    os.makedirs(target, exist_ok=True)
    print(f"[install] wiring {target}")

    _copy_tree(os.path.join(HERE, "web-agent"), os.path.join(target, "web-agent"))
    os.makedirs(os.path.join(target, "arsenal"), exist_ok=True)
    md = os.path.join(target, "arsenal", "CUSTOM_FORM_ARSENAL.md")
    if not os.path.exists(md):
        shutil.copy2(os.path.join(HERE, "arsenal", "CUSTOM_FORM_ARSENAL.md"), md)
    print("  copied web-agent/ and arsenal/ (an existing arsenal.db is left alone)")

    cache = os.path.join(target, "web-agent", ".session_cache")
    os.makedirs(os.path.join(cache, "chrome_profile"), exist_ok=True)
    readme = os.path.join(cache, "README.txt")
    if not os.path.exists(readme):
        shutil.copy2(os.path.join(HERE, "docs", "SESSION_CACHE_README.txt"), readme)
    for name in [p.strip() for p in a.profiles.split(",") if p.strip()]:
        os.makedirs(os.path.join(cache, "profiles", name), exist_ok=True)
        print(f"  profile pool: {name}")

    cmds = os.path.join(target, ".claude", "commands")
    os.makedirs(cmds, exist_ok=True)
    for f in sorted(os.listdir(os.path.join(HERE, "skills"))):
        if not f.endswith(".md"):
            continue
        dst = os.path.join(cmds, f)
        if os.path.exists(dst) and not a.force:
            print(f"  keep existing skill {f} (use --force to overwrite)")
        else:
            shutil.copy2(os.path.join(HERE, "skills", f), dst)
            print(f"  skill {f}")
    # same skills, again, as the plain <project>/skills/ dir the MCP server's own fetch_skill
    # tool can read off disk (ENTERJOBS_SKILLS_LOCAL_DIR) -- mirrors install.sh, so fetch_skill
    # can run fully local with no server/API key on a box wired by either installer.
    local_skills = os.path.join(target, "skills")
    os.makedirs(local_skills, exist_ok=True)
    for f in sorted(os.listdir(os.path.join(HERE, "skills"))):
        if not f.endswith(".md"):
            continue
        dst = os.path.join(local_skills, f)
        if os.path.exists(dst) and not a.force:
            print(f"  keep existing skills/{f} (use --force to overwrite)")
        else:
            shutil.copy2(os.path.join(HERE, "skills", f), dst)
            print(f"  skills/{f} (fetch_skill local dir)")

    mcp_path = os.path.join(target, ".mcp.json")
    cfg = {}
    if os.path.exists(mcp_path):
        try:
            cfg = json.load(open(mcp_path, encoding="utf-8"))
        except Exception as e:
            print(f"  WARN: existing .mcp.json unreadable ({e}); rewriting")
            cfg = {}
    cfg.setdefault("mcpServers", {})["stealth-browser"] = {
        "type": "stdio", "command": a.python, "args": ["web-agent/mcp_server/launch.py"],
        "env": {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "SNAPSHOT_V2": "1",
                "BROWSER_ENGINE": "patchright", "BROWSER_CHANNEL": "chrome",
                "BROWSER_VISIBLE": str(a.visible), "ARSENAL_LOCAL": "1"}}
    with open(mcp_path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    print(f"  .mcp.json: stealth-browser -> {a.python} web-agent/mcp_server/launch.py")

    if os.path.isdir(os.path.join(target, ".git")):
        gi = os.path.join(target, ".gitignore")
        have = set()
        if os.path.exists(gi):
            have = {l.strip() for l in open(gi, encoding="utf-8")}
        with open(gi, "a", encoding="utf-8") as fh:
            for pat in ("web-agent/.session_cache/", "arsenal/arsenal.db", "__pycache__/"):
                if pat not in have:
                    fh.write(pat + "\n")
        print("  .gitignore: browser state excluded")
    print(f"[install] done. Restart Claude Code inside {target} so it loads .mcp.json, then try: /do <task>")


if __name__ == "__main__":
    main()
