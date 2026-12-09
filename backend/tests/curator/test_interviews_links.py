"""Public résumé links (/r/<token>), interview asks, the posting snapshot at apply time, "application received"
emails, and the reply patterns for the weekly review. No network: Telegram and PDF rendering are stubbed."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Response

from backend.models.db import ActionItem, Application, Contact, Interview, Job, Resume, TracerClickEvent, TracerLink


@pytest.fixture
def fake_pdf(monkeypatch):
    from backend.api import routes_resumes

    async def pdf(resume_id, template=None, format=None, db=None):
        return Response(content=b"%PDF-1.4 test", media_type="application/pdf",
                        headers={"Content-Disposition": 'attachment; filename="VaradRane_Backend_Resume.pdf"'})
    monkeypatch.setattr(routes_resumes, "export_pdf", pdf)


@pytest.fixture
def telegram(monkeypatch):
    from backend.notifier import telegram as tg
    posted = []

    async def send(chat_id, text, reply_markup=None, parse_mode="HTML", token=None):
        posted.append(text)
        return True
    monkeypatch.setattr(tg, "_send_message", send)
    monkeypatch.setattr(tg, "resolve_target", lambda: ("42", None))
    monkeypatch.setattr(tg, "feature_on", lambda key: True)
    return posted


def _job(db, company="Stripe", title="Backend Engineer", **kw):
    job = Job(external_id=f"x-{company}-{title}", company=company, title=title, url=f"https://{company}.example/1",
              status="new", description="Build payments APIs.", **kw)
    db.add(job)
    db.commit()
    return job


def _bases(db):
    out = {}
    for name in ("Full-stack & AI", "Fintech & Banks", "Backend"):
        r = Resume(name=name, is_base=True, json_data={"header": {"name": "Varad Rane"}})
        db.add(r)
        out[name] = r
    db.commit()
    return out


# ── public links ─────────────────────────────────────────────────────────────

def _age(db, token, minutes=10):
    """Past the preview window (an open right after a link is made is a link preview)."""
    link = db.query(TracerLink).filter(TracerLink.token == token).one()
    link.created_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    db.commit()


def test_a_resume_link_is_made_once_and_serves_the_pdf_publicly(api_client, test_db, fake_pdf, telegram):
    bases = _bases(test_db)
    r = api_client.post("/api/resume-links", json={"resume": "Backend", "purpose": "LinkedIn featured"})
    assert r.status_code == 200, r.text
    link = r.json()
    assert link["created_now"] is True and link["url"].endswith("/r/" + link["token"]) and len(link["token"]) == 10
    again = api_client.post("/api/resume-links", json={"resume": str(bases["Backend"].id)}).json()
    assert again["token"] == link["token"] and again["created_now"] is False
    _age(test_db, link["token"])

    pdf = api_client.get(f"/r/{link['token']}", headers={"user-agent": "Mozilla/5.0 (Macintosh)",
                                                          "x-forwarded-for": "203.0.113.9"})
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert pdf.headers["content-disposition"].startswith("inline;") and "VaradRane_Backend_Resume.pdf" in pdf.headers["content-disposition"]
    assert len(telegram) == 1
    assert telegram[0].split("\n")[0] == "📄 Your Backend resume was opened (link for LinkedIn featured)"
    # the same visitor again, a bot, and the owner's own browser: logged, no new line
    api_client.get(f"/r/{link['token']}", headers={"user-agent": "Mozilla/5.0", "x-forwarded-for": "203.0.113.20"})
    api_client.get(f"/r/{link['token']}", headers={"user-agent": "LinkedInBot/1.0", "x-forwarded-for": "198.51.100.1"})
    assert len(telegram) == 1
    assert test_db.query(TracerClickEvent).count() == 3
    assert api_client.get("/api/resume-links").json()["links"][0]["opens"] == 2

    assert api_client.delete(f"/api/resume-links/{link['token']}").status_code == 200
    assert api_client.get(f"/r/{link['token']}").status_code == 404
    assert api_client.get("/r/notatoken1").status_code == 404


def test_a_new_visitor_inside_the_debounce_is_not_announced_twice(api_client, test_db, fake_pdf, telegram):
    _bases(test_db)
    token = api_client.post("/api/resume-links", json={"resume": "Backend"}).json()["token"]
    _age(test_db, token)
    api_client.get(f"/r/{token}", headers={"user-agent": "Mozilla/5.0", "x-forwarded-for": "203.0.113.9"})
    api_client.get(f"/r/{token}", headers={"user-agent": "Mozilla/5.0", "x-forwarded-for": "192.0.2.50"})
    assert len(telegram) == 1


def test_a_job_link_uses_the_tailored_copy_else_the_lane_base(test_db):
    from backend.connector import tools
    bases = _bases(test_db)
    bank = _job(test_db, company="JPMorgan Chase", title="Software Engineer")
    out = tools.resume_link(test_db, {"job_id": str(bank.id)})
    assert out["resume"] == "Fintech & Banks" and out["for"] == "JPMorgan Chase" and out["kind"] == "base"
    copy = Resume(name="Fintech & Banks → JPMorgan Chase", is_base=False, job_id=bank.id, json_data={})
    test_db.add(copy)
    test_db.commit()
    out = tools.resume_link(test_db, {"job_id": bank.short_id or str(bank.id)})
    assert out["resume_id"] == str(copy.id) and out["kind"] == "tailored" and out["created_now"] is True
    with pytest.raises(tools.ToolError):
        tools.resume_link(test_db, {})
    with pytest.raises(tools.ToolError):
        tools.resume_link(test_db, {"resume": "nope"})


def test_r_is_public_but_the_api_is_not(api_client, test_db, monkeypatch):
    from backend import main
    assert any("/r/x".startswith(p + "/") for p in main._PUBLIC_PREFIXES)
    assert not any("/resumes".startswith(p + "/") or "/resumes" == p for p in main._PUBLIC_PREFIXES)


# ── interview asks ───────────────────────────────────────────────────────────

def _interviewing(db, when=None, moved_at=None, email=True):
    from backend.models.db import record_transition
    job = _job(db, company="Acme", title="Backend Engineer")
    app = Application(job_id=job.id, status="applied", cv_version_used="Backend")
    db.add(app)
    db.commit()
    record_transition(app, "interview", "ui")
    if moved_at is not None:
        app.status_transitions = [{**t, "at": moved_at.isoformat()} for t in app.status_transitions]
    iv = None
    if when is not None:
        iv = Interview(application_id=app.id, what="Technical Interview", when_at=when)
        db.add(iv)
    if email:
        db.add(Contact(name="Dana Lee", company="Acme", job_id=job.id, kind="recruiter", email="dana@acme.example"))
    db.commit()
    return job, app, iv


def _keys(db):
    return sorted(i.dedupe_key.split(":")[0] + (":" + i.dedupe_key.split(":")[-1] if "follow_up" in i.dedupe_key else "")
                  for i in db.query(ActionItem).filter(ActionItem.dedupe_key.like("interview%"),
                                                       ActionItem.status != "done").all())


def test_a_dated_interview_gets_prep_the_evening_before_then_thanks_then_check_ins(test_db):
    from backend.curator import interviews
    from backend.tz import APP_TZ
    # a Wednesday, 2 pm local; stored as UTC since SQLite drops the offset (Postgres keeps it)
    when = datetime(2026, 12, 9, 14, 0, tzinfo=APP_TZ).astimezone(timezone.utc)
    job, app, iv = _interviewing(test_db, when=when)
    at = lambda *a: datetime(*a, tzinfo=APP_TZ)
    assert interviews.raise_interview_asks(test_db, at(2026, 12, 8, 17, 0)) == []        # before 18:00 the day before
    (prep,) = interviews.raise_interview_asks(test_db, at(2026, 12, 8, 18, 5))
    assert prep.kind == "interview_prep" and "3 questions" in prep.text and "Technical Interview" in prep.text
    again = interviews.raise_interview_asks(test_db, at(2026, 12, 8, 20, 0))
    assert again == []         # once
    assert interviews.raise_interview_asks(test_db, at(2026, 12, 9, 14, 30)) == []        # still in the room
    (thanks,) = interviews.raise_interview_asks(test_db, at(2026, 12, 9, 15, 30))
    assert thanks.kind == "send_email" and thanks.draft["to"] == ["dana@acme.example"]
    assert thanks.draft["subject"] == "Thank you - Backend Engineer conversation"
    assert thanks.draft["body"].startswith("Hi Dana,") and "[FILL:" in thanks.draft["body"]
    test_db.commit()
    # check-ins: Fri Dec 11 (+2 business days), Dec 15, 19, 23; never more than 4
    assert interviews.raise_interview_asks(test_db, at(2026, 12, 10, 9, 0)) == []
    (c1,) = interviews.raise_interview_asks(test_db, at(2026, 12, 11, 9, 0))
    assert c1.draft["subject"] == "Backend Engineer - checking in" and "technical Interview on December 9" in c1.draft["body"]
    test_db.commit()
    (c2,) = interviews.raise_interview_asks(test_db, at(2026, 12, 15, 9, 0))
    test_db.commit()
    test_db.refresh(c1)
    assert c1.status == "done" and "replaced" in c1.result
    later = interviews.raise_interview_asks(test_db, at(2027, 1, 30, 9, 0))
    assert later == []                                       # past the stale window: nothing more
    # leaving interview closes what is open
    app.status = "rejected"
    test_db.commit()
    interviews.raise_interview_asks(test_db, at(2026, 12, 16, 9, 0))
    test_db.commit()
    assert _keys(test_db) == []


def test_an_undated_interview_gets_prep_now_and_thanks_next_morning_with_an_empty_to(test_db):
    from backend.curator import interviews
    from backend.tz import APP_TZ
    moved = datetime(2026, 12, 7, 15, 0, tzinfo=APP_TZ)
    job, app, _ = _interviewing(test_db, moved_at=moved, email=False)
    (prep,) = interviews.raise_interview_asks(test_db, moved + timedelta(minutes=30))
    assert prep.kind == "interview_prep"
    test_db.commit()
    assert interviews.raise_interview_asks(test_db, datetime(2026, 12, 8, 7, 0, tzinfo=APP_TZ)) == []
    (thanks,) = interviews.raise_interview_asks(test_db, datetime(2026, 12, 8, 8, 30, tzinfo=APP_TZ))
    assert thanks.draft["to"] == [] and "[FILL: first name]" in thanks.draft["body"] and "To address" in thanks.text
    from backend.curator import actions
    assert not actions.draft_ready(thanks.draft)


def test_an_old_interview_raises_nothing(test_db):
    from backend.curator import interviews
    _interviewing(test_db, moved_at=datetime.now(timezone.utc) - timedelta(days=30))
    assert interviews.raise_interview_asks(test_db) == []


@pytest.mark.asyncio
async def test_run_pushes_new_asks_to_telegram(test_db, telegram):
    from backend.curator import interviews
    _interviewing(test_db, email=False)
    assert await interviews.run(test_db) == 2          # the evening-before prep (undated: now) and the prompt
    assert len(telegram) == 2 and all("Interview prep" in t for t in telegram)


# ── posting snapshot, acknowledgements, patterns ─────────────────────────────

def test_applying_freezes_the_posting_on_the_application(api_client, test_db):
    job = _job(test_db)
    app = Application(job_id=job.id, status="applied")
    test_db.add(app)
    test_db.commit()
    snap = test_db.get(Application, app.id).jd_snapshot
    assert snap["title"] == "Backend Engineer" and snap["description"] == "Build payments APIs." and snap["captured_at"]
    job.description = "Changed later."
    test_db.commit()
    body = api_client.get(f"/api/applications/{app.id}/posting").json()
    assert body["frozen"] is True and body["description"] == "Build payments APIs."
    row = next(a for a in api_client.get("/api/applications").json()["applications"] if a["id"] == str(app.id)) \
        if isinstance(api_client.get("/api/applications").json(), dict) else None
    if row is not None:
        assert row["has_jd_snapshot"] is True and row["acknowledged_at"] is None


def test_an_application_received_email_marks_the_application(test_db):
    from backend.email_monitor import gmail_client as gc
    from backend.email_monitor.response_parser import classify_email
    job = _job(test_db, company="Kpler")
    app = Application(job_id=job.id, status="applied")
    test_db.add(app)
    test_db.commit()
    c = classify_email("Thank you for applying to Kpler", "We received your application and will review it.")
    assert c["classification"] == "acknowledgement"
    matched = gc._match_email_to_application(test_db, "Kpler <no-reply@kpler.com>", "Thank you for applying to Kpler",
                                             "", "kpler.com")
    gc._mark_acknowledged(test_db, matched)
    first = test_db.get(Application, app.id).acknowledged_at
    assert first is not None and test_db.get(Application, app.id).last_email_received is None
    gc._mark_acknowledged(test_db, matched, datetime.now(timezone.utc) + timedelta(days=1))
    assert test_db.get(Application, app.id).acknowledged_at == first


def test_patterns_group_applications_by_resume_age_and_sponsor(api_client, test_db):
    from backend.connector import tools
    now = datetime.now(timezone.utc)
    for i, (age_h, verdict, status, ack, src) in enumerate([
            (5, "likely", "interview", True, "linkedin"), (30, "likely", "rejected", True, "linkedin"),
            (100, "unlikely", "applied", False, "indeed"), (400, None, "applied", True, "indeed")]):
        job = _job(test_db, company=f"Co{i}", posted_at=now - timedelta(hours=age_h), h1b_verdict=verdict, source=src)
        test_db.add(Application(job_id=job.id, status=status, applied_at=now,
                                cv_version_used="Backend → Co" if i % 2 else "Full-stack & AI",
                                acknowledged_at=now if ack else None,
                                status_transitions=[{"to": status, "source": "email"}]))
    test_db.commit()
    out = tools.patterns(test_db, {"days": 30})
    assert out["totals"]["applied"] == 4 and out["totals"]["acknowledged"] == 3 and out["totals"]["ack_pct"] == 75
    ages = {g["group"]: g["applied"] for g in out["by_posting_age"]}
    assert ages == {"<24h": 1, "1-3d": 1, "3-7d": 1, "older": 1}
    assert [g["group"] for g in out["by_posting_age"]] == ["<24h", "1-3d", "3-7d", "older"]
    res = {g["group"]: (g["applied"], g["interviews"], g["rejections"], g["replies"]) for g in out["by_resume"]}
    assert res == {"Full-stack & AI": (2, 1, 0, 1), "Backend": (2, 0, 1, 1)}
    spons = {g["group"]: g["applied"] for g in out["by_sponsor_record"]}
    assert spons == {"likely": 2, "unlikely": 1, "unknown": 1}
    assert api_client.get("/api/patterns", params={"days": 30}).json()["totals"]["applied"] == 4
    assert tools.insights(test_db, {"since_days": 30})["acknowledged"] == 3
