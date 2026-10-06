#!/usr/bin/env bash
# EnterWeb installer — stealth-browser MCP for Claude Code (or any MCP client).
#
#   ./install.sh                         install Python deps + Google Chrome only
#   ./install.sh /path/to/project        ...and wire the server into that project (copies web-agent/, arsenal/,
#                                        skills/ -> .claude/commands/, writes/merges .mcp.json)
#   ./install.sh --link /path/to/project same, but web-agent/ and arsenal/ are SYMLINKED to this checkout
#                                        (one source of truth; `git pull` here updates every linked project)
#   ./install.sh --force ...             overwrite skill files that already exist in the project
#   ./install.sh --no-deps ...           skip pip + Chrome install (machine already provisioned)
#   ./install.sh --pi [/path/to/project] Raspberry Pi 5 / arm64 Linux: pinned deps (requirements-pi.txt) in a
#                                        venv at ./.venv-pi, the distro Chromium via platform/pi/bin/google-chrome,
#                                        and .mcp.json pointing at platform/pi/bin/stealth-mcp (docs/RASPBERRY_PI.md)
#
# Env: PYTHON=<interpreter> to pick the Python used (default: first of python3.11/3.12/3.13/python3 that is >= 3.11).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LINK=0; FORCE=0; NODEPS=0; PI=0; TARGET=""
for a in "$@"; do case "$a" in --link) LINK=1;; --force) FORCE=1;; --no-deps) NODEPS=1;; --pi) PI=1;; -h|--help) sed -n '2,16p' "$0"; exit 0;; *) TARGET="$a";; esac; done

# ---- 1. interpreter ---------------------------------------------------------
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for c in python3.11 python3.12 python3.13 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then PY="$c"; break; fi
  done
fi
[ -n "$PY" ] || { echo "ERROR: need Python >= 3.11 on PATH (or set PYTHON=/path/to/python)"; exit 1; }
if [ "$PI" = 1 ]; then
  # Pi OS ships an externally-managed system Python: everything goes into a private venv.
  if [ ! -x "$HERE/.venv-pi/bin/python" ]; then "$PY" -m venv "$HERE/.venv-pi"; fi
  PY="$HERE/.venv-pi/bin/python"
fi
PYNAME="$(basename "$PY")"
echo "[install] python: $("$PY" -c 'import sys; print(sys.executable, sys.version.split()[0])')"

# ---- 2. python deps ----------------------------------------------------------
if [ "$NODEPS" = 1 ]; then echo "[install] --no-deps: skipping pip + browser install"; else
if [ "$PI" = 1 ]; then
  "$PY" -m pip install -r "$HERE/requirements-pi.txt"
else
  "$PY" -m pip install --upgrade -r "$HERE/requirements.txt"
fi

# ---- 3. browser ----------------------------------------------------------------
# BROWSER_CHANNEL=chrome uses the real Google Chrome (best fingerprint). patchright can install it;
# on Linux that needs sudo, so fall back to a chromium build and tell the user what to change.
if [ "$PI" = 1 ]; then
  # No Linux-arm64 Google Chrome exists; the shim execs the distro Chromium (Wayland, GPU via ANGLE/GLES).
  if [ -x /usr/lib/chromium/chromium ]; then echo "[install] distro Chromium found (used via platform/pi/bin/google-chrome)"
  else echo "[install] WARN: /usr/lib/chromium/chromium not found — install it: sudo apt install chromium"; fi
elif "$PY" -m patchright install chrome >/dev/null 2>&1; then
  echo "[install] Google Chrome present (channel=chrome)"
else
  echo "[install] WARN: could not install Google Chrome via patchright — installing chromium instead."
  "$PY" -m patchright install chromium
  echo "[install]       set BROWSER_CHANNEL=chromium + STEALTH_ACCEPT_BUNDLED_CHROMIUM=1 in .mcp.json (the server"
  echo "[install]       refuses bundled Chromium by default — it is a detection risk), or install Chrome and keep chrome."
fi
fi

# ---- 4. self-check (no browser launch) ------------------------------------------
"$PY" - <<PYEOF
import importlib, sys
for m in ("fastmcp", "mcp", "patchright", "playwright", "browserforge", "psutil", "httpx", "requests", "yaml"):
    importlib.import_module(m)
sys.path.insert(0, "$HERE/web-agent")
import anti_detection.browser_pool, mcp_server._security_middleware  # noqa
print("[install] imports OK")
PYEOF

[ -n "$TARGET" ] || { echo "[install] done (no project wired — pass a project dir to wire one)"; exit 0; }

# ---- 5. wire a project -----------------------------------------------------------
mkdir -p "$TARGET"; TARGET="$(cd "$TARGET" && pwd)"
echo "[install] wiring $TARGET"
if [ "$LINK" = 1 ]; then
  for d in web-agent arsenal; do
    if [ -e "$TARGET/$d" ] && [ ! -L "$TARGET/$d" ]; then echo "  skip $d: a real directory already exists (remove it or drop --link)"; else ln -sfn "$HERE/$d" "$TARGET/$d"; echo "  link $d -> $HERE/$d"; fi
  done
else
  rsync -a --exclude='.session_cache' --exclude='__pycache__' --exclude='*.bak_*' --exclude='*.pyc' "$HERE/web-agent/" "$TARGET/web-agent/"
  mkdir -p "$TARGET/arsenal"; cp -n "$HERE/arsenal/CUSTOM_FORM_ARSENAL.md" "$TARGET/arsenal/" 2>/dev/null || true
  echo "  copied web-agent/ and arsenal/ (an existing arsenal.db is left alone)"
fi
# per-project browser state lives INSIDE the project, never shared between projects
mkdir -p "$TARGET/web-agent/.session_cache/chrome_profile"
cp -n "$HERE/docs/SESSION_CACHE_README.txt" "$TARGET/web-agent/.session_cache/README.txt" 2>/dev/null || true
# skills (Claude Code slash commands)
mkdir -p "$TARGET/.claude/commands"
shopt -s nullglob
for f in "$HERE"/skills/*.md; do
  b="$(basename "$f")"
  if [ -e "$TARGET/.claude/commands/$b" ] && [ "$FORCE" != 1 ]; then echo "  keep existing skill $b (use --force to overwrite)"; else cp "$f" "$TARGET/.claude/commands/$b"; echo "  skill $b"; fi
done
# same skills, again, as the plain $TARGET/skills/ dir the MCP server's own fetch_skill tool
# reads off disk (ENTERJOBS_SKILLS_LOCAL_DIR) -- this is what makes fetch_skill() fully local
# with no server/API key, independent of the .claude/commands slash-command copy above.
mkdir -p "$TARGET/skills"
for f in "$HERE"/skills/*.md; do
  b="$(basename "$f")"
  if [ -e "$TARGET/skills/$b" ] && [ "$FORCE" != 1 ]; then echo "  keep existing skills/$b (use --force to overwrite)"; else cp "$f" "$TARGET/skills/$b"; echo "  skills/$b (fetch_skill local dir)"; fi
done
# .mcp.json — merge, never clobber other servers
PI_CMD=""; [ "$PI" = 1 ] && PI_CMD="$HERE/platform/pi/bin/stealth-mcp"
"$PY" - "$TARGET/.mcp.json" "$PYNAME" "$PI_CMD" "$TARGET" <<'PYEOF'
import json, os, sys
path, py, pi_cmd, project = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
cfg = {}
if os.path.exists(path):
    try: cfg = json.load(open(path))
    except Exception as e: print(f"  WARN: existing .mcp.json unreadable ({e}); rewriting"); cfg = {}
cfg.setdefault("mcpServers", {})["stealth-browser"] = {
    "type": "stdio", "command": py, "args": ["web-agent/mcp_server/launch.py"],
    "env": {"PYTHONDONTWRITEBYTECODE": "1", "SNAPSHOT_V2": "1", "BROWSER_ENGINE": "patchright",
            "BROWSER_CHANNEL": "chrome", "BROWSER_VISIBLE": "1", "ARSENAL_LOCAL": "1"}}
if pi_cmd:   # Pi: the wrapper sets PATH (Chromium shim), Wayland env, pool size 1 and the venv python
    srv = cfg["mcpServers"]["stealth-browser"]; srv["command"] = pi_cmd; srv["args"] = [project]
    print(f"  .mcp.json: stealth-browser -> {pi_cmd} {project}")
else:
    print(f"  .mcp.json: stealth-browser -> {py} web-agent/mcp_server/launch.py")
json.dump(cfg, open(path, "w"), indent=2); open(path, "a").write("\n")
PYEOF
# .gitignore hygiene for the project (browser state must never be committed)
if [ -d "$TARGET/.git" ]; then
  for pat in "web-agent/.session_cache/" "arsenal/arsenal.db" "__pycache__/"; do grep -qxF "$pat" "$TARGET/.gitignore" 2>/dev/null || echo "$pat" >> "$TARGET/.gitignore"; done
  echo "  .gitignore: browser state excluded"
fi
echo "[install] done. Restart Claude Code inside $TARGET so it loads .mcp.json, then try: /do <task>"
