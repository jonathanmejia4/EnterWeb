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
#
# Env: PYTHON=<interpreter> to pick the Python used (default: first of python3.11/3.12/3.13/python3 that is >= 3.11).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LINK=0; FORCE=0; NODEPS=0; TARGET=""
for a in "$@"; do case "$a" in --link) LINK=1;; --force) FORCE=1;; --no-deps) NODEPS=1;; -h|--help) sed -n '2,13p' "$0"; exit 0;; *) TARGET="$a";; esac; done

# ---- 1. interpreter ---------------------------------------------------------
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for c in python3.11 python3.12 python3.13 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then PY="$c"; break; fi
  done
fi
[ -n "$PY" ] || { echo "ERROR: need Python >= 3.11 on PATH (or set PYTHON=/path/to/python)"; exit 1; }
PYNAME="$(basename "$PY")"
echo "[install] python: $("$PY" -c 'import sys; print(sys.executable, sys.version.split()[0])')"

# ---- 2. python deps ----------------------------------------------------------
if [ "$NODEPS" = 1 ]; then echo "[install] --no-deps: skipping pip + browser install"; else
"$PY" -m pip install --upgrade -r "$HERE/requirements.txt"

# ---- 3. browser ----------------------------------------------------------------
# BROWSER_CHANNEL=chrome uses the real Google Chrome (best fingerprint). patchright can install it;
# on Linux that needs sudo, so fall back to a chromium build and tell the user what to change.
if "$PY" -m patchright install chrome >/dev/null 2>&1; then
  echo "[install] Google Chrome present (channel=chrome)"
else
  echo "[install] WARN: could not install Google Chrome via patchright — installing chromium instead."
  "$PY" -m patchright install chromium
  echo "[install]       set BROWSER_CHANNEL=chromium in .mcp.json (or install Chrome manually and keep chrome)."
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
# .mcp.json — merge, never clobber other servers
"$PY" - "$TARGET/.mcp.json" "$PYNAME" <<'PYEOF'
import json, os, sys
path, py = sys.argv[1], sys.argv[2]
cfg = {}
if os.path.exists(path):
    try: cfg = json.load(open(path))
    except Exception as e: print(f"  WARN: existing .mcp.json unreadable ({e}); rewriting"); cfg = {}
cfg.setdefault("mcpServers", {})["stealth-browser"] = {
    "type": "stdio", "command": py, "args": ["web-agent/mcp_server/launch.py"],
    "env": {"PYTHONDONTWRITEBYTECODE": "1", "SNAPSHOT_V2": "1", "BROWSER_ENGINE": "patchright",
            "BROWSER_CHANNEL": "chrome", "BROWSER_VISIBLE": "1", "ARSENAL_LOCAL": "1"}}
json.dump(cfg, open(path, "w"), indent=2); open(path, "a").write("\n")
print(f"  .mcp.json: stealth-browser -> {py} web-agent/mcp_server/launch.py")
PYEOF
# .gitignore hygiene for the project (browser state must never be committed)
if [ -d "$TARGET/.git" ]; then
  for pat in "web-agent/.session_cache/" "arsenal/arsenal.db" "__pycache__/"; do grep -qxF "$pat" "$TARGET/.gitignore" 2>/dev/null || echo "$pat" >> "$TARGET/.gitignore"; done
  echo "  .gitignore: browser state excluded"
fi
echo "[install] done. Restart Claude Code inside $TARGET so it loads .mcp.json, then try: /do <task>"
