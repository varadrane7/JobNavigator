"""Fact-grounding rules that the code puts in the system prompt of every cover-letter
call. The editable templates are per-account settings and seed_settings never
rewrites a stored one, so a rule that lives only in a template never reaches an existing
install."""

COVER_LETTER_GROUNDING = (
    "Grounding rules (they override any other instruction):\n"
    "- Claim no tenure, years of experience or career span beyond what the resume dates "
    "show (no 'for the past decade', no 'my whole career').\n"
    "- Claim no scope the resume does not state: team size, scale, ownership, domains or "
    "systems (no 'serving infrastructure' unless the resume says serving).\n"
    "- Name only tools and systems the resume names, in the use the resume gives them "
    "(a tool the resume lists for training stays training).\n"
    "- If the job asks for something the resume lacks, leave it out. Do not imply it.\n"
    "- State no motivation, personal reason or tie to the company that the candidate did "
    "not state. With none given, hook on what the role needs.\n"
    "- Every number comes from the resume or the proof points, unchanged.\n"
    "- No work-authorization, visa or sponsorship statement.\n"
    "- Keep the body under 250 words."
)
