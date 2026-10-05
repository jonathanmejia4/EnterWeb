#!/usr/bin/env bash
# Runs the stealth-browser test suite against THIS checkout's web-agent/ in a throwaway cache.
# Headless; launches real Chrome on temp profiles; never touches any project's .session_cache.
#   ./run_tests.sh            all suites (~2 min)
#   ./run_tests.sh quick      no-browser suites only (unit selftests, pytest, signin prefs, dialog classifier)
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3.11}"
MODE="${1:-}"
T="$(mktemp -d -t enterweb_tests)"; cd "$T"; ln -s "$HERE/web-agent" wa_test
export PYTHONDONTWRITEBYTECODE=1
fail=0

# ── 1. no-browser unit selftests (fake fixtures only: no Chrome, no spawn, no kill) ──────────────
# Each is "<script> [unit-id]"; judged by exit code. All state goes to a temp data dir.
UNIT_TESTS=(
  "anti_detection/_pool_selftest.py"
  "anti_detection/_pool_isolation_selftest.py"
  "anti_detection/_login_fix_selftest.py u1a"
  "anti_detection/_login_fix_selftest.py u1b"
  "anti_detection/_login_fix_selftest.py u1c"
  "anti_detection/_login_fix_selftest.py u1f"
  "anti_detection/_login_fix_selftest.py u3a"
  "anti_detection/_login_fix_selftest.py u3b"
  "mcp_server/_login_fix_selftest.py u2"
  "mcp_server/_login_fix_selftest.py u3c"
  "mcp_server/_login_fix_selftest.py u4"
  "mcp_server/_keychain_selftest.py"
  "mcp_server/_tz_selftest.py"
)
echo "### unit selftests"
for u in "${UNIT_TESTS[@]}"; do
  set -- $u
  out="$(ENTERJOBS_DATA_DIR="$T/unit_cache" STEALTH_PROFILE_DIR="$T/unit_cache/chrome_profile" \
         timeout 300 "$PY" "wa_test/$1" ${2:-} 2>&1)"; rc=$?
  if [ $rc -ne 0 ]; then echo "FAIL $u (rc=$rc)"; echo "$out" | tail -15; fail=1; else echo "PASS $u"; fi
done
echo "### pytest (web-agent/tests)"
if "$PY" -c "import pytest" 2>/dev/null; then
  out="$(cd "$HERE/web-agent" && "$PY" -m pytest -q -p no:cacheprovider tests 2>&1)"; rc=$?
  echo "$out" | tail -1
  [ $rc -ne 0 ] && { echo "$out" | tail -25; echo "!!! pytest FAILED"; fail=1; }
else
  echo "SKIP pytest not installed (python3.11 -m pip install pytest)"
fi

# ── 2. profile-layer suites (quick = no browser; the rest launch headless Chrome on temp profiles) ─
QUICK="signin_pref_test dialog_classify_test"
ALL="$QUICK pool_test subprofile_test mcp_client_test mcp_cookie_json_test mcp_dialog_test"
SUITES="$ALL"; [ "$MODE" = "quick" ] && SUITES="$QUICK"
for s in $SUITES; do
  echo "### $s"
  out="$(timeout 300 "$PY" "wa_test/mcp_server/profile_upgrade/$s.py" 2>&1)"; rc=$?
  echo "$out" | grep -E "^(PASS|FAIL|RESULT)" | sed 's/^\(PASS [^{[]*\).*/\1/' | cut -c1-100
  if [ $rc -ne 0 ] || echo "$out" | grep -qE "^FAIL |Traceback"; then echo "!!! $s FAILED (rc=$rc)"; echo "$out" | tail -20; fail=1; fi
done
pkill -f "$T/wa_cache" 2>/dev/null; rm -rf "$T"
[ $fail = 0 ] && echo "ALL SUITES PASSED" || { echo "SOME SUITES FAILED"; exit 1; }
