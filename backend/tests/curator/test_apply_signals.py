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
