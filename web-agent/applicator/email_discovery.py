#!/usr/bin/env python3
"""email_discovery.py — dependency-free recruiter-email discovery helpers.

The free/OSS replacement core for RocketReach/ZoomInfo/Hunter. Stdlib only
(urllib, hashlib, subprocess) so it runs anywhere python3 does — no pip install.

Wired into the /find-recruiter Phase-B bandit as the local approaches:
  - m365_getcredentialtype_verify  -> `m365` / `hunt`
  - email_permute_local            -> `permute`
  - gravatar_email_sweep (existing) -> `gravatar`
  - provider detection             -> `provider`

Full method reference: job-search/playbooks/email-discovery-playbook.md

Subcommands
-----------
  provider <domain>
      Detect the mail provider (m365 | google | other) via MX + getuserrealm.

  permute <First> <Last> <domain> [--middle M]
      Print the standard ~16 candidate addresses, ranked (first.last first).

  m365 <email> [<email> ...]
      Passive Microsoft-365 mailbox existence check via GetCredentialType.
      Prints one line per address: EXISTS | NOTEXIST | THROTTLED | ERR.
      NO email is sent. Zero bounce / zero reputation impact.

  gravatar <email> [<email> ...]
      HEAD-probe Gravatar (MD5 of email). 200 = the address is registered.

  hunt <First> <Last> <domain> [--middle M] [--json]
      End-to-end: detect provider -> permute -> verify.
        * m365  -> GetCredentialType-verify every candidate (authoritative).
        * other -> emit candidates + gravatar hits (verify externally).
      Prints the verified/most-likely address(es). With --json, machine output.

Exit codes: 0 ok, 2 usage error, 3 network/throttled with no verdict.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import urllib.request

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
TIMEOUT = 10


# --------------------------------------------------------------------------- #
# provider detection
# --------------------------------------------------------------------------- #
def _mx(domain: str) -> list[str]:
    """Return MX hostnames (lowercased) via `dig`, falling back to nslookup."""
    for cmd in (["dig", "+short", "MX", domain], ["nslookup", "-type=mx", domain]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT).stdout
        except Exception:
            continue
        hosts = re.findall(r"[\w.-]+\.(?:com|net|org|outlook\.com|google\.com|googlemail\.com)\.?", out.lower())
        if hosts:
            return [h.rstrip(".") for h in hosts]
    return []


def detect_provider(domain: str) -> str:
    """Return 'm365' | 'google' | 'other' for an email domain."""
    mx = " ".join(_mx(domain))
    if "mail.protection.outlook.com" in mx or "outlook.com" in mx:
        return "m365"
    if "google.com" in mx or "googlemail.com" in mx or "aspmx" in mx:
        return "google"
    # getuserrealm fallback (works even when dig is unavailable)
    try:
        url = f"https://login.microsoftonline.com/getuserrealm.srf?login=probe@{domain}&xml=1"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        body = urllib.request.urlopen(req, timeout=TIMEOUT).read().decode("utf-8", "ignore")
        if re.search(r"NameSpaceType>\s*(Managed|Federated)", body):
            return "m365"
    except Exception:
        pass
    return "other"


# --------------------------------------------------------------------------- #
# permutation
# --------------------------------------------------------------------------- #
def permute(first: str, last: str, domain: str, middle: str = "") -> list[str]:
    f, l = first.strip().lower(), last.strip().lower()
    m = (middle or "").strip().lower()[:1]
    fi, li = f[:1], l[:1]
    # ordered by real-world frequency (first.last dominates B2B)
    forms = [
        f"{f}.{l}", f"{fi}{l}", f"{f}{l}", f"{fi}.{l}", f"{f}.{li}",
        f"{f}{li}", f"{f}", f"{f}_{l}", f"{l}.{f}", f"{l}{f}",
        f"{l}{fi}", f"{li}{f}", f"{fi}{li}", f"{l}",
    ]
    if m:
        forms += [f"{f}.{m}.{l}", f"{f}{m}.{l}", f"{fi}{m}{l}", f"{f}.{m}{l}"]
    seen, out = set(), []
    for p in forms:
        addr = f"{p}@{domain}"
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


# --------------------------------------------------------------------------- #
# Microsoft 365 GetCredentialType passive existence check
# --------------------------------------------------------------------------- #
def m365_exists(email: str) -> str:
    """Return 'EXISTS' | 'NOTEXIST' | 'THROTTLED' | 'ERR'. No mail sent."""
    try:
        data = json.dumps({"Username": email}).encode()
        req = urllib.request.Request(
            "https://login.microsoftonline.com/common/GetCredentialType",
            data=data,
            headers={"Content-Type": "application/json; charset=UTF-8", "User-Agent": UA},
        )
        resp = urllib.request.urlopen(req, timeout=TIMEOUT).read().decode("utf-8", "ignore")
        ifx = json.loads(resp).get("IfExistsResult")
        return {0: "EXISTS", 1: "NOTEXIST", 5: "THROTTLED", 6: "THROTTLED"}.get(ifx, f"OTHER({ifx})")
    except Exception as e:  # noqa: BLE001
        return f"ERR({type(e).__name__})"


def m365_calibrated(known_good: str, known_bad: str) -> bool:
    """True only if the tenant is enumerable (good->EXISTS, bad->NOTEXIST)."""
    return m365_exists(known_good) == "EXISTS" and m365_exists(known_bad) == "NOTEXIST"


# --------------------------------------------------------------------------- #
# Gravatar
# --------------------------------------------------------------------------- #
def gravatar_exists(email: str) -> bool:
    h = hashlib.md5(email.strip().lower().encode()).hexdigest()
    try:
        req = urllib.request.Request(
            f"https://www.gravatar.com/avatar/{h}?d=404", method="HEAD",
            headers={"User-Agent": UA},
        )
        return urllib.request.urlopen(req, timeout=TIMEOUT).status == 200
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# end-to-end hunt
# --------------------------------------------------------------------------- #
def hunt(first: str, last: str, domain: str, middle: str = "") -> dict:
    provider = detect_provider(domain)
    candidates = permute(first, last, domain, middle)
    result = {"provider": provider, "domain": domain, "candidates": candidates,
              "verified": [], "gravatar": [], "note": ""}
    if provider == "m365":
        for addr in candidates:
            if m365_exists(addr) == "EXISTS":
                result["verified"].append(addr)
        result["note"] = ("M365 GetCredentialType authoritative. "
                          "verified[] mailboxes exist (zero-bounce send-safe). "
                          "Empty verified[] = mailbox is new/directory-hidden; pivot to LinkedIn DM.")
    else:
        for addr in candidates[:6]:
            if gravatar_exists(addr):
                result["gravatar"].append(addr)
        result["note"] = (f"provider={provider}: GetCredentialType N/A. "
                          "Candidates ranked by frequency; gravatar[] are weak positives. "
                          "Verify via reacher SMTP (self-host) / holehe / GHunt before sending.")
    return result


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _usage() -> int:
    sys.stderr.write(__doc__)
    return 2


def main(argv: list[str]) -> int:
    if not argv:
        return _usage()
    cmd, rest = argv[0], argv[1:]
    want_json = "--json" in rest
    rest = [a for a in rest if a != "--json"]
    middle = ""
    if "--middle" in rest:
        i = rest.index("--middle")
        middle = rest[i + 1] if i + 1 < len(rest) else ""
        rest = rest[:i] + rest[i + 2:]

    if cmd == "provider" and len(rest) == 1:
        print(detect_provider(rest[0]))
        return 0
    if cmd == "permute" and len(rest) == 3:
        for a in permute(rest[0], rest[1], rest[2], middle):
            print(a)
        return 0
    if cmd == "m365" and rest:
        any_verdict = False
        for e in rest:
            v = m365_exists(e)
            any_verdict = any_verdict or v in ("EXISTS", "NOTEXIST")
            mark = "✅" if v == "EXISTS" else ("✗" if v == "NOTEXIST" else "?")
            print(f"  {mark} {v:10} {e}")
        return 0 if any_verdict else 3
    if cmd == "gravatar" and rest:
        for e in rest:
            print(f"  {'✅ HIT ' if gravatar_exists(e) else '   miss'} {e}")
        return 0
    if cmd == "hunt" and len(rest) == 3:
        out = hunt(rest[0], rest[1], rest[2], middle)
        if want_json:
            print(json.dumps(out, indent=2))
        else:
            print(f"provider={out['provider']}  domain={out['domain']}")
            if out["verified"]:
                print("VERIFIED (mailbox exists, send-safe):")
                for a in out["verified"]:
                    print(f"  ✅ {a}")
            if out["gravatar"]:
                print("Gravatar hits (weak positive):")
                for a in out["gravatar"]:
                    print(f"  • {a}")
            if not out["verified"] and not out["gravatar"]:
                print("  (no positive verification — see note)")
            print(f"note: {out['note']}")
        return 0
    return _usage()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
