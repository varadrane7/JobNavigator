"""Cover-letter generation — builds the prompt and calls the LLM. Voice comes from the paired resume plus a selectable voice preset, with persona preferences supplying the "why this role/company" beat.
Prompt-caching split: cacheable PREFIX = resume + preferences + schema (stable per resume), per-job SUFFIX = JD + voice + length, so switching voice/length reuses the cached prefix."""
from backend.analyzer.prompt_fence import fence
import json
import logging
import re

from backend.analyzer.cv_scorer import _flatten_resume
from backend.analyzer.grounding_rules import COVER_LETTER_GROUNDING
from backend.analyzer.llm_client import call_cover_letter_llm
from backend.analyzer.model_json import UNPARSEABLE_MESSAGE, ModelReplyError, parse_model_json
from backend.accounts.settings import get_setting

logger = logging.getLogger("jobnavigator.cover_letter")

MAX_BODY_WORDS = 250

_LENGTH_INSTRUCTIONS = {
    "concise": "3 short paragraphs, about 150 words in the body.",
    "standard": "3 short paragraphs, about 200 words in the body.",
    "detailed": "3-4 short paragraphs, up to 250 words in the body.",
}


def resolve_voice_instruction(db, voice_id: str | None) -> tuple[str, str]:
    """Return (voice_id, instruction) for the given preset id, falling back to cover_letter_default_voice, then the first preset, then a neutral instruction; returns the resolved id so callers can persist it."""
    presets = []
    raw = get_setting(db, "cover_letter_voice_presets")
    if raw:
        try:
            presets = json.loads(raw)
        except (ValueError, TypeError):
            presets = []

    if not voice_id:
        voice_id = get_setting(db, "cover_letter_default_voice") or None

    by_id = {p.get("id"): p for p in presets if isinstance(p, dict)}
    if voice_id and voice_id in by_id:
        return voice_id, by_id[voice_id].get("instruction", "")
    if presets:
        first = presets[0]
        return first.get("id", ""), first.get("instruction", "")
    return "", "Professional, concise, concrete. No corporate filler."


def proof_block(bank: dict) -> str:
    """The persona point bank as proof lines, one approved wording per point, the ones with
    a number first: the letter's quantified proofs come from here or the resume, nowhere else."""
    lines = []
    for p in (bank or {}).get("points") or []:
        wordings = [w for w in p.get("wordings") or [] if (w.get("text") or "").strip()]
        if not wordings:
            continue
        text = wordings[0]["text"].strip()
        where = (p.get("entry") or "").strip()
        lines.append((not re.search(r"\d", text), f"- {where + ': ' if where else ''}{text}"))
    lines.sort(key=lambda x: x[0])           # stable: bank order within each group
    return "\n".join(line for _, line in lines)


# Letter-only habits on top of the résumé list: stock openers and enthusiasm words.
_LETTER_TONE_PATTERNS = [
    r"\bI am writing to\b", r"\bthrilled\b", r"\bexcited\b", r"\beager\b",
    r"\bI am confident\b", r"\bperfect fit\b", r"\bunique blend\b",
]


def tone_check(body: dict) -> dict:
    """{"words": body word count, "ai_tone": AI-tone patterns found} for a parsed letter."""
    from backend.analyzer.pick_tailor import AI_TONE_PATTERNS
    text = "\n".join(body.get("body_paragraphs") or [])
    hits = [p for p in AI_TONE_PATTERNS + _LETTER_TONE_PATTERNS if re.search(p, text, re.I)]
    return {"words": len(text.split()), "ai_tone": hits}


def _plain_dashes(body: dict) -> dict:
    """Em and en dashes read as machine-written: a comma or hyphen instead."""
    def fix(s: str) -> str:
        s = re.sub(r"\s*\N{EM DASH}\s*", ", ", s)
        return re.sub(r"\s*\N{EN DASH}\s*", "-", s)
    body["body_paragraphs"] = [fix(p) for p in body.get("body_paragraphs") or []]
    return body


def build_cover_letter_prompt(resume_data: dict, preferences: dict, jd_text: str,
                              voice_instruction: str, length: str,
                              prompt_template: str, bank: dict | None = None) -> tuple[str, str]:
    """Return (cached_prefix, suffix_prompt): the prefix is resume + proof points + preferences (stable per resume), the suffix is the editable prompt with JD/voice/length filled in."""
    resume_text = _flatten_resume(resume_data or {})
    pref_text = ""
    if preferences:
        try:
            pref_text = json.dumps(preferences, indent=2)
        except (TypeError, ValueError):
            pref_text = str(preferences)

    cached_prefix = (
        "You will write a cover letter. Use ONLY the facts in this candidate "
        "resume and persona preferences — never invent employers, titles, "
        "metrics, or skills.\n\n"
        "=== CANDIDATE RESUME ===\n" + resume_text + "\n\n"
        + ("=== PROOF POINTS (approved wordings; quote numbers exactly) ===\n" + proofs + "\n\n"
           if (proofs := proof_block(bank)) else "")
        + "=== PERSONA PREFERENCES (what the candidate values) ===\n" + (pref_text or "(none)")
    )

    length_instruction = _LENGTH_INSTRUCTIONS.get(length, _LENGTH_INSTRUCTIONS["standard"])
    suffix = (
        prompt_template
        .replace("{voice_instruction}", voice_instruction or "Professional and concise.")
        .replace("{length_instruction}", length_instruction)
        .replace("{job_description}", fence((jd_text or "")[:6000], "JOB POSTING"))
    )
    return cached_prefix, suffix


def parse_cover_letter_response(raw: str) -> dict:
    """Extract the {greeting, body_paragraphs[], closing, signature} JSON; raises json.JSONDecodeError when the reply carries none."""
    data = parse_model_json(raw)
    return {
        "greeting": (data.get("greeting") or "Dear Hiring Team,").strip(),
        "body_paragraphs": [str(p).strip() for p in (data.get("body_paragraphs") or []) if str(p).strip()],
        "closing": (data.get("closing") or "Sincerely,").strip(),
        "signature": (data.get("signature") or "").strip(),
    }


async def generate_cover_letter_body(resume_data: dict, preferences: dict, jd_text: str,
                                     voice_instruction: str, length: str,
                                     prompt_template: str, bank: dict | None = None) -> dict:
    """Call the LLM and return the parsed body dict. Caching enabled via prefix."""
    cached_prefix, suffix = build_cover_letter_prompt(
        resume_data, preferences, jd_text, voice_instruction, length, prompt_template, bank
    )
    system = (
        "You write short, plain cover letters. Write a specific letter grounded strictly "
        "in the candidate's resume, proof points and the job description. "
        "Never fabricate facts. Output only the requested JSON.\n\n"
        + COVER_LETTER_GROUNDING
    )
    resp = await call_cover_letter_llm(suffix, system, max_tokens=1500, cached_prefix=cached_prefix)
    try:
        parsed = parse_cover_letter_response(resp["text"])
    except json.JSONDecodeError as e:
        # The run's error goes straight to the user; a character offset into a
        # reply they never saw tells them nothing.
        logger.error(f"Cover letter JSON parse failed: {e}. Raw: {resp['text'][:500]}")
        raise ModelReplyError(UNPARSEABLE_MESSAGE)
    parsed = _plain_dashes(parsed)
    checks = tone_check(parsed)
    if checks["words"] > MAX_BODY_WORDS or checks["ai_tone"]:
        logger.warning(f"Cover letter over budget or AI-toned: {checks}")
    parsed["_usage"] = resp.get("usage", {})
    # What actually dispatched, for the caller's llm_call_log row.
    parsed["_llm"] = {
        "usage": resp.get("usage", {}),
        "provider": resp.get("provider"),
        "model": resp.get("model"),
    }
    return parsed
