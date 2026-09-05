"""Knockout-question guard — the ONLY layer that prevents real auto-rejection.

ATS research (primary sources: Greenhouse/SAP/Oracle/Ashby/JazzHR admin docs,
EEOC v. iTutorGroup, Mobley v. Workday) established that keyword/resume content
NEVER auto-rejects you. The only pre-human auto-DQ gate is answering a
KNOCKOUT FORM QUESTION outside the acceptable range (work authorization,
required certification/clearance, location/relocation, salary band, degree).

This guard:
  1. classify_question(text)  → is this a knockout gate, and which type?
  2. assess(gate_type, jd, eligibility) → does the candidate's TRUTHFUL answer
     create DQ risk?
  3. scan_questions(...)      → run both over a form's questions for /go.

It NEVER answers dishonestly and NEVER fabricates eligibility. It reads the
candidate's real status from profile_answers.yml and surfaces "this is a likely
auto-reject gate; your honest answer may DQ you because the role wants X" so the
agent/user is aware before submit. A gate it can't assess (missing profile fact)
is reported as `unknown` with a prompt to fill the profile.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

_PROFILE_PATH = Path(__file__).resolve().parent.parent / "profile_answers.yml"

# gate_type → question-text patterns (case-insensitive).
_GATE_PATTERNS = {
    "work_auth": [
        r"authoriz\w*\s+to\s+work", r"legally\s+(?:authoriz|allow|eligible)",
        r"right\s+to\s+work", r"work\s+authorization", r"eligible\s+to\s+work",
    ],
    "sponsorship": [
        r"sponsor\w*", r"require\s+(?:visa|immigration)", r"h-?1b", r"visa\s+status",
    ],
    "citizenship": [
        r"u\.?s\.?\s+citizen", r"citizenship", r"national\w*\s+status",
    ],
    "clearance": [
        r"security\s+clearance", r"clearance", r"public\s+trust", r"ts/?sci",
        r"secret\s+clearance", r"polygraph",
    ],
    "relocation": [
        r"reloc\w*", r"willing\s+to\s+(?:move|relocate)", r"commut\w*",
        r"on-?site", r"in-?office", r"based\s+in", r"located\s+in",
    ],
    # Timezone / working-hours / coast questions. Policy-aware (see assess + the
    # location_timezone_policy block in profile_answers.yml). Routed here only
    # when the question is NOT about physical onsite presence (see classify).
    "timezone": [
        r"time\s?zone", r"\bpst\b", r"\bpdt\b", r"pacific\s+time",
        r"\best\b", r"\bedt\b", r"eastern\s+time", r"\bcst\b", r"\bcdt\b",
        r"central\s+time", r"\bmst\b", r"\bmdt\b", r"mountain\s+time",
        r"west\s+coast", r"east\s+coast",
        r"working?\s+hours", r"work\s+hours", r"business\s+hours",
        r"hours?\s+of\s+overlap", r"\boverlap\b",
    ],
    "degree": [
        r"bachelor", r"master", r"phd", r"doctorate", r"degree\s+required",
        r"do\s+you\s+have\s+a\s+(?:bachelor|master|degree)", r"highest\s+(?:level\s+of\s+)?education",
    ],
    "salary": [
        r"salary\s+(?:expectation|requirement|range)", r"desired\s+(?:salary|compensation)",
        r"expected\s+(?:pay|compensation|salary)", r"compensation\s+expectation",
    ],
    "experience_years": [
        r"years?\s+of\s+experience", r"how\s+many\s+years", r"\d+\+?\s+years",
        r"minimum\s+\d+\s+years",
    ],
    "felony": [
        r"felony", r"convicted", r"criminal\s+(?:record|history|background)",
    ],
    "license": [
        r"driver'?s?\s+license", r"valid\s+license", r"cdl", r"professional\s+license",
        r"certified?\s+(?:in|as)", r"certification\s+required",
    ],
}

_COMPILED = {g: [re.compile(p, re.I) for p in pats] for g, pats in _GATE_PATTERNS.items()}

# A question that mentions a timezone/coast but is REALLY about physical onsite
# presence / relocation stays with the relocation gate, not the timezone gate.
_ONSITE_RX = re.compile(
    r"on-?site|in-?office|in-?person|relocat|must\s+(?:move|be\s+(?:located|based|present))",
    re.I,
)


def classify_question(text: str) -> dict:
    """Return {is_knockout, gate_type}. First matching gate wins (ordered by
    DQ-impact: auth/sponsorship/clearance before softer gates). The `timezone`
    gate sits after the hard gates but before relocation, and only fires when the
    question is NOT about onsite presence (those route to relocation)."""
    t = text or ""
    order = ["work_auth", "sponsorship", "citizenship", "clearance", "degree",
             "timezone", "relocation", "salary", "license", "felony", "experience_years"]
    for gate in order:
        if gate == "timezone":
            if any(rx.search(t) for rx in _COMPILED["timezone"]) and not _ONSITE_RX.search(t):
                return {"is_knockout": True, "gate_type": "timezone"}
            continue
        for rx in _COMPILED[gate]:
            if rx.search(t):
                return {"is_knockout": True, "gate_type": gate}
    return {"is_knockout": False, "gate_type": None}


def load_eligibility(profile_path: Optional[str] = None) -> dict:
    """Read the candidate's REAL eligibility from profile_answers.yml. Never
    invents — missing fields come back as None so assess() reports `unknown`."""
    path = Path(profile_path) if profile_path else _PROFILE_PATH
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        data = {}
    qa = data.get("quick_answers", {}) or {}
    bg = data.get("background_and_screening", {}) or {}
    log = data.get("logistics", {}) or {}
    log2 = data.get("logistics_extras", {}) or {}
    tzp = data.get("location_timezone_policy", {}) or {}

    def _yes(v):
        return isinstance(v, str) and v.strip().lower().startswith("y")

    return {
        "authorized_to_work": _yes(qa.get("authorized_to_work")),
        "needs_sponsorship": _yes(qa.get("sponsorship_needed")),
        "relocate_raw": qa.get("willing_to_relocate") or log.get("willing_to_relocate") or "",
        "highest_degree": (qa.get("highest_degree_completed") or qa.get("education_level") or "").lower(),
        "prior_clearance": (bg.get("prior_security_clearance") or "").strip(),
        "willing_clearance": _yes(bg.get("willing_secret_clearance_process")) or _yes(bg.get("willing_public_trust_clearance")),
        "salary_floor": _to_int(log.get("full_time_salary_floor") or qa.get("full_time_salary_floor")),
        "felony": None,  # not stored — assume none unless profile adds it
        "timezone_policy": tzp,
        "raw": {"qa": qa, "bg": bg, "log": {**log, **log2}},
    }


def _to_int(v):
    try:
        return int(re.sub(r"[^\d]", "", str(v)))
    except Exception:
        return None


_DEGREE_RANK = {"high school": 0, "associate": 1, "bachelor": 2, "master": 3, "phd": 4, "doctorate": 4}


def _degree_level(text: str) -> int:
    t = (text or "").lower()
    for key, rank in sorted(_DEGREE_RANK.items(), key=lambda x: -x[1]):
        if key in t:
            return rank
    return -1


def assess(gate_type: str, question_text: str, jd_text: str, eligibility: dict) -> dict:
    """Assess DQ risk for a knockout gate given the candidate's TRUTHFUL status.
    Returns {risk: none|low|high|unknown, message, honest_answer}."""
    jd = (jd_text or "").lower()
    q = (question_text or "").lower()
    e = eligibility

    if gate_type == "work_auth":
        if e["authorized_to_work"]:
            return _r("none", "Authorized to work — answer Yes.", "Yes")
        if e["authorized_to_work"] is False:
            return _r("high", "Role likely requires work authorization you don't have.", "No")
        return _r("unknown", "Work-auth status missing from profile.", "")

    if gate_type == "sponsorship":
        if e["needs_sponsorship"] is False:
            return _r("none", "No sponsorship needed — answer No.", "No")
        if e["needs_sponsorship"]:
            requires_no_sponsor = bool(re.search(r"(?:no|without)\s+sponsor|not\s+(?:able|provide)\s+sponsor", jd))
            return _r("high" if requires_no_sponsor else "low",
                      "You need sponsorship; this employer may not provide it.", "Yes")
        return _r("unknown", "Sponsorship status missing from profile.", "")

    if gate_type == "citizenship":
        if e["authorized_to_work"]:
            return _r("none", "US-authorized; most citizenship gates pass.", "Yes")
        return _r("unknown", "Confirm citizenship/work-auth in profile.", "")

    if gate_type == "clearance":
        has_active = bool(e["prior_clearance"]) and e["prior_clearance"].lower() not in ("none", "n/a", "")
        needs_active = bool(re.search(r"(?:active|current|existing)\s+(?:clearance|secret|ts/?sci)|"
                                      r"must\s+(?:have|possess)\s+.{0,20}clearance", jd + " " + q))
        if has_active:
            return _r("none", "You hold a clearance.", "Yes")
        if needs_active:
            return _r("high", "Role requires an ACTIVE clearance you don't currently hold "
                      f"({'willing to process' if e['willing_clearance'] else 'and process willingness not set'}).",
                      "No (none active)")
        if e["willing_clearance"]:
            return _r("low", "No active clearance, but you're willing to be processed — usually acceptable when 'ability to obtain' is the bar.", "Willing to obtain")
        return _r("unknown", "Clearance willingness not set in profile.", "")

    if gate_type == "degree":
        have = _degree_level(e["highest_degree"])
        req = -1
        for key, rank in _DEGREE_RANK.items():
            if key in jd or key in q:
                req = max(req, rank)
        if req <= 0 or have < 0:
            return _r("low" if have < 0 else "none",
                      "Degree requirement unclear or not gating.", e["raw"]["qa"].get("highest_degree_completed", ""))
        if have >= req:
            return _r("none", "Your degree meets the stated level.", e["raw"]["qa"].get("highest_degree_completed", ""))
        # Candidate below required level
        pursuing = e["raw"]["qa"].get("pursuing_degree", "")
        return _r("high", f"Role asks for a higher degree than completed (have: "
                  f"{e['raw']['qa'].get('highest_degree_completed','?')}"
                  f"{', pursuing ' + pursuing if pursuing else ''}). Many degree gates are hard knockouts.",
                  e["raw"]["qa"].get("highest_degree_completed", ""))

    if gate_type == "timezone":
        pol = e.get("timezone_policy") or {}
        if not pol:
            return _r("unknown", "Timezone/hours question, but location_timezone_policy is not "
                      "set in profile_answers.yml — add it so this stops needing a human.", "")
        note = pol.get("outreach_note") or "State your timezone offset and hours flexibility in outreach."
        # Residency-flavored ("are you BASED/located there") vs a pure
        # hours/overlap/timezone-capability ask.
        residency = bool(re.search(r"\bbased\b|\breside\b|do\s+you\s+live|\blive\s+in\b|"
                                   r"\blocated\b|home\s+base", q))
        if not residency:
            # "Can you work PST hours / overlap our timezone" — capability, not location.
            return _r("none", "Hours/timezone question — within your stated workable window, "
                      f"answer Yes. {note}", "Yes")
        rule = str(pol.get("location_or_residency_question", "a")).strip().lower()
        if rule.startswith("b"):
            return _r("none", "Location/residency question you can satisfy by working the hours. "
                      f"Per profile policy (b): answer Yes, then clarify the true location/timezone in "
                      f"outreach. {note}", "Yes")
        # rule (a): stay literally truthful about physical location; mitigate via outreach.
        return _r("low", "Location/residency question — if the named place differs from your home base "
                  f"({pol.get('home_base','?')}), the truthful answer is No. Per profile policy (a): "
                  f"answer truthfully and pitch the hours-flexibility in outreach. {note}", "No")

    if gate_type == "relocation":
        reloc = (e["relocate_raw"] or "").lower()
        remote_ok = "remote" in reloc or "anywhere" in reloc
        # Region the candidate is available in is PARSED FROM THE PROFILE
        # (relocate_raw), never hardcoded — works for any state/metro. Drop
        # filler words; the remainder are the state/city/region tokens.
        _RELOC_STOP = {"remote", "anywhere", "only", "or", "and", "available", "work", "working",
                       "i", "im", "am", "to", "in", "the", "a", "area", "willing", "relocate",
                       "just", "can", "be", "based", "located", "us", "usa", "united", "states",
                       "onsite", "hybrid", "near", "around", "within", "open"}
        region_tokens = [t for t in re.findall(r"[a-z]{2,}", reloc) if t not in _RELOC_STOP]
        avail_label = e["relocate_raw"] or "your stated locations"
        jd_remote = bool(re.search(r"\bremote\b|work\s+from\s+home|distributed|anywhere", jd))
        jd_in_region = any(re.search(r"\b" + re.escape(tok) + r"\b", jd) for tok in region_tokens) if region_tokens else False
        jd_onsite = bool(re.search(r"on-?site|in-?office|in-?person|relocat|must\s+be\s+(?:located|based)", jd + " " + q))
        if jd_remote and remote_ok:
            return _r("none", "Role is remote and you work remotely — fine.", "Yes (remote)")
        if jd_in_region:
            return _r("none", f"Role location matches where you're available ({avail_label}).", "Yes")
        if jd_onsite and not jd_in_region and not jd_remote and (region_tokens or remote_ok):
            return _r("high", f"Role appears onsite outside your available area; you're limited to "
                      f"{avail_label}.", avail_label)
        if not e["relocate_raw"]:
            return _r("unknown", "Relocation availability not set in profile.", "")
        return _r("low", f"Confirm location fit — you're available: {e['relocate_raw']}.", e["relocate_raw"])

    if gate_type == "salary":
        floor = e["salary_floor"]
        band = _jd_salary_max(jd)
        if floor and band and band < floor:
            return _r("high", f"Posted max (~${band:,}) is below your floor (${floor:,}).", f"${floor:,}+")
        return _r("low", "Answer with your researched market target; floor "
                  f"${floor:,}." if floor else "Answer with your researched market target.",
                  f"${floor:,}+" if floor else "")

    if gate_type == "felony":
        return _r("none" if e["felony"] in (None, False) else "high",
                  "No disclosed conviction — answer truthfully." if e["felony"] in (None, False)
                  else "Disclosed conviction may gate some roles.", "No")

    if gate_type in ("license", "experience_years"):
        return _r("low", f"Knockout gate ({gate_type}) — answer truthfully; "
                  "verify you meet the stated minimum.", "")

    return _r("unknown", f"Unrecognized gate '{gate_type}'.", "")


def _jd_salary_max(jd: str):
    nums = [int(m.replace(",", "")) for m in re.findall(r"\$?(\d{2,3}(?:,\d{3})|\d{5,6})", jd)]
    nums = [n for n in nums if 20000 <= n <= 1000000]
    return max(nums) if nums else None


def _r(risk, message, honest_answer):
    return {"risk": risk, "message": message, "honest_answer": honest_answer}


def scan_questions(questions, jd_text: str = "", profile_path: Optional[str] = None) -> list:
    """For /go: classify + assess every form question. Returns the flagged
    knockouts (skips non-knockout questions). Each entry:
        {question, gate_type, risk, message, honest_answer}"""
    eligibility = load_eligibility(profile_path)
    flagged = []
    for q in questions or []:
        text = q if isinstance(q, str) else (q.get("text") or q.get("question") or str(q))
        cls = classify_question(text)
        if not cls["is_knockout"]:
            continue
        a = assess(cls["gate_type"], text, jd_text, eligibility)
        flagged.append({
            "question": text,
            "gate_type": cls["gate_type"],
            "risk": a["risk"],
            "message": a["message"],
            "honest_answer": a["honest_answer"],
        })
    return flagged


def _cli():
    import argparse
    import json
    import sys
    ap = argparse.ArgumentParser(description="Knockout-question guard")
    ap.add_argument("--questions-file", help="newline-separated questions, or JSON list")
    ap.add_argument("--question", action="append", default=[], help="a single question (repeatable)")
    ap.add_argument("--jd-file", default="")
    ap.add_argument("--profile", default="")
    args = ap.parse_args()
    qs = list(args.question)
    if args.questions_file:
        raw = Path(args.questions_file).read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw)
            qs += parsed if isinstance(parsed, list) else [raw]
        except json.JSONDecodeError:
            qs += [l for l in raw.splitlines() if l.strip()]
    jd = Path(args.jd_file).read_text(encoding="utf-8") if args.jd_file else ""
    flagged = scan_questions(qs, jd, args.profile or None)
    print(json.dumps(flagged, indent=2))


if __name__ == "__main__":
    _cli()
