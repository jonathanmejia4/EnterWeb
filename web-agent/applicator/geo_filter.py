#!/usr/bin/env python3
"""Geographic hard-filter for /auto-apply Mode A (and any caller that needs it).

The candidate's home location and radius are CONFIGURED in
``job-search/geo_allowlist.yml`` (``home`` + ``radius_miles``) — nothing about a
specific person is hardcoded here. The candidate will only take a job that is
either (a) fully REMOTE, or (b) on-site/hybrid within ``radius_miles`` of
``home``. The allowlist of every nearby county / city / town / CDP / neighborhood
lives in that same file (under ``counties`` + ``match_tokens``), so a posting
that names any nearby place or the metro matches. Swap the file → works for any
profile.

Public API
----------
    location_in_range(loc_str) -> dict
        {
          "in_range": bool,         # True if remote OR within radius
          "kind": "remote"|"city"|"out"|"unknown",
          "matched": "<token>"|None, # which allowlist token matched (city kind)
          "surface": "<human label>" # e.g. "Remote", "<City>, <ST>", "OUT OF RANGE"
        }

CLI
---
    python3 applicator/geo_filter.py "Glenview, IL (On-site)"
    python3 applicator/geo_filter.py "<City>, <ST> (Hybrid)"
    python3 applicator/geo_filter.py "United States (Remote)"

Design notes:
- REMOTE always wins. A posting whose location/workplace string contains a
  remote signal is in-range regardless of the city named (many list a HQ city
  plus "Remote").
- Matching is case-insensitive substring against the flat ``match_tokens`` list.
  Tokens are curated (in geo_allowlist.yml) to avoid false positives — we keep
  multi-word tokens ("the <suburb>") and real city names, not bare fragments.
- A location we cannot classify (no remote signal, no token hit) is treated as
  OUT of range — fail closed. The user would rather miss a local job than apply
  to an out-of-state on-site role (the exact bug this fixes).
"""

from __future__ import annotations

import json
import re
import sys
from functools import lru_cache
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

_HERE = Path(__file__).resolve()
# applicator/ -> job-search/
_JOB_SEARCH = _HERE.parent.parent
_ALLOWLIST_PATH = _JOB_SEARCH / "geo_allowlist.yml"

# Remote signals (whole-word-ish). "remote-first", "fully remote", "work from
# home", "wfh", "anywhere", "us-remote" etc. NOT "remote office in <city>"
# edge cases — those are rare and a city token will usually also match.
_REMOTE_RE = re.compile(
    r"\b(remote|work from home|wfh|telecommute|telework|distributed|anywhere in the us|"
    r"us[- ]remote|remote[- ]first|fully remote|virtual)\b",
    re.IGNORECASE,
)

# A STATE signal in the location string. City/neighborhood tokens (e.g. "<city>",
# "<neighborhood>", "downtown") only count as in-range when the string ALSO
# carries the candidate's state signal — otherwise "Orange County, CA",
# "Richmond, VA", or "Downtown Chicago" would false-match. The state tokens are
# CONFIGURED in geo_allowlist.yml (`state_tokens`); if absent we parse the
# 2-letter state from `home`. Standalone region tokens (see `standalone_tokens`)
# are exempt because they are unambiguous on their own. Nothing state-specific is
# hardcoded here — swap the file for a different profile.


@lru_cache(maxsize=1)
def _load() -> dict:
    """Load geo_allowlist.yml once. Returns {} if missing/unparseable."""
    if yaml is None or not _ALLOWLIST_PATH.exists():
        return {}
    try:
        data = yaml.safe_load(_ALLOWLIST_PATH.read_text()) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=1)
def _match_tokens() -> list[str]:
    """Flat, lowercased, length-desc-sorted token list (longest match first)."""
    data = _load()
    toks = list(data.get("match_tokens") or [])
    # Fold in standalone tokens so they are iterated (and recognized as
    # standalone) even if a profile didn't also list them under match_tokens.
    toks += list(data.get("standalone_tokens") or [])
    # Also fold in every place name from the counties tree as a safety net.
    counties = data.get("counties") or {}
    if isinstance(counties, dict):
        for places in counties.values():
            for p in (places or []):
                if isinstance(p, dict) and p.get("name"):
                    toks.append(str(p["name"]))
                    if p.get("within_100mi") is False:
                        # keep it; borderline places still flagged via lookup
                        pass
    seen, out = set(), []
    for t in toks:
        t = str(t).strip().lower()
        if len(t) < 3 or t in seen:
            continue
        seen.add(t)
        out.append(t)
    # longest first so "north <city>" beats "<city>" for the surfaced label
    out.sort(key=len, reverse=True)
    return out


@lru_cache(maxsize=1)
def _state_re():
    """Regex matching the candidate's state signal, built from
    geo_allowlist.yml `state_tokens`; falls back to the 2-letter state parsed
    from `home`. Returns None if neither is available (then no state signal is
    required — less precise, but never wrong for an unconfigured profile)."""
    data = _load()
    toks = [str(t).strip().lower() for t in (data.get("state_tokens") or []) if str(t).strip()]
    if not toks:
        m = re.search(r",\s*([A-Za-z]{2})\b", str(data.get("home") or ""))
        if m:
            toks = [m.group(1).lower()]
    if not toks:
        return None
    return re.compile(r"\b(" + "|".join(re.escape(t) for t in toks) + r")\b", re.IGNORECASE)


@lru_cache(maxsize=1)
def _origin() -> tuple[str, str]:
    """(home_label, radius_str) from the allowlist file — drives surface labels.
    Falls back to generic text if the file omits them, so output is never wrong
    for a different profile."""
    data = _load()
    home = str(data.get("home") or "home").strip()
    radius = data.get("radius_miles")
    radius_str = f"~{radius}mi" if radius else "the configured radius"
    return home, radius_str


@lru_cache(maxsize=1)
def _standalone_tokens() -> frozenset[str]:
    """Tokens unambiguous enough to count WITHOUT a state signal in the string
    (e.g. 'greater <metro>', 'the <suburb>'). Curated in geo_allowlist.yml."""
    data = _load()
    toks = data.get("standalone_tokens") or []
    return frozenset(str(t).strip().lower() for t in toks if str(t).strip())


def is_remote(loc_str: str) -> bool:
    return bool(_REMOTE_RE.search(loc_str or ""))


def location_in_range(loc_str: str) -> dict:
    """Classify a job-posting location string. See module docstring."""
    raw = (loc_str or "").strip()
    if not raw:
        return {"in_range": False, "kind": "unknown", "matched": None, "surface": "UNKNOWN LOCATION"}

    if is_remote(raw):
        return {"in_range": True, "kind": "remote", "matched": None, "surface": "Remote"}

    low = raw.lower()
    state_re = _state_re()
    has_state = bool(state_re.search(raw)) if state_re else True  # no config -> name alone suffices
    standalone = _standalone_tokens()
    home, radius_str = _origin()

    first_match = None  # an in-region place token that matched but lacked a state signal
    for tok in _match_tokens():
        if tok not in low:
            continue
        # A standalone region token (or one that itself encodes the state) is enough.
        if tok in standalone or (state_re and state_re.search(tok)):
            label = tok.title()
            return {"in_range": True, "kind": "city", "matched": tok,
                    "surface": f"{label} (within {radius_str} of {home})"}
        # Otherwise we need a state signal somewhere in the string.
        if has_state:
            label = tok.title()
            return {"in_range": True, "kind": "city", "matched": tok,
                    "surface": f"{label} (within {radius_str} of {home})"}
        if first_match is None:
            first_match = tok  # remember, but don't accept without the state signal

    # Matched an in-region place name but no state signal -> ambiguous (e.g.
    # "Richmond, VA", "Orange County, CA"). Fail closed: treat as OUT.
    if first_match is not None:
        return {"in_range": False, "kind": "out", "matched": first_match,
                "surface": f"OUT OF RANGE (no state signal): {raw}"}

    return {"in_range": False, "kind": "out", "matched": None, "surface": f"OUT OF RANGE: {raw}"}


def _cli() -> int:
    if len(sys.argv) < 2:
        print('usage: python3 applicator/geo_filter.py "<location string>"', file=sys.stderr)
        return 2
    loc = " ".join(sys.argv[1:])
    res = location_in_range(loc)
    print(json.dumps(res))
    return 0 if res["in_range"] else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
