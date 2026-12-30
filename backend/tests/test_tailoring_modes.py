"""The two ways to tailor live side by side, and no seeded prompt may tell a model to make facts up.

The AI rewrite (POST /resumes/tailor) words the résumé anew from the job description; pick-only
tailoring (analyzer/pick_tailor.py) picks stored wordings, its verbatim guarantee is proved in
test_pick_tailoring.py."""
import re

import pytest

from backend.api import routes_resumes as rr
from backend.models.db import Job, Resume, Setting
from backend.tests.r4_support import client, _clear_running_state, _no_outbound  # noqa: F401

from backend.seed import DEFAULT_SETTINGS

_INVENT_PERMISSION = re.compile(
    r"\bMAY invent\b|invent(ed)? (realistic|believable|plausible)|plausible star|possibly invented|speculative gap",
    re.I)


def test_the_rewrite_settings_are_seeded_and_survive_the_startup_cleanup(test_db):
    from backend.seed import REMOVED_SETTING_KEYS, cleanup_removed_settings
    keys = {"cv_tailor_prompt", "persona_tailor_prompt", "tailor_auto_quick_score",
            "cv_tailor_llm_provider", "cv_tailor_llm_model", "cv_tailor_llm_effort"}
    assert keys <= set(DEFAULT_SETTINGS) and not keys & REMOVED_SETTING_KEYS
    test_db.add_all([Setting(key="cv_tailor_prompt", value="mine"), Setting(key="searxng_url", value="x")])
    test_db.commit()
    cleanup_removed_settings(test_db)
    left = {r.key for r in test_db.query(Setting).all()}
    assert "cv_tailor_prompt" in left and "searxng_url" not in left


@pytest.mark.parametrize("key", ["cv_tailor_prompt", "persona_tailor_prompt"])
def test_the_rewrite_prompts_ask_for_stated_facts_only(key):
    prompt = DEFAULT_SETTINGS[key][0]
    assert "{resume_json}" in prompt and "{job_description}" in prompt
    assert "ONLY from facts the source below states" in prompt


def test_no_seeded_default_permits_invented_facts():
    bad = [k for k, v in DEFAULT_SETTINGS.items() if _INVENT_PERMISSION.search(str(v[0]))]
    assert bad == []


def test_both_tailors_are_there_and_pick_only_still_answers_with_ids():
    from backend.analyzer import pick_tailor
    paths = {r.path for r in rr.router.routes}
    assert {"/resumes/tailor", "/resumes/pick-tailor"} <= paths
    # the model is told to answer with ids only, never résumé text
    assert "You never write résumé text" in pick_tailor.SYSTEM_RULES


def test_an_old_tailored_resume_still_lists_and_opens(client, test_db):
    job = Job(external_id="t1", content_hash="t1c", company="Acme", title="PM", description="d")
    test_db.add(job)
    test_db.flush()
    base = Resume(name="Base", is_base=True, json_data={"summary": "s"})
    test_db.add(base)
    test_db.flush()
    old = Resume(name="Base -> Acme", is_base=False, parent_id=base.id, job_id=job.id,
                 json_data={"summary": "tailored then", "_tailor_context": {"job_description": "x"}})
    test_db.add(old)
    test_db.commit()
    listed = client.get("/api/resumes").json()
    assert str(old.id) in {r["id"] for r in listed}
    got = client.get(f"/api/resumes/{old.id}")
    assert got.status_code == 200 and got.json()["json_data"]["summary"] == "tailored then"
    assert got.json()["is_base"] is False
    assert client.get("/api/resumes/shelf").status_code == 200


def test_removed_settings_are_ignored_not_refused(client):
    r = client.patch("/api/settings", json={"searxng_url": "x"})
    assert r.status_code == 200 and r.json()["updated"] == []
    mixed = client.patch("/api/settings", json={"searxng_url": "x", "tailor_auto_quick_score": "full"})
    assert mixed.status_code == 200 and mixed.json()["updated"] == ["tailor_auto_quick_score"]
    assert client.patch("/api/settings", json={"totally_made_up_key": "1"}).status_code == 400


def test_cleanup_removes_a_removed_setting_for_every_account(test_db):
    from backend.models.db import Account
    from backend.seed import cleanup_removed_settings
    member = Account(name="M", role="member", color="#2e9e6b")
    test_db.add(member)
    test_db.commit()
    for aid in (None, member.id):
        test_db.add_all([Setting(key="searxng_url", value="old", account_id=aid),
                         Setting(key="invites_daily_cap", value="9", account_id=aid)])
    test_db.commit()
    cleanup_removed_settings(test_db)
    keys = [r.key for r in test_db.query(Setting).all()]
    assert "searxng_url" not in keys
    assert keys.count("invites_daily_cap") == 2


def test_persona_api_reports_the_drafts_flag_and_never_stores_it(client, test_db):
    from backend.accounts.settings import put_setting
    got = client.get("/api/persona").json()
    assert got["networking"]["outreach_drafts_enabled"] is True
    put_setting(test_db, "outreach_drafts_enabled", "false")
    test_db.commit()
    got = client.get("/api/persona").json()
    assert got["networking"]["outreach_drafts_enabled"] is False
    # a client echoing the block back: accepted, and the flag is not written into the persona JSON
    r = client.patch("/api/persona", json={"networking": {**got["networking"], "pitch": "p"}})
    assert r.status_code == 200
    from backend.models.db import Persona
    test_db.expire_all()
    stored = test_db.query(Persona).first().networking
    assert stored.get("pitch") == "p" and "outreach_drafts_enabled" not in stored
    assert r.json()["networking"]["outreach_drafts_enabled"] is False


# ── what the model may change ────────────────────────────────────────────────

ENTRY = {"company": "Acme, Inc.", "title": "Engineer", "date": "2021 - 2024",
         "bullets": ["Cut costs 30% for 1,200 users", "Ran the on-call"]}
SOURCE = {"summary": "Engineer.", "experience": [ENTRY, {"company": "Beta", "title": "Dev", "date": "2019", "bullets": ["Built APIs"]}],
          "education": [{"school": "State"}], "skills": {"Core": "Go"}, "_tailor_report": {"old": 1}}


def test_a_rewrite_keeps_employers_titles_dates_and_other_sections():
    out, dropped = rr._merge_rewrite(SOURCE, {
        "summary": "Backend engineer.", "education": [{"school": "Fake"}], "skills": {"Core": "Go, APIs"},
        "experience": [{"company": "ACME Inc", "title": "Staff Engineer", "date": "2015 - 2024",
                        "bullets": ["Reduced spend 30% for 1200 users", "Owned on-call"],
                        "suggested_bullets": ["Kept the on-call healthy"]}]})
    first = out["experience"][0]
    assert (first["company"], first["title"], first["date"]) == ("Acme, Inc.", "Engineer", "2021 - 2024")
    assert first["bullets"] == ["Reduced spend 30% for 1200 users", "Owned on-call"]
    assert first["suggested_bullets"] == ["Kept the on-call healthy"]
    assert out["experience"][1]["bullets"] == ["Built APIs"] and out["education"] == [{"school": "State"}]
    assert out["summary"] == "Backend engineer." and out["_tailor_mode"] == "rewrite" and dropped == 0
    assert "_tailor_report" not in out and SOURCE["experience"][0] is ENTRY and "suggested_bullets" not in ENTRY


def test_a_number_the_resume_does_not_state_never_reaches_the_copy():
    reply = {"experience": [{"company": "Acme, Inc.", "bullets": ["Cut costs 45%", "Ran the on-call"],
                             "suggested_bullets": ["Saved $2M a year"]}]}
    out, dropped = rr._merge_rewrite(SOURCE, reply)
    assert out["experience"][0]["bullets"] == ENTRY["bullets"] and dropped == 2
    assert "suggested_bullets" not in out["experience"][0]
    out, dropped = rr._merge_rewrite(SOURCE, reply, notes="It was 45% in the end, $2M a year.")
    assert out["experience"][0]["bullets"][0] == "Cut costs 45%" and dropped == 0


def test_a_reply_with_the_roles_swapped_does_not_mix_employers():
    out, _ = rr._merge_rewrite(SOURCE, {"experience": [{"company": "Beta", "bullets": ["Shipped APIs"]},
                                                       {"company": "Acme, Inc.", "bullets": ["Led on-call"]}]})
    assert [e["bullets"] for e in out["experience"]] == [ENTRY["bullets"], ["Built APIs"]]


@pytest.mark.parametrize("reply", [{}, {"summary": None, "experience": "x", "skills": []}, {"experience": [None, {"bullets": None}]}])
def test_a_malformed_reply_leaves_the_base_text(reply):
    out, _ = rr._merge_rewrite(SOURCE, reply)
    assert [e["bullets"] for e in out["experience"]] == [ENTRY["bullets"], ["Built APIs"]]
    assert out["summary"] == "Engineer." and out["skills"] == {"Core": "Go"}


# ── a pasted job description ─────────────────────────────────────────────────

def _base(db):
    base = Resume(name="Base", is_base=True, json_data=SOURCE)
    db.add_all([base, Setting(key="cv_tailor_prompt", value="p {resume_json} {job_description}")])
    db.commit()
    return base


@pytest.mark.asyncio
async def test_a_pasted_description_names_the_copy_after_its_label(test_db, monkeypatch):
    base = _base(test_db)
    seen = {}

    async def fake_call(prompt, system, max_tokens=3000):
        seen["prompt"] = prompt
        return {"text": '{"summary": "tailored"}', "usage": {}}
    monkeypatch.setattr("backend.analyzer.llm_client.call_cv_tailor_llm", fake_call)
    await rr._tailor_impl(str(base.id), None, "We need Go.", label="Globex")
    copy = test_db.query(Resume).filter(Resume.is_base.is_(False)).one()
    assert "We need Go." in seen["prompt"] and copy.name == "Base → Globex" and copy.parent_id == base.id
    assert copy.json_data["_tailor_context"] == {"job_description": "We need Go.", "source": "freeform", "label": "Globex"}
    assert rr._resume_download_name(test_db, copy).endswith("_Resume_Globex")


def test_two_pasted_descriptions_run_side_by_side_and_the_same_one_is_409(client, test_db, monkeypatch):
    import asyncio
    gate = asyncio.Event()

    async def slow(**kw):
        await gate.wait()
    monkeypatch.setattr(rr, "_tailor_impl", slow)
    base = _base(test_db)

    def post(**body):
        return client.post("/api/resumes/tailor", json={"base_resume_id": str(base.id), **body}).status_code
    assert post(job_description="one", label="A") == 202
    assert post(job_description="two") == 202
    assert post(job_description=" one ") == 409
    assert post(job_description="   ") == 400 and post(job_description=["x"]) == 400
    assert post(job_description="three", label=5) == 400
    gate.set()


def test_the_panel_can_ask_for_bases_without_a_job(client, test_db):
    base = _base(test_db)
    got = client.get("/api/resumes/pick-tailor/suggest").json()
    assert got["bases"] == [{"id": str(base.id), "name": "Base"}]
    assert got["lane"] is None and got["default_base_id"] is None and got["has_persona"] is False


# ── the connector ────────────────────────────────────────────────────────────

def test_a_pick_only_request_does_not_take_a_rewrite_for_its_copy(test_db):
    from backend.curator import post_resume
    base = _base(test_db)
    job = Job(external_id="p1", content_hash="p1c", company="Acme", title="PM", description="d")
    test_db.add(job)
    test_db.flush()
    test_db.add(Resume(name="AI", is_base=False, parent_id=base.id, job_id=job.id, json_data={"_tailor_mode": "rewrite"}))
    test_db.commit()
    assert post_resume._existing(test_db, None, job=job) is None
    test_db.add(Resume(name="Picked", is_base=False, parent_id=base.id, job_id=job.id, json_data={}))
    test_db.commit()
    assert post_resume._existing(test_db, None, job=job).name == "Picked"


def test_the_connector_op_picks_by_default_and_rewrites_on_request(test_db, monkeypatch):
    import json
    from backend.connector import tools
    from backend.curator import post_resume
    base = _base(test_db)
    job = Job(external_id="c1", content_hash="c1c", company="Acme", title="PM", description="d")
    test_db.add(job)
    test_db.commit()
    launched = []

    def fake_launch(job_type, func, **kw):
        launched.append((job_type, func, kw["func_kwargs"]))
        return "run-1"
    monkeypatch.setattr(rr, "launch_background", fake_launch)
    monkeypatch.setattr(post_resume.job_monitor, "launch_background", fake_launch)
    monkeypatch.setattr(post_resume, "_on_loop", lambda fn: fn())

    def call(**args):
        return json.loads(tools.call(test_db, "tailor_resume", args, True))
    assert call(job_id=str(job.id)) == {"state": "making", "run_id": "run-1"}
    assert launched[-1][1] is post_resume._run
    assert call(job_id=str(job.id), mode="pick")["state"] == "making" and launched[-1][1] is post_resume._run
    assert call(job_id=str(job.id), mode="rewrite", notes="KYC work")["run_id"] == "run-1"
    _, func, kw = launched[-1]
    assert func is rr._tailor_impl
    assert (kw["base_resume_id"], kw["job_id"], kw["notes"]) == (str(base.id), str(job.id), "KYC work")
    call(text="We need Go.", label="Globex", mode="rewrite")
    assert (launched[-1][2]["job_description_override"], launched[-1][2]["label"]) == ("We need Go.", "Globex")
    with pytest.raises(tools.ToolError):
        tools.call(test_db, "tailor_resume", {"job_id": str(job.id), "notes": "x"}, True)
    with pytest.raises(tools.ToolError):
        tools.call(test_db, "tailor_resume", {"text": "no label", "mode": "rewrite"}, True)
