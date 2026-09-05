#!/usr/bin/env bash
# Runs the stealth-browser test suite against THIS checkout's web-agent/ in a throwaway cache.
# Headless; launches real Chrome on temp profiles; never touches any project's .session_cache.
#   ./run_tests.sh            all suites (~1 min)
#   ./run_tests.sh quick      no-browser suites only (signin prefs, dialog classifier)
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3.11}"
T="$(mktemp -d -t enterweb_tests)"; cd "$T"; ln -s "$HERE/web-agent" wa_test
export PYTHONDONTWRITEBYTECODE=1
QUICK="signin_pref_test dialog_classify_test"
ALL="$QUICK pool_test subprofile_test mcp_client_test mcp_cookie_json_test mcp_dialog_test"
SUITES="$ALL"; [ "${1:-}" = "quick" ] && SUITES="$QUICK"
fail=0
for s in $SUITES; do
  echo "### $s"
  out="$(timeout 300 "$PY" "wa_test/mcp_server/profile_upgrade/$s.py" 2>&1)"; rc=$?
  echo "$out" | grep -E "^(PASS|FAIL|RESULT)" | sed 's/^\(PASS [^{[]*\).*/\1/' | cut -c1-100
  if [ $rc -ne 0 ] || echo "$out" | grep -qE "^FAIL |Traceback"; then echo "!!! $s FAILED (rc=$rc)"; echo "$out" | tail -20; fail=1; fi
done
pkill -f "$T/wa_cache" 2>/dev/null; rm -rf "$T"
[ $fail = 0 ] && echo "ALL SUITES PASSED" || { echo "SOME SUITES FAILED"; exit 1; }
