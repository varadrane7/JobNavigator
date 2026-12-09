"""Pick-only résumé tailoring.

The model never writes résumé text. It reads the persona's point bank (approved wordings, each
with an id), the base résumé and the job description, and answers with ids only: which bullet
wordings to use, in what order, and which summary variant. Code then assembles the tailored
résumé from the stored text, builds a "Core skills" line from the JD terms that are in the
skills inventory, and writes a keyword coverage report and AI-tone flags for the person to read.

The prompt keeps a fixed order so a provider's prefix cache can reuse it across jobs: static
rules (system), then the persona bank, then the base résumé, and the JD last.

`verify_pick_only` is the guard: every bullet and summary sentence of a tailored résumé must
exist verbatim in the bank or the base résumé.
"""
import copy
import json
import re

# ── Static rules (the system prompt; never changes between jobs) ──────────────
SYSTEM_RULES = """You select résumé content for one job. You never write résumé text.

You get: a POINT BANK of approved bullet wordings (each line starts with an id in square
brackets), SUMMARY variants (ids too), a BASE RESUME (its current bullets, with their bank ids
where they have one), and last a JOB DESCRIPTION.

Answer with one JSON object and nothing else:
{
  "summary_id": "<one summary id from the bank>",
  "bullet_ids": ["<experience wording id>", ...],
  "project_ids": ["<project wording id>", ...],
  "jd_terms": [{"term": "<skill, tool or domain exactly as the JD writes it>", "must_have": true}]
}

Rules:
1. Use only ids that appear in the bank. Never invent an id, never edit or merge text.
2. At most one wording per point (ids share a point when they differ only after the dot,
   e.g. k-auth.a and k-auth.b). Pick the wording whose words and tools best match the JD.
3. bullet_ids: order by how strongly each one proves what the JD's responsibilities and
   must-haves ask for, most relevant first. Choose about as many per role as the base résumé
   has; the code trims to fit one page.
4. project_ids: the projects that best support this JD, most relevant first, about as many as
   the base résumé has.
5. summary_id: the variant that fits this role family best.
6. jd_terms: up to 25 concrete skills, tools, platforms and domain words the JD asks for,
   must-haves first, copied exactly as the JD spells them. Include terms the candidate may lack.
7. No commentary, no markdown fences."""

LANES = ("fullstack_ai", "fintech", "backend")

# Words and habits that make a résumé read as machine-written. Flagged, never auto-fixed.
AI_TONE_PATTERNS = [
    r"\bleverag\w*", r"\bspearhead\w*", r"\butiliz\w*", r"\bseamless\w*", r"\brobust\b",
    r"\bcutting[- ]edge\b", r"\bstate[- ]of[- ]the[- ]art\b", r"\bpassionate\b", r"\bdynamic\b",
    r"\bdelv\w*", r"\bsynerg\w*", r"\bresults[- ]driven\b", r"\bproven track record\b",
    r"\binnovative\b", r"\bharness\w*", r"\bempower\w*", r"\bmeticulous\w*", r"\btapestry\b",
    r"\bpivotal\b", r"\bgame[- ]chang\w*", r"\bworld[- ]class\b", r"\bin today's\b",
    r"\bfast[- ]paced\b", r"\bdetail[- ]oriented\b", r"\bself[- ]starter\b", r"\bpremium\b",
    r"\bnext[- ]generation\b", r"\btransformative\b", r"\belevat\w*", r"\bshowcas\w*",
    r"—",
]
_AI_TONE_RE = [(p, re.compile(p, re.I)) for p in AI_TONE_PATTERNS]
LONG_BULLET_CHARS = 230          # about two lines at 11pt on US Letter

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(])")


# ── Bank access ──────────────────────────────────────────────────────────────

def wording_index(bank: dict) -> dict:
    """{wording id: (point, wording)} over every point in the bank."""
    out = {}
    for p in (bank or {}).get("points") or []:
        for w in p.get("wordings") or []:
            if w.get("id") and w.get("text"):
                out[w["id"]] = (p, w)
    return out


def summary_index(bank: dict) -> dict:
    return {s["id"]: s for s in (bank or {}).get("summaries") or [] if s.get("id") and s.get("text")}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _entry_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# ── Term matching (skills inventory against JD / résumé text) ────────────────

def _term_re(term: str):
    """A whole-word pattern for a skill term; terms of 4 characters or fewer match case-sensitively
    so 'Go', 'SQL' or 'REST' do not fire on ordinary English words."""
    t = term.strip()
    flags = 0 if len(t) <= 4 else re.I
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9+#])", flags)


def _forms(item: dict) -> list:
    return [item["name"], *(item.get("aliases") or [])]


def find_inventory_terms(text: str, inventory: list) -> list:
    """Inventory items named in `text`, ordered by first appearance: [{name, group, at, matched}]."""
    hits = []
    for item in inventory or []:
        best = None
        for form in _forms(item):
            m = _term_re(form).search(text or "")
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), m.group(0))
        if best:
            hits.append({"name": item["name"], "group": item.get("group", ""), "at": best[0], "matched": best[1]})
    hits.sort(key=lambda h: h["at"])
    return hits


def inventory_item_for(term: str, inventory: list):
    """The inventory item a JD term names (exact form, or a form found inside the term), else None."""
    nt = _norm(term)
    for item in inventory or []:
        if any(_norm(f) == nt for f in _forms(item)):
            return item
    for item in inventory or []:
        if any(_term_re(f).search(term or "") for f in _forms(item)):
            return item
    return None


# ── Prompt (fixed order: rules → bank → base résumé → JD) ────────────────────

def bank_block(bank: dict) -> str:
    lines = ["## POINT BANK (approved wordings; pick ids only)"]
    for p in (bank or {}).get("points") or []:
        where = p.get("entry") or ""
        lines.append(f"### {p.get('section', 'experience')}: {where} / point {p.get('id')}")
        for w in p.get("wordings") or []:
            lines.append(f"[{w['id']}] (lanes: {', '.join(w.get('lanes') or [])}; "
                         f"keywords: {', '.join(w.get('keywords') or [])}) {w['text']}")
    lines.append("")
    lines.append("## SUMMARY VARIANTS")
    for s in (bank or {}).get("summaries") or []:
        lines.append(f"[{s['id']}] (lanes: {', '.join(s.get('lanes') or [])}) {s['text']}")
    return "\n".join(lines)


def base_block(base_name: str, base_json: dict, bank: dict) -> str:
    by_text = {_norm(w["text"]): wid for wid, (_p, w) in wording_index(bank).items()}
    lines = [f"## BASE RESUME: {base_name}"]
    for e in (base_json or {}).get("experience") or []:
        lines.append(f"### {e.get('title', '')}, {e.get('company', '')} ({e.get('date', '')})")
        for b in e.get("bullets") or []:
            lines.append(f"- [{by_text.get(_norm(b), 'not in bank')}] {b}")
    for pr in (base_json or {}).get("projects") or []:
        lines.append(f"### project: {pr.get('name', '')}")
        for b in pr.get("bullets") or []:
            lines.append(f"- [{by_text.get(_norm(b), 'not in bank')}] {b}")
    return "\n".join(lines)


def build_prompt(bank: dict, base_name: str, base_json: dict, job_title: str, company: str, jd: str):
    """(system, cached_prefix, prompt): static rules, then bank + base résumé, then the JD last."""
    prefix = bank_block(bank) + "\n\n" + base_block(base_name, base_json, bank)
    prompt = (f"## JOB DESCRIPTION\nTitle: {job_title or ''}\nCompany: {company or ''}\n\n"
              f"{(jd or '')[:14000]}\n\nReturn the JSON object now.")
    return SYSTEM_RULES, prefix, prompt


# ── Assembly (code only; text comes from the bank or the base résumé) ────────

def _split_top(value: str) -> list:
    """Split a skills line on commas that are not inside parentheses."""
    out, depth, cur = [], 0, ""
    for ch in str(value or ""):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


CORE_SKILLS_LIMIT = 16


def _line_items(bank: dict) -> list:
    """Inventory items that may go on the Core skills line: not the domain and practice words
    (core: false, e.g. Healthcare, Backend development), which count for coverage through bullets."""
    return [i for i in (bank or {}).get("skills_inventory") or [] if i.get("core", True)]


def core_skills(jd: str, bank: dict, limit: int = CORE_SKILLS_LIMIT) -> list:
    """Canonical inventory names the JD mentions, in JD order (deterministic; no model)."""
    return [h["name"] for h in find_inventory_terms(jd, (bank or {}).get("skills_inventory") or [])][:limit]


def core_skills_display(jd: str, bank: dict, limit: int = CORE_SKILLS_LIMIT) -> list:
    """The Core skills line as the JD spells each skill ("GCP", "relational databases"), so a
    recruiter's literal search finds it; the inventory name when it already contains the JD's form or
    that form is 2 characters or less.
    Same skills and order as core_skills()."""
    out = []
    for h in find_inventory_terms(jd, _line_items(bank))[:limit]:
        m = h["matched"]
        # the name when it already holds the JD's form ("REST" in "REST APIs"), or the form is a plain
        # lowercase word ("tests", "database") that reads badly in a skills line
        plain = m.islower() and " " not in m
        form = h["name"] if len(m) <= 2 or plain or _term_re(m).search(h["name"]) else m
        out.append(form[:1].upper() + form[1:] if form[:1].islower() else form)
    return out


# Bullets per role (min, max). Kotak is the longest role and always carries at least 4.
ROLE_QUOTAS = {"fieldworker": (4, 5), "kotaksecurities": (4, 6), "newjerseyinstituteoftechnology": (1, 1)}


def role_quota(entry: dict) -> tuple[int, int]:
    q = ROLE_QUOTAS.get(_entry_key(entry.get("company")))
    if q:
        return q
    n = max(1, len(entry.get("bullets") or []))
    return n, n


def jd_hits(text: str, bank: dict, jd_names: set, keywords=()) -> int:
    """How many of the JD's inventory skills a wording names (its text, plus its keywords if given)."""
    if not jd_names:
        return 0
    found = find_inventory_terms(" ".join([text or "", *keywords]), (bank or {}).get("skills_inventory") or [])
    return len({h["name"] for h in found} & jd_names)


def _best_wording(point: dict, bank: dict, jd_names: set, lane: str | None):
    """The wording of a point that names the most JD skills; ties go to the lane's, then the shortest."""
    ws = point.get("wordings") or []
    if not ws:
        return None
    return max(ws, key=lambda w: (jd_hits(w["text"], bank, jd_names), bool(lane and lane in (w.get("lanes") or [])),
                                  -len(w["text"])))


def ranked_points(bank: dict, entry: str, jd_names: set, lane: str | None, exclude=()) -> list:
    """(point, wording) for one role or project, best first: JD skills named (text and keywords),
    then lane fit, then bank order."""
    out = []
    for order, p in enumerate((bank or {}).get("points") or []):
        if _entry_key(p.get("entry")) != _entry_key(entry) or p["id"] in exclude:
            continue
        w = _best_wording(p, bank, jd_names, lane)
        if not w:
            continue
        rel = max(jd_hits(x["text"], bank, jd_names, x.get("keywords") or ()) for x in p["wordings"])
        lane_fit = any(lane in (x.get("lanes") or []) for x in p["wordings"]) if lane else False
        out.append((-rel, not lane_fit, order, p, w))
    out.sort(key=lambda t: t[:3])
    return [(p, w) for *_k, p, w in out]


def fill_candidates(tailored: dict, bank: dict, picks: dict, jd: str, lane: str | None = None) -> list:
    """What can still go on the page, best first: ("exp", company, text, id) and ("proj", project head
    with one bullet, id). The model's leftover picks come first, then the bank by JD relevance, lane
    and bank order; each role stays within its quota and each point appears once."""
    idx = wording_index(bank)
    jd_names = set(core_skills(jd, bank, limit=999)) if jd else set()
    by_text = {_norm(w["text"]): p["id"] for (p, w) in idx.values()}
    used_points = {by_text.get(_norm(b)) for sec in ("experience", "projects")
                   for e in tailored.get(sec) or [] for b in e.get("bullets") or []} - {None}
    cands, seen = [], set(used_points)
    exp = {_entry_key(e.get("company")): e for e in tailored.get("experience") or []}
    for wid in (picks or {}).get("bullet_ids") or []:
        hit = idx.get(wid)
        if hit and hit[0].get("section") == "experience" and hit[0]["id"] not in seen \
                and _entry_key(hit[0].get("entry")) in exp:
            cands.append(("exp", exp[_entry_key(hit[0]["entry"])]["company"], hit[1]["text"], wid))
            seen.add(hit[0]["id"])
    ranked = []
    for e in exp.values():
        for rank, (p, w) in enumerate(ranked_points(bank, e.get("company"), jd_names, lane, exclude=seen)):
            rel = max(jd_hits(x["text"], bank, jd_names, x.get("keywords") or ()) for x in p["wordings"])
            ranked.append((-rel, rank, ("exp", e["company"], w["text"], w["id"])))
    ranked.sort(key=lambda t: t[:2])
    cands += [c for *_k, c in ranked]
    have_proj = {_entry_key(p.get("name")) for p in tailored.get("projects") or []}
    for order, p in enumerate((bank or {}).get("points") or []):
        if p.get("section") != "projects" or _entry_key(p.get("entry")) in have_proj:
            continue
        w = _best_wording(p, bank, jd_names, lane)
        if w and (not lane or lane in (w.get("lanes") or [])):
            cands.append(("proj", dict(p.get("project") or {"name": p["entry"]}, bullets=[w["text"]]), w["id"]))
    return cands


def _apply(tailored: dict, cand) -> bool:
    if cand[0] == "exp":
        e = next((x for x in tailored.get("experience") or [] if x.get("company") == cand[1]), None)
        if e is None or len(e.get("bullets") or []) >= role_quota(e)[1]:
            return False
        e["bullets"] = [*(e.get("bullets") or []), cand[2]]
        return True
    tailored["projects"] = [*(tailored.get("projects") or []), copy.deepcopy(cand[1])]
    return True


def _undo(tailored: dict, cand) -> None:
    if cand[0] == "exp":
        e = next(x for x in tailored["experience"] if x.get("company") == cand[1])
        e["bullets"] = e["bullets"][:-1]
    else:
        tailored["projects"] = tailored["projects"][:-1]


def shorten_one(tailored: dict, bank: dict) -> bool:
    """Swap the longest bullet that has a shorter wording of the same point for that wording.
    False when no bullet can get shorter."""
    idx = wording_index(bank)
    by_text = {_norm(w["text"]): p for (p, w) in idx.values()}
    best = None
    for sec in ("experience", "projects"):
        for e in tailored.get(sec) or []:
            for i, b in enumerate(e.get("bullets") or []):
                p = by_text.get(_norm(b))
                if not p:
                    continue
                short = min(p["wordings"], key=lambda w: len(w["text"]))
                if len(short["text"]) < len(b) and (best is None or len(b) > best[0]):
                    best = (len(b), e, i, short["text"])
    if best is None:
        return False
    _n, e, i, text = best
    e["bullets"][i] = text
    return True


async def fill_page(tailored: dict, candidates: list, page_count, pages: int = 1, bank: dict | None = None) -> dict:
    """Fill to exactly `pages`: while it overflows, trim (never under a role's floor), then swap long
    wordings for shorter ones of the same point; then add the candidates one at a time, keeping each
    only if it still fits. `page_count` is an async callable json_data -> pages.
    Returns {"added": [ids], "trimmed": n, "shortened": n, "pages": n}."""
    added, trimmed, shortened = [], 0, 0
    n = await page_count(tailored)
    while n > pages and trim_one(tailored):
        trimmed += 1
        n = await page_count(tailored)
    while n > pages and bank and shorten_one(tailored, bank):
        shortened += 1
        n = await page_count(tailored)
    if n > pages:
        return {"added": added, "trimmed": trimmed, "shortened": shortened, "pages": n}
    for cand in candidates:
        if not _apply(tailored, cand):
            continue
        if await page_count(tailored) > pages:
            _undo(tailored, cand)
        else:
            added.append(cand[-1])
    return {"added": added, "trimmed": trimmed, "shortened": shortened, "pages": await page_count(tailored)}


def assemble(base_json: dict, bank: dict, picks: dict, jd: str, lane: str | None = None) -> tuple[dict, dict]:
    """The tailored json_data and a record of what was used. Unknown ids are dropped. Each role gets
    its quota (ROLE_QUOTAS; other roles keep the base's count): the model's picks in its order, every
    base bullet that names JD skills (unless a wording of the same point naming as many is picked),
    then base bullets and the bank's best points up to the floor."""
    out = copy.deepcopy(base_json or {})
    idx = wording_index(bank)
    sums = summary_index(bank)
    used = {"summary_id": None, "bullet_ids": [], "project_ids": [], "dropped_ids": [], "filled_from_base": 0}

    sid = (picks or {}).get("summary_id")
    if sid in sums:
        out["summary"] = sums[sid]["text"]
        used["summary_id"] = sid
    elif sid:
        used["dropped_ids"].append(sid)

    by_text = {_norm(w["text"]): (p, w) for (p, w) in idx.values()}

    # experience: the model's picks per role, the JD guard, then the role quotas
    jd_names = set(core_skills(jd, bank, limit=999)) if jd else set()
    picked = {}
    seen_points = set()
    for wid in (picks or {}).get("bullet_ids") or []:
        hit = idx.get(wid)
        if not hit or hit[0].get("section") != "experience" or hit[0]["id"] in seen_points:
            used["dropped_ids"].append(wid)
            continue
        seen_points.add(hit[0]["id"])
        picked.setdefault(_entry_key(hit[0].get("entry")), []).append(hit)
    used["guard_kept"] = []
    for e in out.get("experience") or []:
        key = _entry_key(e.get("company"))
        base_bullets = list(e.get("bullets") or [])
        lo, hi = role_quota(e)
        # rows: [point id or None, text, wording id or None, guarded]
        rows = [[p["id"], w["text"], w["id"], False] for (p, w) in picked.get(key, [])]
        # Guard: a base bullet that names JD terms stays, unless a wording of the same point that names
        # at least as many JD terms is already in.
        for b in base_bullets:
            hits_b = jd_hits(b, bank, jd_names)
            if not hits_b:
                continue
            hit = by_text.get(_norm(b))
            pid = hit[0]["id"] if hit else None
            same = next((r for r in rows if pid and r[0] == pid), None)
            if same is not None:
                if jd_hits(same[1], bank, jd_names) < hits_b:
                    same[1], same[2] = b, hit[1]["id"]
                    used["guard_kept"].append(same[2])
                same[3] = True
            elif not any(r[1] == b for r in rows):
                rows.append([pid, b, hit[1]["id"] if hit else None, True])
                used["guard_kept"].append(hit[1]["id"] if hit else b[:40])
        # over the cap: drop the lowest-ranked unguarded rows first
        while len(rows) > hi:
            drop = next((i for i in range(len(rows) - 1, -1, -1) if not rows[i][3]), len(rows) - 1)
            rows.pop(drop)
        # under the floor: base bullets first, then the bank's best points for this role
        have = {r[0] for r in rows if r[0]}
        for b in base_bullets:
            if len(rows) >= lo:
                break
            hit = by_text.get(_norm(b))
            if (hit and hit[0]["id"] in have) or any(r[1] == b for r in rows):
                continue
            rows.append([hit[0]["id"] if hit else None, b, hit[1]["id"] if hit else None, False])
            used["filled_from_base"] += 1
            if hit:
                have.add(hit[0]["id"])
        for p, w in ranked_points(bank, e.get("company"), jd_names, lane, exclude=have):
            if len(rows) >= lo:
                break
            rows.append([p["id"], w["text"], w["id"], False])
            have.add(p["id"])
            used["filled_from_bank"] = used.get("filled_from_bank", 0) + 1
        e["bullets"] = [r[1] for r in rows]
        used["bullet_ids"] += [r[2] for r in rows if r[2]]

    # projects
    base_projects = list(out.get("projects") or [])
    pcap = len(base_projects)
    if pcap:
        projects, names = [], set()
        for wid in (picks or {}).get("project_ids") or []:
            hit = idx.get(wid)
            if not hit or hit[0].get("section") != "projects":
                used["dropped_ids"].append(wid)
                continue
            p, w = hit
            name = (p.get("project") or {}).get("name") or p.get("entry")
            if _entry_key(name) in names or len(projects) >= pcap:
                continue
            base_match = next((bp for bp in base_projects if _entry_key(bp.get("name")) == _entry_key(name)), None)
            head = copy.deepcopy(base_match) if base_match else dict(p.get("project") or {"name": name})
            head["bullets"] = [w["text"]]
            projects.append(head)
            names.add(_entry_key(name))
            used["project_ids"].append(wid)
        for bp in base_projects:
            if len(projects) >= pcap:
                break
            if _entry_key(bp.get("name")) not in names:
                projects.append(copy.deepcopy(bp))
                names.add(_entry_key(bp.get("name")))
                used["filled_from_base"] += 1
        out["projects"] = projects

    # skills: a Core skills line from JD terms in the inventory, then the base groups minus repeats
    core = [h["name"] for h in find_inventory_terms(jd, _line_items(bank))][:CORE_SKILLS_LIMIT]
    if core and isinstance(out.get("skills"), dict):
        inv = {i["name"]: i for i in (bank or {}).get("skills_inventory") or []}
        core_forms = {_norm(f) for n in core for f in _forms(inv[n])}
        rest = {}
        for label, value in out["skills"].items():
            items = [x for x in _split_top(value) if _norm(x) not in core_forms]
            if items:
                rest[label] = ", ".join(items)
        out["skills"] = {"Core skills": ", ".join(core_skills_display(jd, bank)), **rest}
    used["core_skills"] = core
    return out, used


def trim_one(json_data: dict) -> bool:
    """Drop one bullet to save space: the last bullet of the role with the most bullets above its
    floor (ROLE_QUOTAS; never a role's only bullet), else the last project. False when nothing can go."""
    floor = lambda e: ROLE_QUOTAS.get(_entry_key(e.get("company")), (1, 0))[0]  # noqa: E731
    exp = [e for e in json_data.get("experience") or [] if len(e.get("bullets") or []) > max(1, floor(e))]
    if exp:
        e = max(exp, key=lambda x: len(x["bullets"]) - floor(x))
        e["bullets"] = e["bullets"][:-1]
        return True
    if len(json_data.get("projects") or []) > 1:
        json_data["projects"] = json_data["projects"][:-1]
        return True
    return False


# ── Reports ──────────────────────────────────────────────────────────────────

def resume_text(json_data: dict) -> str:
    parts = [str(json_data.get("summary") or "")]
    for e in json_data.get("experience") or []:
        parts += [str(e.get("title") or ""), str(e.get("description") or ""), *map(str, e.get("bullets") or [])]
    for p in json_data.get("projects") or []:
        parts += [str(p.get("name") or ""), str(p.get("description") or ""), *map(str, p.get("bullets") or [])]
    sk = json_data.get("skills")
    if isinstance(sk, dict):
        parts += [f"{k}: {v}" for k, v in sk.items()]
    for pub in json_data.get("publications") or []:
        parts += [str(pub.get("title") or ""), str(pub.get("description") or "")]
    return "\n".join(parts)


def coverage_report(jd: str, model_terms: list, tailored: dict, bank: dict) -> dict:
    """JD terms covered by the résumé, missing ones Varad has (in the inventory), and missing ones he
    does not have (or that are on his do-not-claim list)."""
    inventory = (bank or {}).get("skills_inventory") or []
    dnc = [str(x) for x in (bank or {}).get("do_not_claim") or []]
    text = resume_text(tailored)
    terms, seen = [], set()
    for t in model_terms or []:
        term = str((t.get("term") if isinstance(t, dict) else t) or "").strip()
        if term and _norm(term) not in seen:
            seen.add(_norm(term))
            terms.append({"term": term, "must_have": bool(t.get("must_have")) if isinstance(t, dict) else False})
    # the inventory scan catches JD terms the model left out
    for h in find_inventory_terms(jd, inventory):
        if _norm(h["matched"]) not in seen and not any(inventory_item_for(x["term"], inventory) and
                                                       inventory_item_for(x["term"], inventory)["name"] == h["name"]
                                                       for x in terms):
            seen.add(_norm(h["matched"]))
            terms.append({"term": h["matched"], "must_have": False})

    covered, missing_have, missing_not_have = [], [], []
    for t in terms:
        item = inventory_item_for(t["term"], inventory)
        forms = [t["term"], *(_forms(item) if item else [])]
        if any(_term_re(f).search(text) for f in forms):
            covered.append({**t, "skill": item["name"] if item else None})
        elif item:
            missing_have.append({**t, "skill": item["name"]})
        else:
            doubtful = next((d for d in dnc if _norm(d) == _norm(t["term"]) or _term_re(d).search(t["term"])), None)
            missing_not_have.append({**t, "note": "on LinkedIn but marked doubtful; do not claim" if doubtful else ""})
    total = len(terms) or 1
    return {"covered": covered, "missing_have": missing_have, "missing_not_have": missing_not_have,
            "coverage_pct": round(100 * len(covered) / total)}


def ai_tone_flags(json_data: dict) -> list:
    """Lines that read as machine-written: stock words, em dashes, long bullets, a repeated opening verb."""
    flags = []

    def check(where, s):
        for pat, rx in _AI_TONE_RE:
            m = rx.search(s or "")
            if m:
                flags.append({"where": where, "issue": f"AI-tone word: '{m.group(0)}'", "text": s})
    check("summary", str(json_data.get("summary") or ""))
    for e in json_data.get("experience") or []:
        firsts = {}
        for i, b in enumerate(e.get("bullets") or []):
            where = f"{e.get('company', '')} bullet {i + 1}"
            check(where, b)
            if len(b) > LONG_BULLET_CHARS:
                flags.append({"where": where, "issue": f"long bullet ({len(b)} chars)", "text": b})
            verb = (b.split() or [""])[0].lower()
            if verb in firsts:
                flags.append({"where": where, "issue": f"opens with '{verb}' like bullet {firsts[verb]}", "text": b})
            firsts.setdefault(verb, i + 1)
    for p in json_data.get("projects") or []:
        for b in p.get("bullets") or []:
            check(f"project {p.get('name', '')}", b)
    return flags


# ── The guard ────────────────────────────────────────────────────────────────

def _sentences(text: str) -> list:
    return [s.strip() for s in _SENT_SPLIT.split(str(text or "")) if s.strip()]


def verify_pick_only(tailored: dict, bank: dict, base_json: dict) -> list:
    """Every bullet and summary sentence that is not verbatim in the bank or base résumé, and every
    Core skills item that is not an inventory name or alias. Empty list = clean."""
    allowed_bullets = {w["text"] for (_p, w) in wording_index(bank).values()}
    for sec in ("experience", "projects"):
        for e in (base_json or {}).get(sec) or []:
            allowed_bullets.update(e.get("bullets") or [])
    allowed_sents = set()
    for s in summary_index(bank).values():
        allowed_sents.update(_sentences(s["text"]))
    allowed_sents.update(_sentences((base_json or {}).get("summary")))

    bad = []
    for sec in ("experience", "projects"):
        for e in (tailored or {}).get(sec) or []:
            for b in e.get("bullets") or []:
                if b not in allowed_bullets:
                    bad.append({"where": sec, "text": b})
    for s in _sentences((tailored or {}).get("summary")):
        if s not in allowed_sents:
            bad.append({"where": "summary", "text": s})
    names = {_norm(f) for i in (bank or {}).get("skills_inventory") or [] for f in _forms(i)}
    sk = (tailored or {}).get("skills")
    if isinstance(sk, dict) and "Core skills" in sk:
        for x in _split_top(sk["Core skills"]):
            if _norm(x) not in names:
                bad.append({"where": "Core skills", "text": x})
    return bad


def parse_picks(raw: str) -> dict:
    from backend.analyzer.model_json import require_model_json
    data = require_model_json(raw)
    if not isinstance(data, dict):
        raise ValueError("model reply is not an object")
    return {
        "summary_id": str(data.get("summary_id") or "") or None,
        "bullet_ids": [str(x) for x in data.get("bullet_ids") or [] if isinstance(x, (str, int))],
        "project_ids": [str(x) for x in data.get("project_ids") or [] if isinstance(x, (str, int))],
        "jd_terms": [x for x in data.get("jd_terms") or [] if isinstance(x, (dict, str))][:40],
    }


async def pick(bank: dict, base_name: str, base_json: dict, job_title: str, company: str, jd: str) -> tuple[dict, dict]:
    """Ask the tailoring model for ids; returns (picks, call info)."""
    from backend.analyzer.llm_client import call_tailor_llm
    system, prefix, prompt = build_prompt(bank, base_name, base_json, job_title, company, jd)
    res = await call_tailor_llm(prompt, system, max_tokens=1500, cached_prefix=prefix)
    picks = parse_picks(res.get("text") or "")
    return picks, {"provider": res.get("provider"), "model": res.get("model")}


def build_report(jd: str, picks: dict, used: dict, tailored: dict, bank: dict, base_json: dict, call: dict) -> dict:
    return {
        "picks": {k: picks.get(k) for k in ("summary_id", "bullet_ids", "project_ids")},
        "used": used,
        "coverage": coverage_report(jd, picks.get("jd_terms"), tailored, bank),
        "ai_tone_flags": ai_tone_flags(tailored),
        "not_from_bank": verify_pick_only(tailored, bank, base_json),
        "model": call,
    }


def report_markdown(report: dict, title: str = "") -> str:
    cov = report.get("coverage") or {}
    lines = [f"# Coverage report{': ' + title if title else ''}", "",
             f"Model: {(report.get('model') or {}).get('provider')} / {(report.get('model') or {}).get('model')}",
             f"Coverage: {cov.get('coverage_pct', 0)}% of JD terms", ""]
    for key, head in (("covered", "Covered"), ("missing_have", "Missing, Varad has it (could add)"),
                      ("missing_not_have", "Missing, Varad does not have it")):
        lines.append(f"## {head} ({len(cov.get(key) or [])})")
        for t in cov.get(key) or []:
            extra = f" -> {t['skill']}" if t.get("skill") and t["skill"] != t["term"] else ""
            note = f" ({t['note']})" if t.get("note") else ""
            lines.append(f"- {t['term']}{' [must-have]' if t.get('must_have') else ''}{extra}{note}")
        lines.append("")
    lines.append(f"## AI-tone flags ({len(report.get('ai_tone_flags') or [])})")
    for f in report.get("ai_tone_flags") or []:
        lines.append(f"- {f['where']}: {f['issue']}")
    lines.append("")
    lines.append(f"## Text not from the bank or base résumé ({len(report.get('not_from_bank') or [])})")
    for f in report.get("not_from_bank") or []:
        lines.append(f"- {f['where']}: {f['text']}")
    used = report.get("used") or {}
    lines += ["", "## Picks", f"- summary: {used.get('summary_id')}",
              f"- bullets: {', '.join(used.get('bullet_ids') or [])}",
              f"- projects: {', '.join(used.get('project_ids') or [])}",
              f"- dropped ids: {', '.join(used.get('dropped_ids') or []) or 'none'}",
              f"- filled from base: {used.get('filled_from_base', 0)}",
              f"- trimmed for one page: {used.get('trimmed', 0)}",
              f"- core skills: {', '.join(used.get('core_skills') or [])}"]
    return "\n".join(lines) + "\n"


def dumps(x) -> str:
    return json.dumps(x, indent=1, ensure_ascii=False)
