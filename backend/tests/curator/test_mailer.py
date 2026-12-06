"""Sending a send_email ask's draft over SMTP (curator/mailer.py): off until configured, only on an explicit
Send (REST or the two-tap Telegram confirm), PDF résumés named like a download, the ask done only after a send."""
import smtplib

import pytest
from fastapi import Response

from backend.models.db import ActionItem, Application, Contact, Job, Resume


@pytest.fixture
def smtp_env(monkeypatch):
    monkeypatch.setenv("SMTP_USER", "me@icloud.example")
    monkeypatch.setenv("SMTP_PASSWORD", "test-not-a-secret")
    monkeypatch.delenv("SMTP_FROM", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_PORT", raising=False)


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        if FakeSMTP.fail:
            raise smtplib.SMTPRecipientsRefused({"x@y.z": (550, b"no")})
        FakeSMTP.sent.append((self.host, self.port, msg))


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    async def fake_pdf(resume_id, template=None, format=None, db=None):
        return Response(content=b"%PDF-1.4 test", media_type="application/pdf")
    from backend.api import routes_resumes
    monkeypatch.setattr(routes_resumes, "export_pdf", fake_pdf)
    return FakeSMTP


def _setup(db):
    job = Job(external_id="m-1", company="Acme Corp", title="Backend Engineer", url="https://acme.example/1",
              status="applied")
    db.add(job)
    db.commit()
    app = Application(job_id=job.id, status="applied")
    lead = Contact(name="Asha", company="Acme Corp", email="asha@acme.example")
    copy = Resume(name="Backend → Acme", is_base=False, job_id=job.id, json_data={"header": {"name": "Varad Rane"}})
    db.add_all([app, lead, copy])
    db.commit()
    return job, app, lead, copy


def _ask(db, job, lead, copy, **draft):
    from backend.curator import actions
    d = {"to": ["asha@acme.example"], "subject": "Backend Engineer referral", "body": "Hi Asha,\nThanks!",
         "attachments": [str(copy.id)], **draft}
    item = actions.create_ask(db, {"kind": "send_email", "text": "Email Asha the résumé", "job": job,
                                   "lead_id": str(lead.id), "draft": d, "agent": "muse"})
    db.commit()
    return item


def test_the_draft_is_validated_and_stored(test_db):
    from backend.curator import actions
    job, _, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy, to="asha@acme.example; bo@acme.example")
    assert item.draft["to"] == ["asha@acme.example", "bo@acme.example"] and item.draft["cc"] == []
    assert actions.row(test_db, item)["draft"]["subject"] == "Backend Engineer referral"
    for bad in ({"to": "nope", "subject": "s", "body": "b"}, {"to": "a@b.co", "subject": "s"},
                {"to": "a@b.co", "subject": "s", "body": "b", "attachments": ["not-an-id"]},
                {"to": "a@b.co", "subject": "s", "body": "b", "bcc": "x@y.co"}):
        with pytest.raises(actions.ActionError):
            actions.create_ask(test_db, {"kind": "send_email", "text": "x", "draft": bad})
    with pytest.raises(actions.ActionError):
        actions.create_ask(test_db, {"kind": "other", "text": "x", "draft": {"to": "a@b.co", "subject": "s", "body": "b"}})


def test_send_is_off_until_smtp_is_configured(api_client, test_db, monkeypatch, fake_smtp):
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    job, _, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy)
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 503 and "SMTP_PASSWORD" in r.json()["detail"]
    assert fake_smtp.sent == []
    test_db.expire_all()
    assert test_db.get(ActionItem, item.id).status == "open"


def test_send_attaches_the_named_pdf_resolves_and_logs(api_client, test_db, smtp_env, fake_smtp):
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy, cc=["hm@acme.example"])
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "done" and body["attachments"] == ["VaradRane_Resume_AcmeCorp.pdf"]
    (host, port, msg), = fake_smtp.sent
    assert (host, port) == ("smtp.mail.me.com", 587)
    assert msg["To"] == "asha@acme.example" and msg["Cc"] == "hm@acme.example"
    assert msg["From"] == "me@icloud.example" and msg["Subject"] == "Backend Engineer referral"
    files = [p.get_filename() for p in msg.iter_attachments()]
    assert files == ["VaradRane_Resume_AcmeCorp.pdf"]
    assert msg.get_body(("plain",)).get_content().startswith("Hi Asha")
    test_db.expire_all()
    done = test_db.get(ActionItem, item.id)
    assert done.status == "done" and "asha@acme.example" in done.result
    assert "emailed asha@acme.example" in test_db.get(Application, app.id).notes
    assert test_db.get(Contact, lead.id).last_sent_text.startswith("Hi Asha")
    assert api_client.post(f"/api/actions/{item.id}/send").status_code == 422     # already done: no second send
    assert len(fake_smtp.sent) == 1


def test_a_failed_send_leaves_the_ask_open(api_client, test_db, smtp_env, fake_smtp):
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy)
    fake_smtp.fail = True
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 502
    test_db.expire_all()
    assert test_db.get(ActionItem, item.id).status == "open"
    assert not test_db.get(Application, app.id).notes


def test_an_ask_without_a_draft_cannot_be_sent(api_client, test_db, smtp_env, fake_smtp):
    from backend.curator import actions
    item = actions.create_ask(test_db, {"kind": "send_email", "text": "Email someone"})
    test_db.commit()
    assert api_client.post(f"/api/actions/{item.id}/send").status_code == 422
    text, kb = actions.ask_message(actions.row(test_db, item))
    assert all(not b["callback_data"].startswith(actions.CB_SEND) for b in kb["inline_keyboard"][0])


@pytest.mark.asyncio
async def test_telegram_send_needs_a_second_tap(test_db, smtp_env, fake_smtp, monkeypatch):
    from backend.curator import actions
    from backend.notifier import telegram as tg
    job, _, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy)
    text, kb = actions.ask_message(actions.row(test_db, item))
    assert kb["inline_keyboard"][0][0]["callback_data"] == actions.CB_SEND + str(item.id)
    assert "Subject: Backend Engineer referral" in text
    posted = []

    async def fake_send(chat_id, text, reply_markup=None, parse_mode="HTML", token=None):
        posted.append((text, reply_markup))
        return True
    monkeypatch.setattr(tg, "_send_message", fake_send)
    monkeypatch.setattr(tg, "resolve_target", lambda: ("42", None))
    answer = await tg.handle_callback(actions.CB_SEND + str(item.id))
    assert answer == "Confirm: send to asha@acme.example?"
    assert fake_smtp.sent == []                                            # the first tap sends nothing
    (confirm_text, confirm_kb), = posted
    assert "asha@acme.example" in confirm_text
    yes = confirm_kb["inline_keyboard"][0][0]
    assert yes["callback_data"] == actions.CB_SEND_OK + str(item.id) and len(yes["callback_data"]) <= 64
    assert await tg.handle_callback(yes["callback_data"]) == "Sent to asha@acme.example ✓"
    assert len(fake_smtp.sent) == 1
    test_db.expire_all()
    assert test_db.get(ActionItem, item.id).status == "done"
    assert await tg.handle_callback(yes["callback_data"]) == "This ask is already done."
    assert len(fake_smtp.sent) == 1


@pytest.mark.asyncio
async def test_telegram_send_is_off_without_smtp(test_db, monkeypatch, fake_smtp):
    from backend.curator import actions
    from backend.notifier import telegram as tg
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    job, _, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy)
    assert "off" in await tg.handle_callback(actions.CB_SEND_OK + str(item.id))
    assert fake_smtp.sent == []
