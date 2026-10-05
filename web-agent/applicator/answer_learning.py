"""
Answer Learning — improves auto-apply answers over time.

After each submission, compares the original auto-generated answers
against what the user actually submitted (after edits). If the user
changed an answer, the edit is saved as the new ground truth.

Priority chain:
  1. learned_answers (user-edited versions — highest quality)
  2. profile_answers.yml original (ground truth from interview)
  3. LLM generation (fallback for new question types)

Over time, the system converges toward the user's voice because
every edit teaches it.
"""

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

_JOB_SEARCH_DIR = Path(__file__).parent.parent


def _profile_answers_path() -> Path:
    """profile_dir()/profile_answers.yml (repo in dev, app-data when packaged), repo fallback. The
    bundle dir is read-only + has no profile_answers.yml, so reads/writes there silently kill the
    'learn from your edits' loop on every install."""
    try:
        import sys as _s
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import profile_path
        return profile_path("profile_answers.yml")
    except Exception:
        return _JOB_SEARCH_DIR / "profile_answers.yml"


PROFILE_PATH = _profile_answers_path()

# Maps question text patterns to learned_answers keys
QUESTION_TYPE_PATTERNS = {
    "why_this_company": [
        r"why.*company", r"why.*interest", r"why.*excit",
        r"why.*role", r"why.*want.*work", r"what.*attract",
    ],
    "describe_a_challenge": [
        r"challenge", r"difficult.*situation", r"fail",
        r"obstacle", r"setback", r"problem.*solv",
    ],
    "biggest_accomplishment": [
        r"accomplish", r"proud", r"biggest.*built",
        r"achievement", r"significant.*project",
    ],
    "work_style": [
        r"work.*style", r"how.*do.*you.*work", r"approach.*work",
        r"describe.*workflow",
    ],
    "leadership": [
        r"lead", r"manage.*team", r"mentor",
        r"collaborat",
    ],
    "strengths": [
        r"strength", r"best.*at", r"good.*at",
        r"strongest.*skill", r"superpower",
    ],
    "weaknesses": [
        r"weakness", r"improve", r"development.*area",
        r"working.*on",
    ],
    "unique_value": [
        r"unique", r"different", r"stand.*out",
        r"set.*apart", r"distinguish",
    ],
    "additional_info": [
        r"anything.*else", r"additional", r"is.*there.*anything",
        r"what.*else",
    ],
}


def _update_learned_answers_section(file_path: Path, new_learned_answers: dict) -> None:
    """Replace only the `learned_answers:` block in a YAML file, preserving comments.

    The full file is read as text, the `learned_answers:` block (top-level key, any
    indented continuation lines) is located and replaced with a freshly-dumped block
    from `new_learned_answers`. If the key is absent, the new block is appended.
    Everything else — comments, blank lines, ordering, formatting — is preserved
    byte-for-byte.
    """
    serialized = yaml.dump(
        {"learned_answers": new_learned_answers},
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    ).rstrip("\n")

    if not file_path.exists():
        file_path.write_text(serialized + "\n", encoding="utf-8")
        return

    lines = file_path.read_text(encoding="utf-8").splitlines(keepends=True)

    start_idx = None
    for i, line in enumerate(lines):
        # Match a top-level `learned_answers:` key (no leading whitespace).
        if re.match(r"^learned_answers\s*:", line):
            start_idx = i
            break

    if start_idx is None:
        # Append the block; ensure exactly one trailing newline before it.
        existing = "".join(lines)
        if existing and not existing.endswith("\n"):
            existing += "\n"
        file_path.write_text(existing + serialized + "\n", encoding="utf-8")
        return

    # Find end of block: next top-level key (non-indented, non-blank, non-comment),
    # or end of file.
    end_idx = len(lines)
    for j in range(start_idx + 1, len(lines)):
        stripped = lines[j].lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        # A top-level key has no leading whitespace.
        if not lines[j].startswith((" ", "\t")):
            end_idx = j
            break

    new_lines = lines[:start_idx] + [serialized + "\n"] + lines[end_idx:]
    file_path.write_text("".join(new_lines), encoding="utf-8")


def classify_question(question_text: str) -> Optional[str]:
    """Classify a question into a learned_answers key."""
    q_lower = question_text.lower()
    for key, patterns in QUESTION_TYPE_PATTERNS.items():
        for pattern in patterns:
            if re.search(pattern, q_lower):
                return key
    return None


def learn_from_edits(
    original_answers: dict,
    submitted_answers: dict,
    questions: list,
    company_name: str,
    role_title: str,
) -> list:
    """Compare original vs submitted answers and save edits.

    Args:
        original_answers: {question_id: original_answer}
        submitted_answers: {question_id: user_edited_answer}
        questions: list of question dicts (with "id" and "text")
        company_name: company name for the learned_from field
        role_title: role title for the learned_from field

    Returns:
        List of learned answer keys that were updated.
    """
    if not PROFILE_PATH.exists():
        logger.warning("Profile not found at %s — cannot save learned answers", PROFILE_PATH)
        return []

    with open(PROFILE_PATH, encoding="utf-8") as f:
        profile = yaml.safe_load(f) or {}

    learned = profile.get("learned_answers", {})
    if not isinstance(learned, dict):
        learned = {}

    updated_keys = []
    question_map = {q["id"]: q for q in questions}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for question_id, original in original_answers.items():
        submitted = submitted_answers.get(question_id)
        if not submitted or submitted == original:
            continue

        # User edited this answer — their version is better
        question = question_map.get(question_id, {})
        question_text = question.get("text", question_id)
        answer_key = classify_question(question_text)

        if not answer_key:
            logger.debug(
                "Could not classify question '%s' — edit not saved to learned_answers",
                question_text[:50],
            )
            continue

        existing = learned.get(answer_key, {})
        times_used = existing.get("times_used", 0) if isinstance(existing, dict) else 0
        times_edited = existing.get("times_edited", 0) if isinstance(existing, dict) else 0

        learned[answer_key] = {
            "last_answer": submitted,
            "learned_from": f"{company_name} — {role_title} — {today}",
            "times_used": times_used + 1,
            "times_edited": times_edited + 1,
        }
        updated_keys.append(answer_key)
        logger.info("Learned answer for '%s' from %s edit", answer_key, company_name)

    if updated_keys:
        _update_learned_answers_section(PROFILE_PATH, learned)
        logger.info("Saved %d learned answers to profile", len(updated_keys))

    # Phase-2 DAO mirror: also stash the verbatim submitted answers onto the
    # applications row so we can compare drift across re-applies. Non-fatal.
    try:
        import json as _json
        import sys as _sys
        job_search_dir = PROFILE_PATH.parent
        if str(job_search_dir) not in _sys.path:
            _sys.path.insert(0, str(job_search_dir))
        from db import store
        app = store.get_application_by_company_role(
            company_name=company_name, role_title=role_title,
        )
        if app and submitted_answers:
            conn = store.get_db()
            try:
                conn.execute(
                    "UPDATE applications SET custom_answers_json = ? WHERE id = ?",
                    (_json.dumps(submitted_answers), app["id"]),
                )
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        logger.warning("DAO custom-answers mirror failed (non-fatal): %s", e)

    return updated_keys


def increment_usage(question_text: str) -> None:
    """Increment the usage counter for a learned answer (called when reused without edits)."""
    if not PROFILE_PATH.exists():
        return

    answer_key = classify_question(question_text)
    if not answer_key:
        return

    with open(PROFILE_PATH, encoding="utf-8") as f:
        profile = yaml.safe_load(f) or {}

    learned = profile.get("learned_answers", {})
    if not isinstance(learned, dict) or answer_key not in learned:
        return

    entry = learned[answer_key]
    if isinstance(entry, dict):
        entry["times_used"] = entry.get("times_used", 0) + 1
        _update_learned_answers_section(PROFILE_PATH, learned)
