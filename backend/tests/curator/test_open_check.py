"""Nightly open check before the morning plan (curator/open_check.py) and the closed filter on the apply list."""
from datetime import datetime, timedelta, timezone

import pytest

from backend.models.db import Job


def _job(db, n, **kw):
    kw.setdefault("url", f"https://boards.greenhouse.io/acme/jobs/{n}")
    j = Job(external_id=f"oc-{n}", company=f"Co{n}", title="Backend Engineer", status="new", loc_country="US",
            best_cv_score=kw.pop("best_cv_score", 80), posted_at=datetime.now(timezone.utc) - timedelta(hours=2), **kw)
    db.add(j)
    db.commit()
    return j


def _fake(states, calls):
    async def check(db, job, force=False):
        calls.append(job.company)
        job.open_state, job.open_reason = states.get(job.company, ("open", None))
        job.open_checked_at = datetime.now(timezone.utc)
        db.commit()
        return {"open_state": job.open_state}
    return check


def test_the_apply_list_leaves_out_closed_postings(test_db):
    from backend.curator import plan
    _job(test_db, 1, open_state="closed")
    _job(test_db, 2, open_state="open")
    _job(test_db, 3)
    assert {j.company for j in plan.apply_list(test_db, limit=10)} == {"Co2", "Co3"}


def test_candidates_skip_jobs_checked_in_the_last_day(test_db):
    from backend.curator.open_check import candidates
    now = datetime.now(timezone.utc)
    _job(test_db, 1, open_checked_at=now - timedelta(hours=2), open_state="open")
    _job(test_db, 2, open_checked_at=now - timedelta(hours=30), open_state="open")
    _job(test_db, 3)
    assert {j.company for j in candidates(test_db, 30, now)} == {"Co2", "Co3"}


@pytest.mark.asyncio
async def test_closed_jobs_drop_out_and_linkedin_pages_go_last(test_db):
    from backend.curator import open_check, plan
    _job(test_db, 1, url="https://www.linkedin.com/jobs/view/4012345111", best_cv_score=95)
    _job(test_db, 2, best_cv_score=90)
    _job(test_db, 3, best_cv_score=85)
    calls = []
    r = await open_check.run_open_check(test_db, check=_fake({"Co2": ("closed", "the page returns 404")}, calls),
                                        gap=0)
    assert calls == ["Co2", "Co3", "Co1"]       # employer links first, LinkedIn last
    assert r["checked"] == 3 and r["closed"] == 1 and r["linkedin_checked"] == 1 and r["closed_jobs"] == ["Co2 — Backend Engineer"]
    assert "Co2" not in {j.company for j in plan.apply_list(test_db, limit=10)}
    assert "1 closed" in open_check.summary_text(r)


@pytest.mark.asyncio
async def test_linkedin_checks_are_capped_and_stop_when_linkedin_does_not_answer(test_db, monkeypatch):
    from backend.curator import open_check
    for n in range(5):
        _job(test_db, n, url=f"https://www.linkedin.com/jobs/view/40123451{n:02d}")
    calls = []
    states = {f"Co{n}": ("unknown", "LinkedIn did not answer") for n in range(5)}
    r = await open_check.run_open_check(test_db, check=_fake(states, calls), gap=0)
    assert len(calls) == open_check.LINKEDIN_MISS_STOP and r["linkedin_left"] == 5 - open_check.LINKEDIN_MISS_STOP
    monkeypatch.setattr(open_check, "LINKEDIN_MAX", 1)
    calls.clear()
    for j in test_db.query(Job).all():
        j.open_checked_at = None
    test_db.commit()
    r = await open_check.run_open_check(test_db, check=_fake({}, calls), gap=0)
    assert len(calls) == 1 and r["linkedin_left"] == 4


@pytest.mark.asyncio
async def test_a_failed_check_is_counted_and_the_run_goes_on(test_db):
    from backend.curator import open_check
    _job(test_db, 1, best_cv_score=90)
    _job(test_db, 2, best_cv_score=85)

    async def check(db, job, force=False):
        if job.company == "Co1":
            raise RuntimeError("boom")
        return {"open_state": "open"}
    r = await open_check.run_open_check(test_db, check=check, gap=0)
    assert r["errors"] == 1 and r["open"] == 1


def test_the_open_check_is_scheduled_from_its_setting(test_db, monkeypatch):
    from backend import scheduler as sched_mod
    from backend.accounts.settings import put_setting
    put_setting(test_db, "open_check_cron", "30 8 * * *")
    test_db.commit()
    sched_mod.configure_scheduler()
    job = sched_mod.scheduler.get_job("open_check")
    assert job is not None and "hour='8'" in str(job.trigger) and "minute='30'" in str(job.trigger)
