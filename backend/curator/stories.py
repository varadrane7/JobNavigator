"""Varad's STAR story bank.

Stories live in persona.stories, a list of {id, title, situation, task, action, result, learning, point_ids,
themes, updated_at}. Varad writes them himself; the app only stores them, links them to point-bank points
(persona.resume_bank.points[].id), finds the ones that fit an interview, and says which common behavioral
themes and which bank points have no story yet. Nothing here writes story text, and nothing deletes a story.
"""
import re
import uuid
from typing import Optional

from backend.models.db import Persona, utcnow

# The behavioral themes interviewers ask about most; a theme counts as covered by a complete story only.
THEMES = ("conflict", "failure", "leadership", "ownership", "ambiguity", "deadline", "customer", "technical-depth")
STAR = ("situation", "task", "action", "result")
TEXT_FIELDS = ("title",) + STAR + ("learning",)
TITLE_CHARS, TEXT_CHARS = 120, 2000

# Words in a posting that suggest the interview will probe a theme (matched at a word start, lowercase).
_CUES = {
    "conflict": ("cross-functional", "stakeholder", "collaborat", "disagree", "partner with", "influence"),
    "failure": ("learn from", "growth mindset", "experiment"),
    "leadership": ("lead", "mentor", "leadership", "coach"),
    "ownership": ("ownership", "own ", "end-to-end", "end to end", "accountab", "autonom", "self-starter"),
    "ambiguity": ("ambigu", "fast-paced", "startup", "0 to 1", "zero to one", "early-stage", "scrappy"),
    "deadline": ("deadline", "fast-paced", "time-sensitive", "tight timeline"),
    "customer": ("customer", "client", "patient"),
    "technical-depth": ("architect", "system design", "scalab", "scale", "performance", "distributed", "latency"),
}


class StoryError(ValueError):
    """What was wrong with a story write."""


def _persona(db) -> Optional[Persona]:
    return db.query(Persona).first()


def stories_of(persona) -> list:
    rows = getattr(persona, "stories", None) if persona is not None else None
    return [s for s in rows or [] if isinstance(s, dict) and s.get("id")]


def complete(story: dict) -> bool:
    return all(str(story.get(k) or "").strip() for k in STAR)


def bank_point_ids(bank: Optional[dict]) -> list:
    return [p["id"] for p in (bank or {}).get("points") or [] if isinstance(p, dict) and p.get("id")]


def _bank(persona) -> dict:
    b = getattr(persona, "resume_bank", None) if persona is not None else None
    return b if isinstance(b, dict) else {}


def row(story: dict) -> dict:
    """The short form of a story for lists."""
    return {"id": story["id"], "title": story.get("title"), "themes": story.get("themes") or [],
            "point_ids": story.get("point_ids") or [], "complete": complete(story),
            "updated": (story.get("updated_at") or "")[:10] or None}


# ── writes ───────────────────────────────────────────────────────────────────

def _clean(data: dict, known_points: set) -> dict:
    out = {}
    for k in TEXT_FIELDS:
        if k in data:
            v = "" if data[k] is None else data[k]
            if not isinstance(v, str):
                raise StoryError(f"{k} must be text")
            v = v.strip()
            limit = TITLE_CHARS if k == "title" else TEXT_CHARS
            if len(v) > limit:
                raise StoryError(f"{k} is {len(v)} characters; at most {limit}")
            out[k] = v
    if "themes" in data:
        themes = data["themes"] or []
        if not isinstance(themes, list) or not all(isinstance(t, str) for t in themes):
            raise StoryError("themes must be a list of text")
        themes = [t.strip().lower().replace(" ", "-").replace("_", "-") for t in themes if t.strip()]
        bad = [t for t in themes if t not in THEMES]
        if bad:
            raise StoryError(f"Unknown theme(s) {', '.join(bad)}; themes may be: {', '.join(THEMES)}")
        out["themes"] = list(dict.fromkeys(themes))
    if "point_ids" in data:
        ids = data["point_ids"] or []
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise StoryError("point_ids must be a list of point-bank ids")
        ids = [i.strip() for i in ids if i.strip()]
        bad = [i for i in ids if i not in known_points]
        if bad:
            raise StoryError(f"Not in the point bank: {', '.join(bad)} (ids are resume_bank.points[].id)")
        out["point_ids"] = list(dict.fromkeys(ids))
    return out


def upsert(db, data: dict) -> tuple:
    """Add a story (no id) or change only the given fields of one (id). Every other story, and any field this
    code does not know, is kept as it is; nothing is ever deleted. Returns (story, created). Commits."""
    persona = db.query(Persona).with_for_update().first()
    if persona is None:
        raise StoryError("No profile yet: fill in Persona in the dashboard")
    fields = _clean(data, set(bank_point_ids(_bank(persona))))
    stored = list(getattr(persona, "stories", None) or [])
    sid = data.get("id")
    sid = sid.strip() if isinstance(sid, str) else sid
    now = utcnow().isoformat()
    if sid:
        at = next((i for i, s in enumerate(stored) if isinstance(s, dict) and s.get("id") == sid), None)
        if at is None:
            raise StoryError(f"No story {sid}; leave story_id out to add a new one")
        if "title" in fields and not fields["title"]:
            raise StoryError("title cannot be blank")
        story = {**stored[at], **fields, "updated_at": now}
        stored[at] = story
        created = False
    else:
        if not fields.get("title"):
            raise StoryError("title is required for a new story")
        story = {"id": "st-" + uuid.uuid4().hex[:8], "title": fields["title"],
                 **{k: fields.get(k, "") for k in STAR + ("learning",)},
                 "point_ids": fields.get("point_ids", []), "themes": fields.get("themes", []), "updated_at": now}
        stored.append(story)
        created = True
    persona.stories = stored
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(persona, "stories")
    db.commit()
    return story, created


# ── reads ────────────────────────────────────────────────────────────────────

def gaps(persona) -> dict:
    """Themes with no complete story, themes only a draft covers, and bank points that no story links."""
    rows = stories_of(persona)
    done = {t for s in rows if complete(s) for t in s.get("themes") or []}
    drafted = {t for s in rows if not complete(s) for t in s.get("themes") or []}
    linked = {i for s in rows for i in s.get("point_ids") or []}
    points = [{"id": p["id"], "entry": p.get("entry")} for p in _bank(persona).get("points") or []
              if isinstance(p, dict) and p.get("id") and p["id"] not in linked]
    return {"stories": len(rows), "complete": sum(1 for s in rows if complete(s)),
            "themes_without_story": [t for t in THEMES if t not in done],
            "themes_draft_only": [t for t in THEMES if t in drafted and t not in done],
            "points_without_story": points, "themes": list(THEMES)}


def missing_theme_count(db) -> int:
    return len(gaps(_persona(db))["themes_without_story"])


def jd_themes(text: str) -> list:
    """The themes a posting hints at."""
    low = " ".join((text or "").lower().split())
    return [theme for theme, cues in _CUES.items()
            if any(re.search(r"(?<![a-z])" + re.escape(c), low) for c in cues)]


def used_point_ids(resume_json: Optional[dict], bank: Optional[dict]) -> list:
    """The bank points a résumé shows: the ids a pick-tailored copy recorded (json_data['_tailor_report']['used'],
    wording ids mapped to their points), then every bullet whose text is a bank wording. [] when none match."""
    from backend.analyzer.pick_tailor import _norm, wording_index
    data = resume_json if isinstance(resume_json, dict) else {}
    idx = wording_index(bank or {})
    used = ((data.get("_tailor_report") or {}).get("used") or {})
    wids = list(used.get("bullet_ids") or []) + list(used.get("project_ids") or []) + list(used.get("added") or [])
    out = []
    for w in wids:
        pid = idx[w][0].get("id") if isinstance(w, str) and w in idx else None
        if pid and pid not in out:
            out.append(pid)
    by_text = {_norm(w["text"]): p["id"] for (p, w) in idx.values()}
    for sec in ("experience", "projects"):
        for e in data.get(sec) or []:
            for b in (e.get("bullets") or []) if isinstance(e, dict) else []:
                pid = by_text.get(_norm(b)) if isinstance(b, str) else None
                if pid and pid not in out:
                    out.append(pid)
    return out


def match(persona, jd: str = "", point_ids=(), n: int = 5, least: int = 3) -> list:
    """The stories that best fit an interview: 3 points for each bank point the sent résumé shows, 2 for each
    theme the posting hints at; then complete before draft, newest first. Up to n that score, topped up to
    'least' with the rest. Each comes in full with 'why' (the points and themes it matched)."""
    rows = stories_of(persona)
    want_t, want_p = set(jd_themes(jd)), set(point_ids or ())
    scored = []
    for s in rows:
        sp = [p for p in s.get("point_ids") or [] if p in want_p]
        st = [t for t in s.get("themes") or [] if t in want_t]
        scored.append((3 * len(sp) + 2 * len(st), complete(s), s.get("updated_at") or "", s, sp, st))
    scored.sort(key=lambda r: r[:3], reverse=True)
    picked = [r for r in scored if r[0] > 0][:n]
    for r in scored:
        if len(picked) >= min(least, n):
            break
        if not any(r[3] is p[3] for p in picked):
            picked.append(r)
    return [{**s, "complete": complete(s), "why": {"points": sp, "themes": st}} for _sc, _c, _u, s, sp, st in picked]


def prep_lines(persona, jd: str, point_ids=()) -> list:
    """The interview-prep section (markdown lines): the matched stories, then the themes with no story."""
    picked = match(persona, jd, point_ids)
    g = gaps(persona)
    lines = ["", "## My STAR stories (story bank)"]
    if not picked:
        lines.append("No STAR stories saved yet: draw behavioral answers only from the résumé and profile, "
                     "and list the stories I should write.")
    for s in picked:
        why = ", ".join([*s["why"]["points"], *s["why"]["themes"]])
        lines.append(f"### {s.get('title')}" + ("" if s["complete"] else " (draft, incomplete)")
                     + (f" — matches {why}" if why else ""))
        for k in STAR + ("learning",):
            if s.get(k):
                lines.append(f"- {k.capitalize()}: {' '.join(str(s[k]).split())}")
        if s.get("themes"):
            lines.append(f"- Themes: {', '.join(s['themes'])}")
    if g["themes_without_story"]:
        lines.append(f"- Themes with no story yet: {', '.join(g['themes_without_story'])}")
    return lines
