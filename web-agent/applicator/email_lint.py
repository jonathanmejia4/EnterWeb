"""Gate-1 deterministic linter for outbound person-to-person emails.

Part of the three-gate email pipeline (Gate 1 lint -> Gate 2 email-critic -> Gate 3 send-auth).
This module is the SOURCE OF TRUTH for the *mechanical* rules: em dashes, semicolons,
rhetorical questions, banned prose words, AI-gush openers, and per-medium length bands.
It runs BEFORE the LLM email-critic so the critic never spends tokens on things a regex
can decide. The critic (Gate 2) owns *voice* judgment only.

Mediums (warm & human voice, see ../email-voice-guide.md):
    followup    recruiter / hiring-manager follow-up after applying   ~90-160 words
    cold_email  cold outreach to a founder / hiring manager           100-180 words
    reachout    LinkedIn reach-out DM (no formal signature)            60-120 words

CLI:
    python -m applicator.email_lint --medium followup --file draft.md
    cat draft.md | python -m applicator.email_lint --medium cold_email
Exit code 0 = passed (no HIGH violations), 2 = failed.

Reuses the ban-list + compiled-regex + `_contains` pattern from
resume-builder/bullet_rewriter.py, but with the PROSE banned vocabulary from
writing-style-guide.md (not the tech-term list, which is resume-specific).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Optional

# ── Per-medium length bands (words, signature excluded) ─────────────────────────
# Authoritative for these 3 mediums. Reconciles writing-style-guide.md:101,207
# (warm voice runs slightly leaner than the dense connected-fragment style).
MEDIUM_BANDS: dict[str, tuple[int, int]] = {
    "followup": (90, 160),
    "cold_email": (100, 180),
    "reachout": (60, 120),
}

# ── Banned prose vocabulary (case-insensitive) ──────────────────────────────────
# Mirrors writing-style-guide.md banned lists. Ambiguous filler that throws false
# positives in a deterministic pass (just / discover / navigate) is left to the
# Gate-2 critic's context judgment, NOT flagged here.
BANNED_PROSE_WORDS: list[str] = [
    # transitions
    "however", "furthermore", "moreover", "hence", "notably", "ultimately",
    "significantly", "in conclusion", "in summary", "in closing",
    # corporate adjectives
    "crucial", "essential", "vital", "comprehensive", "robust", "seamless",
    "holistic", "groundbreaking", "cutting-edge", "remarkable", "pivotal",
    "intricate", "innovative", "revolutionary", "unprecedented", "turnkey",
    "scalable", "proactive",
    # AI verbs
    "utilize", "facilitate", "foster", "underscore", "illuminate", "unveil",
    "elucidate", "delve", "embark", "crafting", "streamline", "ideate", "empower",
    # AI nouns
    "realm", "game-changer", "tapestry", "testament", "paradigm", "synergy",
    "bandwidth", "ecosystem", "thought leader",
    # AI phrases
    "play a crucial role", "it is important to note", "it is worth noting",
    "in today's world", "in order to", "due to the fact that", "a wide range of",
    "valuable insights", "deeper understanding", "this ensures that",
    "move the needle", "deep dive", "drill down", "end-to-end",
    "next-generation", "value-add", "win-win", "world-class", "best-in-class",
    "bleeding edge", "actionable",
    # filler
    "literally", "certainly", "basically", "skyrocket", "revolutionize",
    # leverage family
    "leverage", "leveraging", "leveraged",
]

# AI-gush openers / phrases — HIGH severity (the warm voice must never gush).
AI_GUSH_PATTERNS: list[str] = [
    r"\bI[' ]?a?m\s+passionate\b",
    r"\bpassionate about\b",
    r"\bI[' ]?a?m\s+excited\b",
    r"\bexcited\s+(?:to|about|for)\b",
    r"\bthrilled\b",
    r"\bI thrive\b",
    r"\bI[' ]?a?m\s+eager\b",
    r"\bdelighted to\b",
    r"\bperfect fit\b",
    r"\bdream (?:job|role)\b",
]

_BANNED_PATTERNS = [
    (re.compile(r"\b" + re.escape(w) + r"\b", re.IGNORECASE), w)
    for w in BANNED_PROSE_WORDS
]
_GUSH_PATTERNS = [re.compile(p, re.IGNORECASE) for p in AI_GUSH_PATTERNS]

# Signature lines look like: an email, a phone number, or a bare domain / profile URL.
_SIG_LINE = re.compile(
    r"^\s*(?:"
    r"[\w.+-]+@[\w-]+\.[\w.-]+"                       # email
    r"|\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}"           # phone
    r"|(?:https?://)?(?:www\.)?[\w-]+\.(?:com|net|io|pro|dev|me|co)\b\S*"  # url/domain
    r")\s*$",
    re.IGNORECASE,
)


def _strip_signature(text: str) -> str:
    """Drop a trailing contiguous block of signature-like lines (name + contacts).

    Counts prose only. A signature block is the final run of lines where most are
    contact lines (email/phone/url); the name line immediately above it is dropped too.
    """
    lines = text.rstrip().split("\n")
    i = len(lines) - 1
    contact_hits = 0
    cut = len(lines)
    while i >= 0:
        ln = lines[i].strip()
        if ln == "":
            i -= 1
            continue
        if _SIG_LINE.match(ln):
            contact_hits += 1
            cut = i
            i -= 1
            continue
        # First non-contact line from the bottom: if we already saw >=2 contact
        # lines, treat THIS as the name line of the signature and cut it too.
        if contact_hits >= 2:
            cut = i
        break
    if contact_hits >= 2:
        return "\n".join(lines[:cut]).rstrip()
    return text.rstrip()


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for para in text.split("\n"):
        para = para.strip()
        if not para:
            continue
        out.extend(s.strip() for s in _SENTENCE_SPLIT.split(para) if s.strip())
    return out


def _word_count(text: str) -> int:
    return len(re.findall(r"\b[\w'-]+\b", text))


def lint(text: str, medium: str) -> dict:
    """Deterministically lint an email body for the given medium.

    Returns:
        {
          passed: bool,                # True iff zero HIGH violations
          medium: str,
          violations: [{code, severity, match, loc}],   # loc = 1-based line number
          stats: {word_count, em_dash, semicolon, rhetorical_q, banned_word, ai_gush},
        }
    """
    if medium not in MEDIUM_BANDS:
        raise ValueError(
            f"unknown medium {medium!r}; expected one of {sorted(MEDIUM_BANDS)}"
        )

    violations: list[dict] = []
    lines = text.split("\n")

    def line_of(idx: int) -> int:
        return text.count("\n", 0, idx) + 1

    # A. Banned punctuation — em dash & semicolon are HIGH (always wrong).
    em = [m.start() for m in re.finditer(r"—", text)]  # — only; hyphen-minus ok
    for pos in em:
        violations.append({"code": "em_dash", "severity": "high",
                           "match": "—", "loc": line_of(pos)})
    semis = [m.start() for m in re.finditer(r";", text)]
    for pos in semis:
        violations.append({"code": "semicolon", "severity": "high",
                           "match": ";", "loc": line_of(pos)})

    # Rhetorical questions — MEDIUM for emails (a genuine soft question can be
    # human; default-discourage rather than hard-block like the cover-letter rubric).
    rq = 0
    for s in _sentences(text):
        if s.endswith("?"):
            rq += 1
            violations.append({"code": "rhetorical_q", "severity": "medium",
                               "match": s[:60], "loc": 0})

    # B. Banned prose words — MEDIUM.
    banned_hits = 0
    for pattern, word in _BANNED_PATTERNS:
        m = pattern.search(text)
        if m:
            banned_hits += 1
            violations.append({"code": "banned_word", "severity": "medium",
                               "match": word, "loc": line_of(m.start())})

    # AI-gush openers / phrases — HIGH.
    gush_hits = 0
    for pattern in _GUSH_PATTERNS:
        m = pattern.search(text)
        if m:
            gush_hits += 1
            violations.append({"code": "ai_gush", "severity": "high",
                               "match": m.group(0), "loc": line_of(m.start())})

    # C. Length band (signature excluded) — MEDIUM.
    prose = _strip_signature(text)
    wc = _word_count(prose)
    lo, hi = MEDIUM_BANDS[medium]
    if wc < lo:
        violations.append({"code": "length_under", "severity": "medium",
                           "match": f"{wc}w < {lo}", "loc": 0})
    elif wc > hi:
        violations.append({"code": "length_over", "severity": "medium",
                           "match": f"{wc}w > {hi}", "loc": 0})

    passed = not any(v["severity"] == "high" for v in violations)
    return {
        "passed": passed,
        "medium": medium,
        "violations": violations,
        "stats": {
            "word_count": wc,
            "em_dash": len(em),
            "semicolon": len(semis),
            "rhetorical_q": rq,
            "banned_word": banned_hits,
            "ai_gush": gush_hits,
        },
    }


def _main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Gate-1 deterministic email linter.")
    ap.add_argument("--medium", required=True, choices=sorted(MEDIUM_BANDS))
    ap.add_argument("--file", help="path to the draft; omit to read stdin")
    args = ap.parse_args(argv)

    text = open(args.file, encoding="utf-8").read() if args.file else sys.stdin.read()
    result = lint(text, args.medium)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(_main())
