DO NOT DELETE THIS DIRECTORY.

Its mere existence is what pins this workspace's browser state to THIS directory.

mcp_server/app_paths.py:data_dir() resolves in this order:
  1. $ENTERJOBS_DATA_DIR                      (launch.py pins it here automatically)
  2. <web-agent>/.session_cache  IF IT EXISTS (this directory — dev mode)
  3. ~/Library/Application Support/EnterJobs  (SHARED across every workspace)

If this directory is deleted AND ENTERJOBS_DATA_DIR is unset, the stealth browser
silently falls through to #3 and this workspace's cookies + fingerprint snapshots
start colliding with every other workspace on the machine.

Contents (created on first browser launch):
  chrome_profile/            the live Chrome user-data-dir (also pinned via STEALTH_PROFILE_DIR)
    cookies_snapshot.json      per-profile cookie snapshot, restored by restart_browser (older installs kept
                               a single ./cookies_snapshot.json here; it is still read as a fallback)
    fingerprint_snapshot.json  paired with cookies so a restart looks like the same identity
    .ej_lease / .ej_last_good  profile-pool lease marker (pid of the server holding it) / last authed slot
  login_data_shared.db       union of saved passwords across pool profiles (local only; never commit)
  logs/stealth-bridge.log    MCP bridge log (rotates at 5 MB)
  profiles/                  named login profiles (attach_profile / save_profile):
    <name>/                    a Chrome user-data-dir per named profile
    <name>.cookies.json        durable decrypted cookie export (mode 600) — survives relaunches
    registry.json              pid + loopback debug port of every launched profile (attach_pid)
    default.json               which named profile launches by default (set_default_profile)
