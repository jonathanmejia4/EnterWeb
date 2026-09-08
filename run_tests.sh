#!/usr/bin/env bash
# Runs the stealth-browser test suite against THIS checkout's web-agent/ in a throwaway cache.
# Headless; launches real Chrome on temp profiles; never touches any project's .session_cache.
#   ./run_tests.sh            all suites (~1 min)
#   ./run_tests.sh quick      no-browser suites only (signin prefs, dialog classifier, hosts, engines, doctor)
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3.11}"
# portable temp dir (GNU mktemp needs a XXXXXX template with -t; BSD mktemp does not) and a
# symlink-or-copy of web-agent (Git Bash on Windows cannot symlink without privileges)
T="$(mktemp -d 2>/dev/null || mktemp -d -t enterweb_tests.XXXXXX)"
[ -n "$T" ] && [ -d "$T" ] || { echo "ERROR: could not create a temp dir"; exit 1; }
cd "$T"
if ! ln -s "$HERE/web-agent" wa_test 2>/dev/null || [ ! -e wa_test/mcp_server/stealth_browser.py ]; then
  rm -rf wa_test; cp -r "$HERE/web-agent" wa_test; rm -rf wa_test/.session_cache
fi
export PYTHONDONTWRITEBYTECODE=1
QUICK="signin_pref_test dialog_classify_test hosts_test engines_test doctor_test"
ALL="$QUICK pool_test subprofile_test mcp_client_test mcp_cookie_json_test mcp_dialog_test"
SUITES="$ALL"; [ "${1:-}" = "quick" ] && SUITES="$QUICK"
fail=0
for s in $SUITES; do
  echo "### $s"
  out="$(timeout 300 "$PY" "wa_test/mcp_server/profile_upgrade/$s.py" 2>&1)"; rc=$?
  echo "$out" | grep -E "^(PASS|FAIL|RESULT)" | sed 's/^\(PASS [^{[]*\).*/\1/' | cut -c1-100
  if [ $rc -ne 0 ] || echo "$out" | grep -qE "^FAIL |Traceback"; then echo "!!! $s FAILED (rc=$rc)"; echo "$out" | tail -20; fail=1; fi
done
# reap any Chrome the suites left on the throwaway caches (pkill is absent on Windows/Git Bash)
"$PY" - "$T" <<'PYEOF' 2>/dev/null || pkill -f "$T/wa_cache" 2>/dev/null
import sys
try:
    import psutil
except Exception:
    raise SystemExit(1)
root = sys.argv[1]
for p in psutil.process_iter(["cmdline"]):
    try:
        cl = " ".join(p.info["cmdline"] or [])
        if "--user-data-dir" in cl and root in cl:
            p.kill()
    except Exception:
        pass
PYEOF
rm -rf "$T"
[ $fail = 0 ] && echo "ALL SUITES PASSED" || { echo "SOME SUITES FAILED"; exit 1; }
