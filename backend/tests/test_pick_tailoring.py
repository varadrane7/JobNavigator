"""Pick-only tailoring: the model returns ids, code assembles the copy from stored text.

The core guarantee: every bullet and every summary sentence of a tailored résumé exists verbatim
in the persona's point bank or in the base résumé, whatever the model answers.
"""
import json

import pytest

from backend.tests.r4_support import client, _clear_running_state, _no_outbound  # noqa: F401
from backend.analyzer import pick_tailor as pt

BANK = {
    "points": [
        {"id": "fw-a", "section": "experience", "entry": "FieldWorker", "wordings": [
            {"id": "fw-a.a", "text": "Automated about 95% of intake with a GPT-5 pipeline.", "lanes": ["backend"], "keywords": []},
            {"id": "fw-a.b", "text": "Removed manual entry from 95% of intake with an LLM pipeline.", "lanes": ["fintech"], "keywords": []}]},
        {"id": "fw-b", "section": "experience", "entry": "FieldWorker", "wordings": [
            {"id": "fw-b.a", "text": "Raised retrieval accuracy from 72% to 93% with a RAG benchmark.", "lanes": ["backend"], "keywords": []}]},
        {"id": "k-a", "section": "experience", "entry": "Kotak Securities", "wordings": [
            {"id": "k-a.a", "text": "Raised peak capacity by 30% on trading APIs with token-based authentication.", "lanes": ["fintech"], "keywords": []}]},
        {"id": "k-b", "section": "experience", "entry": "Kotak Securities", "wordings": [
            {"id": "k-b.a", "text": "Cut p95 latency from 237 ms to 145 ms on production SQL.", "lanes": ["backend"], "keywords": []}]},
        {"id": "p-x", "section": "projects", "entry": "LazyCurl",
         "project": {"name": "LazyCurl", "description": "Go", "url": "https://github.com/x/lazycurl"}, "wordings": [
            {"id": "p-x.a", "text": "Terminal tool for load-testing APIs.", "lanes": ["backend"], "keywords": []}]},
    ],
    "summaries": [{"id": "sum-be", "lanes": ["backend"], "text": "Backend engineer with 3 years of experience. MS in Computer Science, NJIT."}],
    "skills_inventory": [
        {"name": "PostgreSQL", "group": "Data", "aliases": ["postgres"]},
        {"name": "Go", "group": "Languages", "aliases": ["golang"]},
        {"name": "SQL", "group": "Languages", "aliases": []},
        {"name": "REST APIs", "group": "Backend", "aliases": ["REST"]},
    ],
    "do_not_claim": ["Angular"],
}

BASE = {
    "header": {"name": "Varad Rane", "contact_items": []},
    "summary": "Software engineer with 3 years of experience. Built secure APIs.",
    "experience": [
        {"company": "FieldWorker", "title": "Software Engineer, AI", "date": "Feb 2026 - Present",
         "bullets": ["Automated about 95% of intake with a GPT-5 pipeline.", "A base-only FieldWorker bullet."]},
        {"company": "Kotak Securities", "title": "Software Engineer II", "date": "Jun 2022 - Aug 2024",
         "bullets": ["Cut p95 latency from 237 ms to 145 ms on production SQL.", "A base-only Kotak bullet."]},
    ],
    "projects": [{"name": "SplitSync", "description": "Next.js", "url": "https://bills.example", "bullets": ["Bill splitter."]}],
    "skills": {"Languages": "Python, SQL, Go", "Data": "PostgreSQL, SQL Server"},
}

JD = "We need Go and PostgreSQL experience, REST services, Kubernetes and Angular. Postgres at scale. Let's go."


def _all_text(tailored):
    bullets = [b for sec in ("experience", "projects") for e in tailored.get(sec) or [] for b in e.get("bullets") or []]
    return bullets, pt._sentences(tailored.get("summary"))


def _allowed(bank, base):
    bullets = {w["text"] for p in bank["points"] for w in p["wordings"]}
    bullets |= {b for sec in ("experience", "projects") for e in base.get(sec) or [] for b in e.get("bullets") or []}
    sents = {s for x in bank["summaries"] for s in pt._sentences(x["text"])} | set(pt._sentences(base["summary"]))
    return bullets, sents


@pytest.mark.parametrize("picks", [
    {"summary_id": "sum-be", "bullet_ids": ["k-a.a", "fw-b.a", "fw-a.b", "k-b.a"], "project_ids": ["p-x.a"]},
    # hostile: unknown ids, text instead of ids, two wordings of one point, too many bullets
    {"summary_id": "Invented summary text that must never appear.",
     "bullet_ids": ["Led a team of 40 engineers.", "fw-a.a", "fw-a.b", "fw-b.a", "k-a.a", "k-b.a", "zz.q"],
     "project_ids": ["Built a rocket.", "p-x.a", "fw-a.a"]},
    {},
])
def test_every_bullet_and_summary_sentence_is_verbatim_from_bank_or_base(picks):
    tailored, used = pt.assemble(BASE, BANK, picks, JD)
    ok_bullets, ok_sents = _allowed(BANK, BASE)
    bullets, sents = _all_text(tailored)
    assert bullets and sents
    assert set(bullets) <= ok_bullets
    assert set(sents) <= ok_sents
    assert pt.verify_pick_only(tailored, BANK, BASE) == []
    # FieldWorker (floor 4) and Kotak (floor 4) take everything this small bank and base offer: 3 each
    assert [len(e["bullets"]) for e in tailored["experience"]] == [3, 3]
    assert not {"fw-a.a", "fw-a.b"} <= set(used["bullet_ids"])


def test_picks_are_ordered_and_grouped_by_role():
    tailored, used = pt.assemble(BASE, BANK, {"summary_id": "sum-be", "bullet_ids": ["k-a.a", "fw-b.a", "fw-a.b"],
                                              "project_ids": ["p-x.a"]}, JD)
    fw, kotak = tailored["experience"]
    assert fw["bullets"] == [BANK["points"][1]["wordings"][0]["text"], BANK["points"][0]["wordings"][1]["text"],
                             "A base-only FieldWorker bullet."]
    assert kotak["bullets"][0].startswith("Raised peak capacity")
    assert tailored["summary"] == BANK["summaries"][0]["text"]
    assert tailored["projects"][0]["name"] == "LazyCurl" and tailored["projects"][0]["url"].endswith("lazycurl")
    assert len(tailored["projects"]) == 1


def test_core_skills_come_only_from_the_inventory_in_jd_order():
    tailored, _ = pt.assemble(BASE, BANK, {}, JD)
    assert list(tailored["skills"])[0] == "Core skills"
    assert tailored["skills"]["Core skills"] == "Go, PostgreSQL, REST APIs"     # 'go' at the end is not Go
    assert "Kubernetes" not in json.dumps(tailored)
    assert tailored["skills"]["Languages"] == "Python, SQL"                      # repeats removed
    bad = dict(tailored, skills={"Core skills": "Go, Kubernetes"})
    assert pt.core_skills_display("We need GCP and relational databases, plus REST.", {"skills_inventory": [
        {"name": "Google Cloud", "aliases": ["GCP"]}, {"name": "Relational databases", "aliases": ["relational databases"]},
        {"name": "REST APIs", "aliases": ["REST"]}]}) == ["GCP", "Relational databases", "REST APIs"]
    assert pt.core_skills_display("Healthcare work, write tests.", {"skills_inventory": [
        {"name": "Healthcare", "aliases": [], "core": False},
        {"name": "Unit testing", "aliases": ["tests"]}]}) == ["Unit testing"]
    assert pt.verify_pick_only(dict(tailored, skills={"Core skills": "Go, postgres"}), {**BANK, "skills_inventory": [
        *BANK["skills_inventory"], {"name": "PostgreSQL", "aliases": ["postgres"]}]}, BASE) == []
    assert pt.verify_pick_only(bad, BANK, BASE) == [{"where": "Core skills", "text": "Kubernetes"}]


def test_coverage_report_splits_covered_known_and_unknown_terms():
    tailored, _ = pt.assemble(BASE, BANK, {"bullet_ids": ["fw-a.a"]}, JD)
    tailored["skills"] = {"Languages": "Python"}          # drop Core skills to leave known terms missing
    rep = pt.coverage_report(JD, [{"term": "Go", "must_have": True}, "Kubernetes", "Angular", "Postgres", "SQL"],
                             tailored, BANK)
    covered = {t["term"] for t in rep["covered"]}
    have = {t["term"] for t in rep["missing_have"]}
    lack = {t["term"]: t for t in rep["missing_not_have"]}
    assert "SQL" in covered
    assert {"Go", "Postgres"} <= have
    assert set(lack) == {"Kubernetes", "Angular"} and "doubtful" in lack["Angular"]["note"]


def test_ai_tone_flags():
    flags = pt.ai_tone_flags({"summary": "Results-driven engineer who leverages AI.",
                              "experience": [{"company": "X", "bullets": ["Built a thing — fast.", "Built another."]}]})
    issues = " ".join(f["issue"] for f in flags)
    assert "results-driven" in issues.lower() and "leverages" in issues and "—" in issues and "opens with 'built'" in issues


def test_prompt_order_is_rules_then_bank_then_base_then_jd():
    system, prefix, prompt = pt.build_prompt(BANK, "Backend", BASE, "SWE", "Acme", JD)
    assert system == pt.SYSTEM_RULES                                  # static: identical for every job
    assert prefix.index("POINT BANK") < prefix.index("BASE RESUME")
    assert JD not in prefix and prompt.startswith("## JOB DESCRIPTION") and prompt.rstrip().endswith("Return the JSON object now.")
    assert "[fw-a.a]" in prefix and "[fw-a.a] Automated" in prefix.split("BASE RESUME")[1]
    again = pt.build_prompt(BANK, "Backend", BASE, "Other", "Other Co", "other JD")
    assert again[0] == system and again[1] == prefix                  # cacheable prefix


def test_trim_one_never_empties_a_role():
    data = {"experience": [{"bullets": ["a", "b", "c"]}, {"bullets": ["x"]}]}
    assert pt.trim_one(data) and data["experience"][0]["bullets"] == ["a", "b"]
    assert pt.trim_one(data) and pt.trim_one(data) is False and data["experience"][1]["bullets"] == ["x"]


def test_route_builds_the_copy_from_stored_text_only(client, test_db, monkeypatch):
    from backend.models.db import Job, Resume, Persona
    import backend.analyzer.llm_client as llm
    import backend.api.routes_resumes as rr

    test_db.add(Persona(resume_bank=BANK))
    job = Job(external_id="pt1", content_hash="pt1c", company="Acme", title="Backend Engineer", description=JD)
    base = Resume(name="Backend", is_base=True, json_data=BASE, template="clean")
    test_db.add_all([job, base])
    test_db.commit()

    seen = {}

    async def fake_llm(prompt, system, max_tokens=1500, cached_prefix=None):
        seen.update(prompt=prompt, system=system, prefix=cached_prefix)
        reply = {"summary_id": "sum-be", "bullet_ids": ["fw-b.a", "Wrote an invented bullet.", "k-a.a"],
                 "project_ids": ["p-x.a"], "jd_terms": [{"term": "Go", "must_have": True}, "Kubernetes"],
                 "summary": "The model tried to write a summary."}
        return {"text": "Sure:\n" + json.dumps(reply), "provider": "fake", "model": "m"}

    async def one_page(*a, **k):
        return 1

    monkeypatch.setattr(llm, "call_tailor_llm", fake_llm)
    monkeypatch.setattr(rr, "_html_page_count", one_page)

    async def fake_scores(job, jd, base_json, tailored):
        seen["scored"] = (base_json, json.loads(json.dumps(tailored)))
        return {"base": 70, "tailored": 74, "recommend": "tailored", "depth": "light"}
    monkeypatch.setattr(rr, "_score_base_and_tailored", fake_scores)
    r = client.post("/api/resumes/pick-tailor", json={"base_resume_id": str(base.id), "job_id": str(job.id)})
    assert r.status_code == 200, r.text
    out = r.json()
    data = out["json_data"]
    assert out["is_base"] is False and out["parent_id"] == str(base.id)
    ok_bullets, ok_sents = _allowed(BANK, BASE)
    bullets, sents = _all_text(data)
    assert set(bullets) <= ok_bullets and set(sents) <= ok_sents
    assert "invented" not in json.dumps({k: v for k, v in data.items() if k != "_tailor_report"}).lower()
    assert "The model tried" not in json.dumps(data)
    rep = out["report"]
    assert rep["not_from_bank"] == [] and "Wrote an invented bullet." in rep["used"]["dropped_ids"]
    assert {t["term"] for t in rep["coverage"]["missing_not_have"]} >= {"Kubernetes"}
    assert rep["scores"] == {"base": 70, "tailored": 74, "recommend": "tailored", "depth": "light"}
    assert seen["scored"][0] == BASE and "_tailor_report" not in seen["scored"][1]
    assert seen["system"] == pt.SYSTEM_RULES and JD in seen["prompt"] and JD not in seen["prefix"]
    assert Resume and test_db.query(Resume).filter(Resume.parent_id == base.id).count() == 1


def test_route_refuses_without_a_bank(client, test_db):
    from backend.models.db import Job, Resume
    job = Job(external_id="pt2", content_hash="pt2c", company="Acme", title="X", description="d")
    base = Resume(name="B", is_base=True, json_data=BASE)
    test_db.add_all([job, base])
    test_db.commit()
    r = client.post("/api/resumes/pick-tailor", json={"base_resume_id": str(base.id), "job_id": str(job.id)})
    assert r.status_code == 400 and "point bank" in r.json()["detail"]


def test_suggest_defaults_to_the_lane_base(client, test_db):
    from backend.models.db import Job, Resume
    job = Job(external_id="pt3", content_hash="pt3c", company="Citi", title=".NET Developer", description="trading")
    test_db.add(job)
    for n in ("General", "Full-stack & AI", "Fintech & Banks", "Backend"):
        test_db.add(Resume(name=n, is_base=True, json_data={}))
    test_db.commit()
    r = client.get("/api/resumes/pick-tailor/suggest", params={"job_id": str(job.id)})
    assert r.status_code == 200, r.text
    out = r.json()
    names = {b["id"]: b["name"] for b in out["bases"]}
    assert set(names.values()) == {"General", "Full-stack & AI", "Fintech & Banks", "Backend"}
    assert out["has_bank"] is False
    if out["lane"] is not None:        # the morning plan's lane() is present
        assert out["lane"] == "Fintech/Banks" and names[out["default_base_id"]] == "Fintech & Banks"


def _kotak_bank(n=7):
    pts = [{"id": f"k-{i}", "section": "experience", "entry": "Kotak Securities", "wordings": [
        {"id": f"k-{i}.a", "text": f"Kotak point {i} with Go." if i == 5 else f"Kotak point {i}.", "lanes": ["backend"], "keywords": []}]}
        for i in range(n)]
    return {**BANK, "points": BANK["points"] + pts}


def test_kotak_always_gets_at_least_four_bullets_and_jd_points_rank_first():
    bank = _kotak_bank()
    base = {**BASE, "experience": [BASE["experience"][0], {**BASE["experience"][1], "bullets": ["Kotak point 0."]}]}
    tailored, used = pt.assemble(base, bank, {"bullet_ids": ["k-1.a"]}, JD, lane="backend")
    kotak = tailored["experience"][1]["bullets"]
    assert len(kotak) == 4
    assert kotak[:2] == ["Kotak point 1.", "Kotak point 0."]          # model pick, then the base
    assert "Kotak point 5 with Go." in kotak                          # names a JD skill: ranked before plain points


def test_guard_keeps_base_bullets_that_name_jd_terms():
    bank = _kotak_bank()
    jd_bullet = "Cut p95 latency from 237 ms to 145 ms on production SQL."   # base bullet naming SQL
    tailored, used = pt.assemble(BASE, bank, {"bullet_ids": ["k-0.a", "k-1.a", "k-2.a", "k-3.a", "k-4.a", "k-6.a"]},
                                 "We use SQL and Go.")
    kotak = tailored["experience"][1]["bullets"]
    assert jd_bullet in kotak and len(kotak) <= 6
    assert "Kotak point 6." not in kotak                              # lowest-ranked pick made room


def test_fill_page_adds_until_the_page_is_full_and_never_overflows():
    import asyncio
    bank = _kotak_bank()
    tailored, _ = pt.assemble(BASE, bank, {}, JD)
    start = sum(len(e["bullets"]) for e in tailored["experience"])

    async def pages(d):                      # a page holds 10 bullets + projects
        return 1 if sum(len(e["bullets"]) for e in d["experience"]) + len(d.get("projects") or []) <= 10 else 2

    cands = pt.fill_candidates(tailored, bank, {}, JD)
    out = asyncio.run(pt.fill_page(tailored, cands, pages))
    total = sum(len(e["bullets"]) for e in tailored["experience"]) + len(tailored["projects"])
    assert out["pages"] == 1 and total == 10 and out["added"] and start < 10
    assert len(tailored["experience"][1]["bullets"]) <= 6
    assert pt.verify_pick_only(tailored, bank, BASE) == []


def test_fill_page_swaps_in_shorter_wordings_when_the_floors_still_overflow():
    import asyncio
    bank = {**BANK, "points": BANK["points"] + [
        {"id": "k-long", "section": "experience", "entry": "Kotak Securities", "wordings": [
            {"id": "k-long.a", "text": "A very long Kotak bullet " + "x" * 200, "lanes": [], "keywords": []},
            {"id": "k-long.s", "text": "Short Kotak bullet.", "lanes": [], "keywords": []}]}]}
    data = {"experience": [{"company": "Kotak Securities", "bullets": ["A very long Kotak bullet " + "x" * 200]}],
            "projects": []}

    async def pages(d):
        return 2 if any(len(b) > 100 for e in d["experience"] for b in e["bullets"]) else 1

    out = asyncio.run(pt.fill_page(data, [], pages, bank=bank))
    assert out["pages"] == 1 and out["shortened"] == 1 and data["experience"][0]["bullets"] == ["Short Kotak bullet."]


@pytest.mark.asyncio
async def test_comparison_does_not_wait_for_bulk_scoring(test_db, monkeypatch):
    """A "Score N unscored" run holds every scoring slot for minutes; the tailoring request is open meanwhile."""
    import asyncio
    from types import SimpleNamespace
    import backend.job_monitor as jm
    from backend.analyzer import cv_scorer
    from backend.api import routes_resumes as rr

    async def fake_inner(*a, **kw):
        return {"scores": {"Base": 60, "Tailored": 70}}
    monkeypatch.setattr(cv_scorer, "_score_job_inner", fake_inner)
    jm.reset_limiter()
    gate, release = jm.get_limiter("scoring"), asyncio.Event()

    async def hold():
        async with gate:
            await release.wait()
    holders = [asyncio.create_task(hold()) for _ in range(gate.value)]
    await asyncio.sleep(0)
    try:
        out = await asyncio.wait_for(rr._score_base_and_tailored(
            SimpleNamespace(id=None, company="Acme", title="Dev"), JD, BASE, BASE), timeout=2)
    finally:
        release.set()
        await asyncio.gather(*holders)
        jm.reset_limiter()
    assert out["tailored"] == 70 and out["recommend"] == "tailored"
