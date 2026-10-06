# EnterWeb on a Raspberry Pi 5 / arm64 Linux

Verified on a Raspberry Pi 5 (8 GB), Raspberry Pi OS trixie (arm64), labwc/Wayland, Python 3.13.
The engine is unchanged; everything Pi-specific lives in `platform/pi/` and `requirements-pi.txt`.

## Why it needs its own setup
- **No Google Chrome for Linux-arm64.** `platform/pi/bin/google-chrome` is a shim that execs the
  distro Chromium binary (`/usr/lib/chromium/chromium`) directly — not the `/usr/bin/chromium`
  wrapper, so the wrapper's `--load-extension` / `--force-renderer-accessibility` flags never reach
  the stealth browser. It adds Wayland + ANGLE/GLES (GPU on the V3D), `--password-store=basic`, the
  Wayland text-input flags (on-screen keyboard) and dark mode, and sources the distro's public
  Chromium API keys from `/etc/chromium.d/apikeys` at runtime (nothing is copied).
  `web-agent/anti_detection/chrome_locator.py` finds the shim because the launcher puts
  `platform/pi/bin` first on `PATH`; `exec` keeps the PID and the CDP pipe fds Patchright passes in.
  Patchright's bundled Chromium is neither installed nor used.
- **Pinned dependencies.** `requirements-pi.txt` pins Patchright 1.58.2, fastmcp 2.14.4 and
  mcp 1.26.0 (all pure-Python or aarch64 wheels). fastmcp 3.x/4.x and newer fakeredis break the
  server — keep the pins until re-verified. Pi OS's system Python is externally managed, so the
  installer uses a venv at `.venv-pi/`.
- **Memory.** Server + Chromium is ~600 MB PSS with one light page; heavy pages go higher. A Pi 5
  (4–8 GB) is fine; 1 GB boards (Pi 3) cannot hold it next to a desktop session.

## Install
```bash
sudo apt install chromium            # if not already present
git clone <EnterWeb repo> && cd EnterWeb
./install.sh --pi /path/to/project   # venv + pinned deps, then wires the project
```
`--pi` writes `.mcp.json` with `command = <EnterWeb>/platform/pi/bin/stealth-mcp` and
`args = [<project>]`. The wrapper sets `PATH` (shim first), `WAYLAND_DISPLAY`/`XDG_RUNTIME_DIR`,
`STEALTH_PROFILE_POOL_SIZE=1` (only matters if you unpin the profile; by default `launch.py` pins
`<project>/web-agent/.session_cache/chrome_profile`, the profile the touch browser below shares) and the
usual `BROWSER_*` defaults, then runs `web-agent/mcp_server/launch.py` with the venv's Python.
Server stderr goes to `<project>/web-agent/.session_cache/stealth-mcp.log`.

## Drive it from another machine (no network port)
MCP is stdio, so SSH is the transport — nothing listens on the network. In the other machine's
MCP config:
```json
"stealth-browser-pi": {
  "type": "stdio",
  "command": "ssh",
  "args": ["-i", "<path-to-ssh-key>", "-o", "BatchMode=yes",
           "<user>@<pi-host>", "<EnterWeb>/platform/pi/bin/stealth-mcp", "<project>"]
}
```
The browser window appears on the Pi's own screen. A client running on the Pi itself uses
`"command": "<EnterWeb>/platform/pi/bin/stealth-mcp", "args": ["<project>"]` (what `install.sh --pi`
writes).

## Fully local: no API calls for skills or the arsenal
`install.sh --pi` deploys `skills/*.md` into `<project>/skills/` (in addition to the
`.claude/commands/` copy used for Claude Code's own slash commands) and
`arsenal/CUSTOM_FORM_ARSENAL.md` into `<project>/arsenal/`. `platform/pi/bin/stealth-mcp` sets:
- `ENTERJOBS_DEV_LOCAL_SKILLS=1` + `ENTERJOBS_SKILLS_LOCAL_DIR=<project>/skills` — `fetch_skill`
  reads the `.md` straight off disk (source `"local"`) instead of calling the Skills API.
- `ARSENAL_LOCAL=1` (already the default) + `ARSENAL_MD=<project>/arsenal/CUSTOM_FORM_ARSENAL.md`
  — `query_arsenal` / `append_arsenal` / `record_arsenal_attempt` run entirely against an
  on-device SQLite (`arsenal/arsenal.db`), which `mcp_server/_local_arsenal.py` seeds from that
  markdown's `##`/`###` sections the first time the DB is empty (idempotent — safe on every
  startup, never duplicates rows).
- `ENTERJOBS_API_URL` / `ENTERJOBS_SKILLS_API_URL` / `ENTERJOBS_API_KEY` / `ENTERLEADS_API_KEY`
  explicitly `unset`, so no stray env var gets picked up by habit.

That env unset is belt-and-suspenders, not the actual guard: `skills_client.fetch_skill_cached`
checks `ENTERJOBS_DEV_LOCAL_SKILLS=1` FIRST and, when set, always tries the on-disk skill before
any cache and NEVER falls through to the network branch — even if a key is configured via
`config.yml` (`enterleads.api_key`) or a leftover `ENTERLEADS_API_KEY`. A cache entry (fresh,
stale, or foreign-owned from a prior run under a different user) can never shadow a live edit to
the on-disk `.md` either, since local is tried before the cache, not after it.

No API key, no `ENTERJOBS_API_URL`, and no outbound network call happen for either tool — the Pi
never needs connectivity to use skills or the arsenal. **To add a skill:** drop a `<name>.md`
file into `<project>/skills/` (same format as the shipped ones); `fetch_skill("<name>")` picks it
up on the next call, no restart needed. **To add arsenal entries by hand:** edit
`arsenal/CUSTOM_FORM_ARSENAL.md` and delete `arsenal/arsenal.db` to force a reseed (or just keep
using `append_arsenal` from a live run, which writes straight to the DB).

## Optional: touch "Browser" app for signing in
`platform/pi/bin/pi-browser [<project>]` opens the same Chromium, maximised with touch UI, on the
SAME profile the server uses — but as a PLAIN browser with no automation attached, which is the
safest way for a human to sign in to sites. It starts `squeekboard` (on-screen keyboard) for its
lifetime if nothing else runs it. Close it before the agent drives: while it is open the server
cannot take the profile and falls back to a temporary profile (seeded from the cookie snapshot).
Desktop entry:
```bash
sed -e "s#@ENTERWEB@#$PWD#g" -e "s#@PROJECT@#/path/to/project#g" platform/pi/pi-browser.desktop.in \
  > ~/.local/share/applications/pi-browser.desktop
```

## Verify
```bash
.venv-pi/bin/python platform/pi/mcp_selftest.py /path/to/project          # tools, navigate, audit, RSS, close
.venv-pi/bin/python platform/pi/mcp_selftest.py /path/to/project --deep   # + sannysoft / CreepJS / incolumitas
```
Expected: the full tool list, `navigator.webdriver` false (main world too), no CDP/`cdc_` leaks
(window + iframe), worker consistency, WebGL present, human typing path. The fingerprint is
"Chromium on Linux" (UA-reduced `X11; Linux x86_64`), not "Chrome on macOS" — expected on this board.
`webgl_arch_agree` accepts arm + a non-Apple GPU on a non-mac UA (it used to assume
"arm64 ⇒ Apple GPU" and false-failed on the Pi).

## Limits
- `upload_file_os_dialog` (native file dialog) is macOS-only; on the Pi it returns "unsupported" —
  the other upload rungs (`upload_file`, `upload_file_smart`, drag-drop, XHR) work.
- Keychain / clipboard helpers are platform-guarded and no-op on the Pi.
- Uninstall: delete the project's `web-agent/.session_cache/`, `<EnterWeb>/.venv-pi/` and the
  desktop entry, if created.
