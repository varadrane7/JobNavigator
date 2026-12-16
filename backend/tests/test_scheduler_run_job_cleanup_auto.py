"""Regression test: scheduler.run_job_cleanup_auto must not NameError on JobAlreadyRunningError."""
import pytest
from contextlib import asynccontextmanager


@pytest.mark.asyncio
async def test_run_job_cleanup_auto_handles_already_running(monkeypatch):
    """When tracked_run raises JobAlreadyRunningError, the function should return silently."""
    from backend import scheduler
    from backend.job_monitor import JobAlreadyRunningError

    @asynccontextmanager
    async def raising_tracked_run(*args, **kwargs):
        raise JobAlreadyRunningError("job_cleanup", 0.0)
        yield  # unreachable, but required for contextmanager signature

    # Patch the imported name inside job_monitor (scheduler imports it lazily)
    monkeypatch.setattr("backend.job_monitor.tracked_run", raising_tracked_run, raising=False)

    # must not raise: caught internally, and no NameError from an unbound `db` in `finally: db.close()`
    await scheduler.run_job_cleanup_auto()


@pytest.mark.asyncio
async def test_run_job_cleanup_auto_keeps_skipped_jobs_with_applications(test_db, monkeypatch):
    """A skipped job that was applied to (then rejected) must survive cleanup; deleting it used to
    null applications.job_id (NOT NULL) and roll back the whole batch."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from backend import scheduler
    from backend.models.db import Application, Job, Setting

    @asynccontextmanager
    async def fake_tracked_run(*args, **kwargs):
        yield SimpleNamespace(summary=None)

    monkeypatch.setattr("backend.job_monitor.tracked_run", fake_tracked_run, raising=False)

    old = datetime.now(timezone.utc) - timedelta(days=200)
    test_db.add(Setting(key="job_archive_after_days", value="90"))
    applied = Job(external_id="applied-then-skipped", company="Acme", title="SWE", status="skip", discovered_at=old)
    plain = Job(external_id="just-skipped", company="Acme", title="SWE II", status="skip", discovered_at=old)
    test_db.add_all([applied, plain])
    test_db.flush()
    test_db.add(Application(job_id=applied.id, status="rejected"))
    test_db.commit()
    applied_id, plain_id = applied.id, plain.id

    await scheduler.run_job_cleanup_auto()

    test_db.expire_all()
    assert test_db.get(Job, applied_id) is not None
    assert test_db.get(Job, plain_id) is None
    assert test_db.query(Application).filter(Application.job_id == applied_id).count() == 1


@pytest.mark.asyncio
async def test_job_cleanup_sets_stale_new_jobs_to_ignored(test_db, monkeypatch):
    """stale_new_days: a job still 'new' that long after it was posted (or found, with no posted date) becomes
    'ignored'; a fresh one, one with an application and one in another status stay as they are."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from backend import scheduler
    from backend.models.db import Application, Job, Setting

    runs = []

    @asynccontextmanager
    async def fake_tracked_run(*args, **kwargs):
        run = SimpleNamespace(summary=None)
        runs.append(run)
        yield run

    monkeypatch.setattr("backend.job_monitor.tracked_run", fake_tracked_run, raising=False)

    now = datetime.now(timezone.utc)
    test_db.add_all([Setting(key="stale_new_days", value="14"), Setting(key="job_archive_after_days", value="0")])
    old_posted = Job(external_id="old-posted", company="A", title="SWE", status="new", posted_at=now - timedelta(days=20),
                     discovered_at=now - timedelta(days=1))
    old_found = Job(external_id="old-found", company="B", title="SWE", status="new", discovered_at=now - timedelta(days=30))
    fresh = Job(external_id="fresh", company="C", title="SWE", status="new", posted_at=now - timedelta(days=3),
                discovered_at=now - timedelta(days=40))
    applied = Job(external_id="applied", company="D", title="SWE", status="new", posted_at=now - timedelta(days=60))
    saved = Job(external_id="saved", company="E", title="SWE", status="saved", posted_at=now - timedelta(days=60))
    test_db.add_all([old_posted, old_found, fresh, applied, saved])
    test_db.flush()
    test_db.add(Application(job_id=applied.id, status="applied"))
    test_db.commit()
    ids = {j.external_id: j.id for j in (old_posted, old_found, fresh, applied, saved)}

    await scheduler.run_job_cleanup_auto()

    test_db.expire_all()
    status = {k: test_db.get(Job, v).status for k, v in ids.items()}
    assert status == {"old-posted": "ignored", "old-found": "ignored", "fresh": "new", "applied": "new",
                      "saved": "saved"}
    assert runs[-1].summary == "2 stale new jobs ignored (>14d since posted)"


@pytest.mark.asyncio
async def test_job_cleanup_leaves_new_jobs_when_stale_new_days_is_0(test_db, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from backend import scheduler
    from backend.models.db import Job, Setting

    @asynccontextmanager
    async def fake_tracked_run(*args, **kwargs):
        yield SimpleNamespace(summary=None)

    monkeypatch.setattr("backend.job_monitor.tracked_run", fake_tracked_run, raising=False)
    test_db.add(Setting(key="stale_new_days", value="0"))
    j = Job(external_id="old", company="A", title="SWE", status="new",
            posted_at=datetime.now(timezone.utc) - timedelta(days=90))
    test_db.add(j)
    test_db.commit()
    await scheduler.run_job_cleanup_auto()
    test_db.expire_all()
    assert test_db.get(Job, j.id).status == "new"
