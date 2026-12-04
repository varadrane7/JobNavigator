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


def core_skills(jd: str, bank: dict, limit: int = 12) -> list:
    """Canonical inventory names the JD mentions, in JD order (deterministic; no model)."""
    return [h["name"] for h in find_inventory_terms(jd, (bank or {}).get("skills_inventory") or [])][:limit]


def assemble(base_json: dict, bank: dict, picks: dict, jd: str) -> tuple[dict, dict]:
    """The tailored json_data and a record of what was used. Unknown ids are dropped; each base
    role keeps as many bullets as the base résumé gives it, filled from the base where the picks
    run short."""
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

    # experience
    seen_points = set()
    per_entry = {}
    for wid in (picks or {}).get("bullet_ids") or []:
        hit = idx.get(wid)
        if not hit or hit[0].get("section") != "experience" or hit[0]["id"] in seen_points:
            used["dropped_ids"].append(wid)
            continue
        seen_points.add(hit[0]["id"])
        per_entry.setdefault(_entry_key(hit[0].get("entry")), []).append(hit)
    for e in out.get("experience") or []:
        base_bullets = list(e.get("bullets") or [])
        cap = max(1, len(base_bullets))
        chosen = per_entry.get(_entry_key(e.get("company")), [])[:cap]
        bullets = [w["text"] for (_p, w) in chosen]
        used["bullet_ids"] += [w["id"] for (_p, w) in chosen]
        points_here = {p["id"] for (p, _w) in chosen}
        for b in base_bullets:
            if len(bullets) >= cap:
                break
            hit = by_text.get(_norm(b))
            if hit and hit[0]["id"] in points_here:
                continue
            if b not in bullets:
                bullets.append(b)
                used["filled_from_base"] += 1
                if hit:
                    points_here.add(hit[0]["id"])
        e["bullets"] = bullets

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
    core = core_skills(jd, bank)
    if core and isinstance(out.get("skills"), dict):
        inv = {i["name"]: i for i in (bank or {}).get("skills_inventory") or []}
        core_forms = {_norm(f) for n in core for f in _forms(inv[n])}
        rest = {}
        for label, value in out["skills"].items():
            items = [x for x in _split_top(value) if _norm(x) not in core_forms]
            if items:
                rest[label] = ", ".join(items)
        out["skills"] = {"Core skills": ", ".join(core), **rest}
    used["core_skills"] = core
    return out, used


def trim_one(json_data: dict) -> bool:
    """Drop one bullet to save space: the last bullet of the role with the most bullets (never a
    role's only bullet). False when nothing can go."""
    exp = [e for e in json_data.get("experience") or [] if len(e.get("bullets") or []) > 1]
    if not exp:
        return False
    e = max(exp, key=lambda x: len(x["bullets"]))
    e["bullets"] = e["bullets"][:-1]
    return True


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
    Core skills item that is not an inventory name. Empty list = clean."""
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
    names = {i["name"] for i in (bank or {}).get("skills_inventory") or []}
    sk = (tailored or {}).get("skills")
    if isinstance(sk, dict) and "Core skills" in sk:
        for x in _split_top(sk["Core skills"]):
            if x not in names:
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
