#!/usr/bin/env python3
"""Role/title fit filter for /auto-apply Mode A (and any caller).

Decides whether a job TITLE is a role the candidate should target, which TIER it
falls in (1 strongest → 3 reach), and whether it's an AVOID (seniority/level the
candidate is over-ranked for, e.g. Senior/Staff/Lead/Principal). The preferred
role families, their title synonyms (incl. newer terms like "Forward Deployed
Engineer", "Member of Technical Staff"), and the avoid terms all live in an
EDITABLE data file — ``job-search/role_preferences.yml`` — NOT hardcoded here.
Edit that file to change what's targeted; this code just reads it.

Public API
----------
    classify_role(title) -> dict
        {
          "in_scope": bool,        # matched a tier AND not an avoid level
          "tier": 1|2|3|None,      # best (lowest-number / highest-value) tier matched
          "weight": int,           # tier weight from the file (tier1 highest)
          "matched": "<term>"|None,
          "avoid": bool,           # title carries a too-senior / mgmt level
          "avoid_reason": "<term>"|None,
          "surface": "<human label>"
        }
    jd_gate_flags(jd_text) -> list[str]   # soft hard-gate phrases found (7+ yrs, clearance...)

CLI
---
    python3 applicator/role_filter.py "Senior Robotics Engineer"
    python3 applicator/role_filter.py "Forward Deployed Engineer"
    python3 applicator/role_filter.py "Mechatronics Engineer"

Matching is done on a normalized, space-padded title so terms match whole tokens
(hyphens/slashes/dots flattened to spaces): "Forward-Deployed" == "forward deployed".
AVOID is checked first — a tier-1 term in a "Senior ..." title is still dropped.
"Member of Technical Staff" / "MTS" are explicitly NOT caught by the "staff"
avoid because the file uses the specific term "staff engineer", not bare "staff".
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
_JOB_SEARCH = _HERE.parent.parent
_PREFS_PATH = _JOB_SEARCH / "role_preferences.yml"


@lru_cache(maxsize=1)
def _load() -> dict:
    if yaml is None or not _PREFS_PATH.exists():
        return {}
    try:
        data = yaml.safe_load(_PREFS_PATH.read_text()) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _norm(s: str) -> str:
    """Lowercase, flatten - / . to spaces, collapse whitespace, pad with spaces
    so token-substring matching is word-boundary-safe."""
    s = (s or "").lower()
    s = re.sub(r"[-/._,]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return f" {s} "


@lru_cache(maxsize=1)
def _avoid_terms() -> list[str]:
    data = _load()
    return [str(t).strip().lower() for t in (data.get("avoid_title_terms") or []) if str(t).strip()]


@lru_cache(maxsize=1)
def _avoid_exceptions() -> list[str]:
    data = _load()
    return [str(t).strip().lower() for t in (data.get("avoid_exceptions") or []) if str(t).strip()]


@lru_cache(maxsize=1)
def _tiers() -> list[tuple[int, int, list[str]]]:
    """Returns [(tier_number, weight, [terms...]), ...] sorted best-tier-first."""
    data = _load()
    tiers = data.get("tiers") or {}
    out = []
    for key, spec in tiers.items():
        m = re.search(r"(\d+)", str(key))
        tier_no = int(m.group(1)) if m else 99
        weight = int((spec or {}).get("weight", 0)) if isinstance(spec, dict) else 0
        terms = [str(t).strip().lower() for t in ((spec or {}).get("terms") or []) if str(t).strip()]
        out.append((tier_no, weight, terms))
    out.sort(key=lambda t: t[0])  # tier1 before tier2 before tier3
    return out


@lru_cache(maxsize=1)
def families_for_loop() -> list[dict]:
    """Return the ordered rotation families that /auto-apply --loop cycles through.

    Families are the loop's *search buckets* — each round the loop leads with one
    family's hints, then advances to the next.  They are ORTHOGONAL to tiers: a
    family may span tiers; tiers RANK survivors, families drive WHAT each round
    searches.

    Resolution order:
    1. ``families:`` block in role_preferences.yml — returned as-is (preserving
       order), with name and hints stripped.
    2. Fallback when ``families:`` is absent/empty: one synthetic family per tier
       (name = "tier1" / "tier2" / ..., hints = first 8 terms joined).  Ensures
       a profile that has tiers but no explicit families still yields a non-empty,
       data-driven rotation.
    3. Both empty → [] (caller handles).
    """
    data = _load()
    fams = data.get("families")
    if fams and isinstance(fams, list):
        result = [
            {"name": str(f["name"]).strip(), "hints": str(f.get("hints", "")).strip()}
            for f in fams
            if isinstance(f, dict) and str(f.get("name", "")).strip()
        ]
        if result:
            return result
    # Fallback: synthesize from tiers
    out = []
    for tier_no, _weight, terms in _tiers():
        out.append({"name": f"tier{tier_no}", "hints": ", ".join(terms[:8])})
    return out


@lru_cache(maxsize=1)
def _gate_terms() -> list[str]:
    data = _load()
    return [str(t).strip().lower() for t in (data.get("avoid_jd_gate_terms") or []) if str(t).strip()]


def _contains(haystack_padded: str, term: str) -> bool:
    # Normalize the term the SAME way as the title (flatten -/./, collapse spaces)
    # so "co-op" matches a title normalized to "co op".
    t = re.sub(r"[-/._,]+", " ", term.lower())
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return False
    return f" {t} " in haystack_padded


def classify_role(title: str) -> dict:
    raw = (title or "").strip()
    norm = _norm(raw)

    # AVOID (seniority/level) checked first — a Tier-1 term in a "Senior X" title
    # is still out of scope for an early-career candidate. The bare "staff" term
    # is skipped when the title matches an exception (e.g. "Member of Technical
    # Staff" is a junior-friendly title, not a Staff-level role).
    title_has_exception = any(_contains(norm, e) for e in _avoid_exceptions())
    avoid_hit = None
    for t in _avoid_terms():
        if t == "staff" and title_has_exception:
            continue
        if _contains(norm, t):
            avoid_hit = t
            break

    matched_tier = None
    matched_weight = 0
    matched_term = None
    for tier_no, weight, terms in _tiers():
        hit = next((t for t in terms if _contains(norm, t)), None)
        if hit:
            matched_tier, matched_weight, matched_term = tier_no, weight, hit
            break  # best tier first

    if avoid_hit:
        return {"in_scope": False, "tier": matched_tier, "weight": matched_weight,
                "matched": matched_term, "avoid": True, "avoid_reason": avoid_hit,
                "surface": f"AVOID (level '{avoid_hit}'): {raw}"}

    if matched_tier is None:
        return {"in_scope": False, "tier": None, "weight": 0, "matched": None,
                "avoid": False, "avoid_reason": None, "surface": f"OFF-TARGET: {raw}"}

    return {"in_scope": True, "tier": matched_tier, "weight": matched_weight,
            "matched": matched_term, "avoid": False, "avoid_reason": None,
            "surface": f"Tier {matched_tier} ('{matched_term}')"}


def jd_gate_flags(jd_text: str) -> list[str]:
    """Soft hard-gate phrases found in the JD (years/clearance/PE). NOT an
    auto-drop — surfaced for the operator; knockout_guard handles real gates."""
    norm = _norm(jd_text)
    return [t for t in _gate_terms() if _contains(norm, t) or t in norm]


def _cli() -> int:
    if len(sys.argv) < 2:
        print('usage: python3 applicator/role_filter.py "<job title>"', file=sys.stderr)
        return 2
    res = classify_role(" ".join(sys.argv[1:]))
    print(json.dumps(res))
    return 0 if res["in_scope"] else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
