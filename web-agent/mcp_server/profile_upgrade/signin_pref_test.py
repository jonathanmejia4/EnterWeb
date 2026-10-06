"""Unit checks (no browser): account-safe sign-in block, deleted-sub-profile skip, cookie merge/guard."""
import json, os, sys, tempfile
os.environ["ENTERJOBS_DATA_DIR"] = os.path.abspath("wa_cache4")
sys.path.insert(0, os.path.abspath("wa_test"))
import anti_detection.browser_pool as bp
R = []
def ok(n, c, x=""): R.append(bool(c)); print(("PASS " if c else "FAIL ") + n, x)
def prefs(d, sub="Default"):
    p = os.path.join(d, sub, "Preferences"); return json.load(open(p)) if os.path.exists(p) else None
def write(d, sub, obj):
    os.makedirs(os.path.join(d, sub), exist_ok=True); json.dump(obj, open(os.path.join(d, sub, "Preferences"), "w"))
os.environ["STEALTH_BLOCK_CHROME_SIGNIN"] = "1"
# a. fresh profile -> block written
d = tempfile.mkdtemp(); bp._mark_profile_clean(d)
ok("fresh profile gets signin.allowed=false", prefs(d)["signin"]["allowed"] is False and prefs(d)["signin"]["allowed_on_next_startup"] is False)
# b. profile with account_info -> block NOT written
d = tempfile.mkdtemp(); write(d, "Profile 2", {"account_info": [{"email": "x@y.org"}], "signin": {"allowed": True}})
bp._mark_profile_clean(d, "Profile 2"); p = prefs(d, "Profile 2")
ok("account-holding profile: block not written", p["signin"].get("allowed") is True and "allowed_on_next_startup" not in p["signin"], str(p["signin"]))
ok("account-holding profile: exit_type still normalised", p["profile"]["exit_type"] == "Normal")
# c. account + stale block from an earlier launch -> block removed
d = tempfile.mkdtemp(); write(d, "Profile 1", {"account_info": [{"email": "x@y.org"}], "signin": {"allowed": False, "allowed_on_next_startup": False, "accounts_metadata_dict": {}}})
bp._mark_profile_clean(d, "Profile 1"); p = prefs(d, "Profile 1")
ok("stale block removed from account-holding profile", "allowed" not in p["signin"] and "allowed_on_next_startup" not in p["signin"] and "accounts_metadata_dict" in p["signin"], str(p["signin"]))
# d. refresh-token receipt alone counts as an account (Profile 1 tonight after the strip)
d = tempfile.mkdtemp(); write(d, "Profile 1", {"account_info": [], "google": {"services": {"signin": {"REFRESH_TOKEN_RECEIVED": {"value": "Successful (1)"}}}}, "signin": {"allowed": False}})
bp._mark_profile_clean(d, "Profile 1"); ok("REFRESH_TOKEN_RECEIVED counts as account; block removed", "allowed" not in prefs(d, "Profile 1")["signin"])
ok("primary account id counts as account", bp.prefs_hold_account({"google": {"services": {"account_id": "123"}}}) and not bp.prefs_hold_account({"google": {"services": {}}, "account_info": []}))
# e. gate off -> untouched
os.environ["STEALTH_BLOCK_CHROME_SIGNIN"] = "0"; d = tempfile.mkdtemp(); bp._mark_profile_clean(d)
ok("gate off: no signin key at all", "signin" not in prefs(d)); os.environ["STEALTH_BLOCK_CHROME_SIGNIN"] = "1"
# f. detect_profile_directory skips deleted sub-profiles
d = tempfile.mkdtemp(); os.makedirs(os.path.join(d, "Profile 1")); os.makedirs(os.path.join(d, "Profile 2"))
json.dump({"profile": {"last_used": "Profile 1", "profiles_order": ["Profile 2"]}, "profiles": {"profile_basenames_deleted": ["Profile 1"]}}, open(os.path.join(d, "Local State"), "w"))
ok("deleted last_used skipped -> the surviving sub-profile", bp.detect_profile_directory(d) == "Profile 2", str(bp.detect_profile_directory(d)))
json.dump({"profile": {"last_used": "Profile 1", "profiles_order": ["Profile 1"]}}, open(os.path.join(d, "Local State"), "w"))
ok("no deletion list -> last_used honoured", bp.detect_profile_directory(d) == "Profile 1")
json.dump({"profile": {"last_used": "Default", "profiles_order": ["Default"]}}, open(os.path.join(d, "Local State"), "w"))
ok("plain Default -> None", bp.detect_profile_directory(d) is None)
# g. merge rule
live = [{"name": "SID", "domain": ".google.com", "path": "/", "value": "fresh"}, {"name": "NID", "domain": ".google.com", "path": "/", "value": "n"}]
saved = [{"name": "SID", "domain": ".google.com", "path": "/", "value": "old"}, {"name": "HSID", "domain": ".google.com", "path": "/", "value": "h"}, {"name": "SID", "domain": ".youtube.com", "path": "/", "value": "y"}]
miss = bp.cookies_missing_from(live, saved)
ok("merge: only cookies the jar lacks, never the fresh SID", [(c["domain"], c["name"]) for c in miss] == [(".google.com", "HSID"), (".youtube.com", "SID")], str(miss))
ok("merge: empty jar gets everything", len(bp.cookies_missing_from([], saved)) == 3)
# h. guarded writer
name = "guardtest"; path = bp.named_cookie_json_path(name)
big = [{"name": f"c{i}", "domain": ".x.com", "path": "/", "value": "v"} for i in range(36)]
ok("writer creates the file (mode 600)", bp.write_named_cookie_json(name, big) == path and (os.name == "nt" or oct(os.stat(path).st_mode & 0o777) == "0o600"))  # NTFS has no POSIX mode bits
ok("writer refuses a razed jar (4 < 36/2)", bp.write_named_cookie_json(name, big[:4]) is None and len(json.load(open(path))) == 36)
ok("writer accepts a comparable jar and keeps .bak", bp.write_named_cookie_json(name, big[:30]) == path and len(json.load(open(path))) == 30 and len(json.load(open(path + ".bak"))) == 36)
ok("writer: small existing file (<10) may be replaced", (bp.write_named_cookie_json("tiny", big[:5]) and bp.write_named_cookie_json("tiny", big[:1])) is not None)
print("RESULT:", sum(R), "/", len(R))
