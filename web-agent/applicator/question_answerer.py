"""
Custom Question Answerer — two-tier answer generation.

Tier 1: Pattern-match factual questions to quick_answers (no LLM call).
Tier 2: Claude generates personalized answers grounded in profile_answers.yml.

NEVER fabricates answers. All responses are grounded in the user's own words
from their profile interview.
"""

import logging
import os
import re
import sys
from pathlib import Path
from typing import Optional

import yaml

logger = logging.getLogger(__name__)

_JOB_SEARCH_DIR = Path(__file__).parent.parent
if str(_JOB_SEARCH_DIR) not in sys.path:
    sys.path.insert(0, str(_JOB_SEARCH_DIR))


def load_profile_answers() -> dict:
    """Load the user's profile answers from YAML (profile_dir(): repo in dev, app-data when packaged).
    Reading the bundle dir would always FileNotFoundError on installs and abort form-fill (auto_apply
    calls this unconditionally) — same profile_path() fix already applied to load_config()."""
    try:
        import sys as _s
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import profile_path
        answers_path = profile_path("profile_answers.yml")
    except Exception:
        answers_path = _JOB_SEARCH_DIR / "profile_answers.yml"
    if not answers_path.exists():
        raise FileNotFoundError(
            "Profile not found. Run /setup-profile first to create profile_answers.yml"
        )
    with open(answers_path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config() -> dict:
    """Load the user's config.yml for standard profile fields (profile_dir(): repo in dev,
    app-data when packaged; repo fallback)."""
    try:
        import sys as _s
        _m = str(_JOB_SEARCH_DIR / "mcp_server")
        if _m not in _s.path:
            _s.path.insert(0, _m)
        from app_paths import profile_path
        config_path = profile_path("config.yml")
    except Exception:
        config_path = _JOB_SEARCH_DIR / "config.yml"
    if not config_path.exists():
        return {}
    with open(config_path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data.get("profile", {})


# --- Tier 1: Pattern matching for factual questions ---

# Maps label patterns to quick_answer keys
FACTUAL_PATTERNS = {
    r"authorized.*work|legally.*authorized|work.*authorization": "authorized_to_work",
    r"sponsor|visa.*sponsor": "sponsorship_needed",
    r"years.*experience|experience.*years": "years_experience",
    r"start.*date|earliest.*start|when.*start|available.*start": "earliest_start",
    r"notice.*period": "notice_period",
    r"relocat": "willing_to_relocate",
    r"\blanguage": "languages",  # word boundary so "challenge" doesn't match
    r"education|degree|highest.*level": "education_level",
    r"driver.*licen": "has_drivers_license",
    r"reliable.*transport": "has_reliable_transportation",
    r"felony|conviction|criminal.*record": "felony_conviction",
    r"18.*older|age.*requirement|legal.*age": "age_18_or_older",
    r"\bsalary\b.*expect|\bcompensation\b.*expect|desired\s+\bsalary\b": "_salary",
    r"linkedin.*url|linkedin.*profile": "_linkedin",
    r"github|portfolio.*url|personal.*website": "_website",
}


def match_factual(question_text: str, quick_answers: dict, profile: dict) -> Optional[str]:
    """Try to answer a question from quick_answers or profile without LLM.

    Returns the answer string if matched, None if LLM is needed.
    """
    q_lower = question_text.lower()

    for pattern, key in FACTUAL_PATTERNS.items():
        if not re.search(pattern, q_lower):
            continue

        if key == "_salary":
            return profile.get("salary_range", quick_answers.get("salary_range", ""))
        if key == "_linkedin":
            config = load_config()
            return config.get("linkedin", "")
        if key == "_website":
            config = load_config()
            return config.get("website", "") or config.get("github", "")

        value = quick_answers.get(key, "")
        if value:
            return value

    return None


# --- Tier 2: LLM-generated answers grounded in profile ---

def _select_profile_context(question_text: str, profile: dict) -> str:
    """Select the most relevant profile sections for a question."""
    q_lower = question_text.lower()
    sections = []

    # Always include the elevator pitch
    about = profile.get("about_you", {})
    if about.get("tell_me_about_yourself"):
        sections.append(f"About me: {about['tell_me_about_yourself']}")

    # Match question type to profile sections
    if any(w in q_lower for w in ["why", "company", "interest", "excited", "motivat"]):
        if about.get("why_looking"):
            sections.append(f"Why looking: {about['why_looking']}")
        values = profile.get("values_culture", {})
        if values.get("ideal_company"):
            sections.append(f"Ideal company: {values['ideal_company']}")

    if any(w in q_lower for w in ["challenge", "difficult", "fail", "mistake", "problem"]):
        if about.get("failure_and_lesson"):
            sections.append(f"Challenge/failure: {about['failure_and_lesson']}")

    if any(w in q_lower for w in ["strength", "best", "good at", "skill"]):
        strengths = profile.get("strengths_weaknesses", {})
        if strengths.get("strongest_technical_skill"):
            sections.append(f"Strongest skill: {strengths['strongest_technical_skill']}")
        if strengths.get("non_technical_strength"):
            sections.append(f"People skill: {strengths['non_technical_strength']}")

    if any(w in q_lower for w in ["weakness", "improve", "development area"]):
        strengths = profile.get("strengths_weaknesses", {})
        if strengths.get("real_weakness"):
            sections.append(f"Weakness: {strengths['real_weakness']}")

    if any(w in q_lower for w in ["built", "project", "accomplish", "proud"]):
        if about.get("biggest_thing_built"):
            sections.append(f"Biggest build: {about['biggest_thing_built']}")
        optional = profile.get("optional_depth", {})
        if optional.get("side_project"):
            sections.append(f"Side project: {optional['side_project']}")

    if any(w in q_lower for w in ["team", "lead", "collaborat", "manage"]):
        optional = profile.get("optional_depth", {})
        if optional.get("leading_a_team"):
            sections.append(f"Leadership: {optional['leading_a_team']}")

    if any(w in q_lower for w in ["learn", "adapt", "new technology", "pick up"]):
        optional = profile.get("optional_depth", {})
        if optional.get("learning_something_new"):
            sections.append(f"Learning fast: {optional['learning_something_new']}")

    if any(w in q_lower for w in ["unique", "different", "stand out", "set apart"]):
        optional = profile.get("optional_depth", {})
        if optional.get("what_makes_you_different"):
            sections.append(f"What's different: {optional['what_makes_you_different']}")

    if any(w in q_lower for w in ["work style", "how do you work", "approach"]):
        if about.get("work_style"):
            sections.append(f"Work style: {about['work_style']}")

    if any(w in q_lower for w in ["anything else", "additional", "is there anything"]):
        optional = profile.get("optional_depth", {})
        if optional.get("anything_else"):
            sections.append(f"Additional: {optional['anything_else']}")

    # Fallback: include the biggest build and work style
    if len(sections) <= 1:
        if about.get("biggest_thing_built"):
            sections.append(f"Biggest build: {about['biggest_thing_built']}")
        if about.get("work_style"):
            sections.append(f"Work style: {about['work_style']}")

    return "\n".join(sections)


def build_answer_prompt(
    question_text: str,
    profile: dict,
    company_name: str,
    role_title: str,
    dossier: str = "",
    evaluation_summary: str = "",
    max_length: Optional[int] = None,
    # Portfolio context — richer details than profile alone
    interview_stories: str = "",      # from interview-talking-points.md
    system_architecture: str = "",    # from system-architecture.md
    project_stats: str = "",          # from project-stats.md
    code_highlights: str = "",        # from code-highlights.md
) -> str:
    """Build the LLM prompt for answering a custom question."""
    profile_context = _select_profile_context(question_text, profile)
    char_limit = f"\nCharacter limit: {max_length}" if max_length else ""

    portfolio_section = ""
    if any([interview_stories, system_architecture, project_stats]):
        parts = []
        if interview_stories:
            parts.append(f"Interview Stories:\n{interview_stories}")
        if system_architecture:
            parts.append(f"Architecture Details:\n{system_architecture}")
        if project_stats:
            parts.append(f"Project Stats:\n{project_stats}")
        if code_highlights:
            parts.append(f"Code Highlights:\n{code_highlights}")
        portfolio_section = (
            "\n\nPortfolio context (use for specific details, numbers, and stories):\n\n"
            + "\n\n".join(parts)
        )

    return f"""You are filling out a job application for {company_name} — {role_title}.

The candidate's own words about themselves (use these as ground truth —
do not invent anything not here):
{profile_context}
{portfolio_section}

Company context:
{dossier or "No dossier available."}

Evaluation summary:
{evaluation_summary or "No evaluation available."}

Question: "{question_text}"{char_limit}

Write an answer that:
- Uses the candidate's authentic voice (reference their actual words)
- Connects their experience to THIS company specifically
- Uses specific numbers and details from the portfolio context when relevant
- Stays within the character limit if one is given
- Uses natural language (no corporate jargon, no buzzwords)
- Is 2-4 sentences unless the form asks for more
- Varies sentence length (short + long, not all the same)
- Sounds like a real person, not a template"""


def check_learned_answer(question_text: str, profile: dict) -> Optional[str]:
    """Check if we have a learned answer for this question type.

    Learned answers come from user edits to previous auto-filled answers.
    They take priority over fresh LLM generation.
    """
    learned = profile.get("learned_answers", {})
    if not learned:
        return None

    q_lower = question_text.lower()

    # Match by question type keywords
    type_patterns = {
        "why_this_company": ["why", "company", "interest", "excited"],
        "describe_a_challenge": ["challenge", "difficult", "fail", "obstacle"],
        "biggest_accomplishment": ["built", "accomplish", "proud", "achieve"],
        "work_style": ["work style", "how do you work", "approach"],
        "leadership": ["team", "lead", "manage"],
        "strengths": ["strength", "best", "good at"],
        "weaknesses": ["weakness", "improve", "area of development"],
        "unique_value": ["unique", "different", "stand out"],
        "additional_info": ["anything else", "additional", "is there anything"],
    }

    for answer_key, keywords in type_patterns.items():
        if answer_key not in learned:
            continue
        if any(kw in q_lower for kw in keywords):
            entry = learned[answer_key]
            if isinstance(entry, dict):
                return entry.get("last_answer", "")
            return str(entry)

    return None


class AnswerResult:
    """Result from answer_question — distinguishes direct answers from LLM prompts."""

    __slots__ = ("answer", "source", "needs_llm", "prompt")

    def __init__(self, answer: str, source: str, needs_llm: bool = False, prompt: str = ""):
        self.answer = answer      # The answer text (empty if needs_llm)
        self.source = source      # "learned", "factual", "option_match", "llm_needed"
        self.needs_llm = needs_llm  # True → answer is empty, prompt has the LLM prompt
        self.prompt = prompt      # The LLM prompt (only when needs_llm=True)


async def answer_question(
    question: dict,
    profile: dict,
    company_name: str,
    role_title: str,
    dossier: str = "",
    evaluation_summary: str = "",
    interview_stories: str = "",
    system_architecture: str = "",
    project_stats: str = "",
    code_highlights: str = "",
) -> AnswerResult:
    """Answer a custom question using the two-tier system.

    Priority:
    1. Learned answers (user-edited versions from previous applications)
    2. Factual pattern match (quick_answers — no LLM)
    3. Option match for select/radio
    4. Returns needs_llm=True with the prompt — caller must generate the answer

    Returns an AnswerResult. Callers MUST check result.needs_llm before using
    result.answer. If needs_llm is True, result.answer is empty and
    result.prompt contains the prompt for Claude to generate the answer.
    """
    question_text = question["text"]
    quick_answers = profile.get("quick_answers", {})

    # Priority 1: Learned answers
    learned = check_learned_answer(question_text, profile)
    if learned:
        logger.info("Using learned answer for: %s", question_text[:50])
        return AnswerResult(answer=learned, source="learned")

    # Priority 2: Factual pattern match (no LLM)
    factual = match_factual(question_text, quick_answers, profile)
    if factual:
        logger.info("Factual match for: %s", question_text[:50])
        return AnswerResult(answer=factual, source="factual")

    # Priority 3: For select/radio with options, try to match the best option
    if question.get("options"):
        matched = _match_best_option(question, quick_answers)
        if matched:
            return AnswerResult(answer=matched, source="option_match")

    # Priority 4: LLM needed — return the prompt, NOT an answer.
    # The caller (slash command) must pass this prompt to Claude and fill
    # the generated answer into the form. NEVER fill the prompt text itself.
    prompt = build_answer_prompt(
        question_text=question_text,
        profile=profile,
        company_name=company_name,
        role_title=role_title,
        dossier=dossier,
        evaluation_summary=evaluation_summary,
        max_length=question.get("max_length"),
        interview_stories=interview_stories,
        system_architecture=system_architecture,
        project_stats=project_stats,
        code_highlights=code_highlights,
    )
    logger.info("LLM answer needed for: %s", question_text[:50])
    return AnswerResult(answer="", source="llm_needed", needs_llm=True, prompt=prompt)


def _match_best_option(question: dict, quick_answers: dict) -> str:
    """For select/radio questions, try to match the best option."""
    q_lower = question["text"].lower()
    options = question.get("options", [])

    if not options:
        return ""

    # Try to match Yes/No questions to quick_answers
    yes_no_options = [o for o in options if o["text"].lower() in ("yes", "no")]
    if len(yes_no_options) == 2:
        factual = match_factual(question["text"], quick_answers, {})
        if factual:
            factual_lower = factual.lower()
            if factual_lower in ("yes", "no"):
                return factual_lower.capitalize()

    # Default: return first non-empty option (user will review in screenshot)
    for opt in options:
        if opt["value"] and opt["text"].strip():
            return opt["value"]

    return ""
