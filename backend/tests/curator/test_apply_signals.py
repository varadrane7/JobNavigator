"""Apply-time signals on an application (curator/actions.apply_signals), the Sunday-review bands
(curator/patterns.py) and the tailored-résumé coverage report."""
import json
from datetime import datetime, timedelta, timezone

from backend.models.db import Application, Job, Resume


def _job(db, **kw):
    j = Job(external_id=kw.pop("external_id", f"x-{kw.get('company', 'Acme')}-{kw.get('title', 'SWE')}"),
            company=kw.pop("company", "Acme"), title=kw.pop("title", "Backend Engineer"),
            url=kw.pop("url", "https://acme.example/jobs/1"), status=kw.pop("status", "new"), **kw)
    db.add(j)
    db.commit()
    return j


def test_a_new_application_stores_fit_coverage_lane_source_age_and_tailored_coverage(test_db):
    posted = datetime.now(timezone.utc) - timedelta(hours=30)
    j = _job(test_db, best_cv_score=78.4, ats_coverage=66, source="greenhouse", posted_at=posted)
    test_db.add(Resume(name="Tailored", is_base=False, job_id=j.id,
                       json_data={"_tailor_report": {"coverage": {"coverage_pct": 81}}}))
    test_db.commit()
    a = Application(job_id=j.id, status="applied")
    test_db.add(a)
    test_db.commit()
    s = a.apply_signals
    assert s["fit"] == 78 and s["coverage"] == 66 and s["lane"] == "Backend" and s["source"] == "greenhouse"
    assert 29.5 <= s["posting_age_hours"] <= 30.5
    assert s["tailored_coverage"] == 81 and s["tailored_resume_id"]


def test_signals_are_taken_once_when_the_application_becomes_applied(test_db):
    j = _job(test_db, best_cv_score=70, ats_coverage=50)
    a = Application(job_id=j.id, status="interview")
    test_db.add(a)
    test_db.commit()
    assert a.apply_signals is None
    a.status = "applied"
    test_db.commit()
    assert a.apply_signals["coverage"] == 50 and a.apply_signals["tailored_coverage"] is None
    j.ats_coverage = 90
    test_db.commit()
    a.status = "interview"
    test_db.commit()
    a.status = "applied"
    test_db.commit()
    assert a.apply_signals["coverage"] == 50


def test_the_dashboard_patch_stores_signals(api_client, test_db):
    j = _job(test_db, best_cv_score=88, ats_coverage=90)
    r = api_client.patch(f"/api/jobs/{j.id}", json={"status": "applied"})
    assert r.status_code == 200
    a = test_db.query(Application).filter(Application.job_id == j.id).one()
    test_db.refresh(a)
    assert a.apply_signals["fit"] == 88 and a.apply_signals["coverage"] == 90


def _app(db, n, status="applied", transitions=None, **job):
    j = _job(db, external_id=f"p-{n}", company=f"Co{n}", **job)
    a = Application(job_id=j.id, status=status,
                    status_transitions=transitions or [{"from": None, "to": status, "at": "2026-12-01", "source": "ui"}])
    db.add(a)
    db.commit()
    return a


def test_patterns_group_by_coverage_and_fit_bands_with_counts(test_db):
    from backend.curator.patterns import patterns
    _app(test_db, 1, ats_coverage=40, best_cv_score=55)
    _app(test_db, 2, ats_coverage=60, best_cv_score=65, status="interview")
    # rejected after an interview still counts as an interview
    _app(test_db, 3, ats_coverage=90, best_cv_score=85, status="rejected",
         transitions=[{"from": None, "to": "applied", "at": "x", "source": "ui"},
                      {"from": "applied", "to": "interview", "at": "y", "source": "ui"},
                      {"from": "interview", "to": "rejected", "at": "z", "source": "email"}])
    out = patterns(test_db, 30)
    cov = {r["group"]: r for r in out["by_keyword_coverage"]}
    assert [r["group"] for r in out["by_keyword_coverage"]] == ["<50", "50-69", "85+"]
    assert cov["85+"]["interviews"] == 1 and cov["85+"]["applied"] == 1 and cov["85+"]["small"] is True
    assert cov["50-69"]["interview_pct"] == 100 and cov["<50"]["reply_pct"] == 0
    assert {r["group"] for r in out["by_fit"]} == {"<60", "60-69", "80+"}
    assert out["by_tailored_coverage"][0]["group"] == "not tailored"
    assert out["totals"]["interviews"] == 2


def test_insights_has_the_coverage_and_fit_bands(test_db):
    from backend.connector import tools
    _app(test_db, 1, ats_coverage=72, best_cv_score=71)
    out = json.loads(tools.call(test_db, "insights", {}, True))
    assert out["by_keyword_coverage"][0]["group"] == "70-84" and out["by_fit"][0]["group"] == "70-79"


def test_tailored_coverage_report_splits_at_the_step4_time(test_db):
    from backend.curator.patterns import STEP4_SINCE, tailored_coverage_report
    for i, (pct, hours) in enumerate(((40, -5), (50, -1), (70, 1), (80, 2), (None, 3))):
        test_db.add(Resume(name=f"T{i}", is_base=False, created_at=STEP4_SINCE + timedelta(hours=hours),
                           json_data={"_tailor_report": {"coverage": {"coverage_pct": pct}}} if pct else {}))
    test_db.add(Resume(name="Base", is_base=True, json_data={}))
    test_db.commit()
    out = tailored_coverage_report(test_db)
    assert out["before"]["copies"] == 2 and out["before"]["avg_pct"] == 45
    assert out["after"] == {"copies": 2, "avg_pct": 75, "median_pct": 75, "at_or_above_70": 2}
    assert out["change_vs_baseline"] == 28 and "fewer than 10" in out["note"]
    empty = tailored_coverage_report(test_db, since=STEP4_SINCE + timedelta(days=1))
    assert empty["after"]["copies"] == 0 and empty["change_vs_baseline"] is None and "No tailored" in empty["note"]


def test_backfill_fills_only_applications_without_signals(test_db):
    from backend.curator.actions import backfill_apply_signals
    j1 = _job(test_db, external_id="a", best_cv_score=60, ats_coverage=40)
    j2 = _job(test_db, external_id="b", best_cv_score=61, ats_coverage=41)
    a1, a2 = Application(job_id=j1.id, status="applied"), Application(job_id=j2.id, status="applied")
    test_db.add_all([a1, a2])
    test_db.commit()
    a1.apply_signals = None
    test_db.commit()
    keep = dict(a2.apply_signals)
    assert backfill_apply_signals(test_db) == {"backfilled": 1, "skipped_no_job": 0}
    assert a1.apply_signals["backfilled"] is True and a1.apply_signals["coverage"] == 40
    assert a2.apply_signals == keep


def test_backfill_runs_the_keyword_check_when_the_job_has_no_coverage(test_db):
    from backend.curator.actions import backfill_apply_signals
    from backend.models.db import Persona
    test_db.add(Persona(resume_bank={"skills_inventory": [{"name": "Python"}, {"name": "React"}]}))
    j = _job(test_db, best_cv_score=70, description="We need Python, React and Kafka experience.")
    a = Application(job_id=j.id, status="applied")
    test_db.add(a)
    test_db.commit()
    assert a.apply_signals["coverage"] is None
    a.apply_signals = {**a.apply_signals, "backfilled": True}
    test_db.commit()
    backfill_apply_signals(test_db)
    assert isinstance(a.apply_signals["coverage"], int) and a.apply_signals["coverage_from"]
