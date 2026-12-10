"""The STAR story bank (curator/stories.py): storage, gaps, matching, the connector tools, interview prep
and the Sunday nudge."""
import json
from datetime import date, datetime, timezone

import pytest

from backend.connector import tools
from backend.connector.tools import ToolError
from backend.curator import stories
from backend.models.db import Application, Job, Persona, Resume

BANK = {"points": [
    {"id": "k-sql", "entry": "Kotak Securities", "section": "experience",
     "wordings": [{"id": "k-sql.a", "text": "Cut p95 latency from 237 ms to 145 ms on key SQL queries"}]},
    {"id": "fw-qa", "entry": "FieldWorker", "section": "experience",
     "wordings": [{"id": "fw-qa.s", "text": "Built a nightly billing-compliance check"}]},
    {"id": "p-njt", "entry": "NJ Transit Bus ETA Service", "section": "projects",
     "wordings": [{"id": "p-njt.a", "text": "Python service for bus arrival times"}]},
]}
FULL = {"situation": "S", "task": "T", "action": "A", "result": "R"}


def _persona(db, **kw):
    p = Persona(resume_bank=kw.pop("bank", BANK), **kw)
    db.add(p)
    db.commit()
    return p


def _call(db, name, args=None, write=True):
    return json.loads(tools.call(db, name, args or {}, write))


# ── storage ──────────────────────────────────────────────────────────────────

def test_a_new_story_is_stored_with_an_id_and_needs_a_title(test_db):
    _persona(test_db)
    with pytest.raises(ToolError, match="title is required"):
        _call(test_db, "upsert_story", {"situation": "x"})
    out = _call(test_db, "upsert_story", {"title": "Slow trading queries", **FULL, "themes": ["Technical Depth"],
                                          "point_ids": ["k-sql"]})
    s = out["story"]
    assert out["created"] and s["id"].startswith("st-") and s["complete"]
    assert s["themes"] == ["technical-depth"] and s["point_ids"] == ["k-sql"] and "learning" not in s   # empty fields are left out
    test_db.expire_all()
    stored = test_db.query(Persona).first().stories
    assert len(stored) == 1 and stored[0]["title"] == "Slow trading queries" and stored[0]["updated_at"]


def test_upsert_rejects_unknown_themes_points_and_ids(test_db):
    _persona(test_db)
    with pytest.raises(ToolError, match="Unknown theme"):
        _call(test_db, "upsert_story", {"title": "x", "themes": ["heroics"]})
    with pytest.raises(ToolError, match="Not in the point bank: nope"):
        _call(test_db, "upsert_story", {"title": "x", "point_ids": ["k-sql", "nope"]})
    with pytest.raises(ToolError, match="No story st-missing"):
        _call(test_db, "upsert_story", {"story_id": "st-missing", "title": "x"})
    with pytest.raises(ToolError, match="at most 2000"):
        _call(test_db, "upsert_story", {"title": "x", "action": "a" * 2001})
    with pytest.raises(ToolError, match="Unknown argument"):
        _call(test_db, "upsert_story", {"title": "x", "delete": True})
    assert test_db.query(Persona).first().stories in (None, [])


def test_an_update_changes_only_the_fields_sent_and_keeps_every_other_story(test_db):
    other = {"id": "st-other", "title": "Kept", **FULL, "themes": ["failure"], "point_ids": [], "extra": "kept too"}
    _persona(test_db, stories=[other])
    sid = _call(test_db, "upsert_story", {"title": "Draft", "situation": "S1", "themes": ["ownership"]})["story"]["id"]
    out = _call(test_db, "upsert_story", {"story_id": sid, "result": "R1", "point_ids": ["fw-qa"]})
    assert not out["created"]
    s = out["story"]
    assert s["situation"] == "S1" and s["result"] == "R1" and s["themes"] == ["ownership"] and not s["complete"]
    with pytest.raises(ToolError, match="title cannot be blank"):
        _call(test_db, "upsert_story", {"story_id": sid, "title": " "})
    test_db.expire_all()
    stored = test_db.query(Persona).first().stories
    assert stored[0] == other and len(stored) == 2


def test_upsert_needs_the_write_scope(test_db):
    _persona(test_db)
    with pytest.raises(ToolError, match="read-only"):
        _call(test_db, "upsert_story", {"title": "x"}, write=False)
    assert _call(test_db, "list_stories", write=False)["total"] == 0


# ── gaps ─────────────────────────────────────────────────────────────────────

def test_gaps_count_a_theme_only_once_a_complete_story_covers_it(test_db):
    _persona(test_db, stories=[{"id": "st-1", "title": "a", **FULL, "themes": ["conflict"], "point_ids": ["k-sql"]},
                               {"id": "st-2", "title": "b", "situation": "s", "themes": ["failure"],
                                "point_ids": ["fw-qa"]}])
    g = _call(test_db, "story_gaps")
    assert "conflict" not in g["themes_without_story"] and "failure" in g["themes_without_story"]
    assert g["themes_draft_only"] == ["failure"] and len(g["themes_without_story"]) == len(stories.THEMES) - 1
    assert [p["id"] for p in g["points_without_story"]] == ["p-njt"]
    assert g["stories"] == 2 and g["complete"] == 1
    listed = _call(test_db, "list_stories")
    assert listed["total"] == 2 and listed["points_without_story"] == 1
    assert _call(test_db, "list_stories", {"theme": "conflict"})["stories"][0]["id"] == "st-1"
    assert _call(test_db, "list_stories", {"point_id": "fw-qa"})["stories"][0]["id"] == "st-2"
    assert _call(test_db, "get_story", {"story_id": "st-1"})["complete"] is True
    with pytest.raises(ToolError, match="No story"):
        _call(test_db, "get_story", {"story_id": "st-9"})


def test_no_stories_means_every_theme_is_missing(test_db):
    _persona(test_db)
    assert stories.missing_theme_count(test_db) == len(stories.THEMES) == 8


# ── matching ─────────────────────────────────────────────────────────────────

def test_used_point_ids_read_the_tailor_report_and_bank_bullets():
    data = {"_tailor_report": {"used": {"bullet_ids": ["k-sql.a", "zz"], "project_ids": ["p-njt.a"], "added": []}},
            "experience": [{"company": "FieldWorker", "bullets": ["Built a nightly  billing-compliance check",
                                                                 "Something hand-written"]}]}
    assert stories.used_point_ids(data, BANK) == ["k-sql", "p-njt", "fw-qa"]
    assert stories.used_point_ids(None, BANK) == []


def test_jd_themes():
    jd = "Fast-paced startup. Work with cross-functional stakeholders and our customers; design scalable systems."
    assert set(stories.jd_themes(jd)) >= {"ambiguity", "conflict", "customer", "technical-depth"}
    assert "leadership" not in stories.jd_themes("We value clear writing.")


def test_match_ranks_by_points_then_themes_and_tops_up_to_three(test_db):
    rows = [{"id": "st-a", "title": "points", **FULL, "themes": [], "point_ids": ["k-sql"], "updated_at": "2026-01-01"},
            {"id": "st-b", "title": "themes", **FULL, "themes": ["customer"], "point_ids": [], "updated_at": "2026-01-02"},
            {"id": "st-c", "title": "none", **FULL, "themes": ["failure"], "point_ids": [], "updated_at": "2026-01-03"},
            {"id": "st-d", "title": "old", **FULL, "themes": [], "point_ids": [], "updated_at": "2025-01-01"}]
    p = _persona(test_db, stories=rows)
    got = stories.match(p, "Talk to customers every week.", ["k-sql"])
    assert [s["id"] for s in got] == ["st-a", "st-b", "st-c"]
    assert got[0]["why"] == {"points": ["k-sql"], "themes": []} and got[1]["why"]["themes"] == ["customer"]
    assert len(stories.match(p, "", [], n=5)) == 3
    assert stories.match(Persona(resume_bank=BANK), "x") == []


# ── interview prep and the Sunday nudge ──────────────────────────────────────

def test_interview_prep_lists_the_matching_stories_and_the_theme_gaps(api_client, test_db):
    _persona(test_db, stories=[{"id": "st-a", "title": "Slow SQL", **FULL, "themes": ["technical-depth"],
                                "point_ids": ["k-sql"], "updated_at": "2026-01-01"}])
    job = Job(external_id="x1", company="Acme", title="SWE", url="https://acme.example/1", status="applied",
              description="Own performance and latency of distributed systems.")
    test_db.add(job)
    test_db.commit()
    test_db.add(Resume(name="tailored", is_base=False, job_id=job.id,
                       json_data={"_tailor_report": {"used": {"bullet_ids": ["k-sql.a"]}}}))
    app = Application(job_id=job.id, status="interview")
    test_db.add(app)
    test_db.commit()
    text = api_client.get(f"/api/applications/{app.id}/prep").json()["text"]
    assert "## My STAR stories" in text and "### Slow SQL — matches k-sql, technical-depth" in text
    assert "Themes with no story yet: conflict, failure" in text
    assert text.index("## My STAR stories") < text.index("## What I need from you")


def test_the_sunday_plan_says_how_many_themes_lack_a_story(test_db):
    from backend.curator import plan
    _persona(test_db, stories=[{"id": "st-a", "title": "a", **FULL, "themes": ["conflict", "failure"]}])
    now = datetime(2026, 12, 6, 14, tzinfo=timezone.utc)
    sunday, _ = plan.morning_plan(test_db, today=date(2026, 12, 6), now=now)
    assert "6 of 8 behavioral themes have no story yet" in sunday
    weekday, _ = plan.morning_plan(test_db, today=date(2026, 12, 4), now=now)
    assert "STAR stories" not in weekday
