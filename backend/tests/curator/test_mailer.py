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


class FakeIMAP:
    """imaplib.IMAP4_SSL stand-in: records APPENDs to the Sent folder, never touches the network."""
    appended: list = []
    fail = False

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        if FakeIMAP.fail:
            import imaplib
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    def append(self, mailbox, flags, date_time, message):
        FakeIMAP.appended.append((self.host, self.port, mailbox, flags, message))
        return "OK", [b"APPEND completed"]


@pytest.fixture
def fake_smtp(monkeypatch):
    import imaplib
    FakeSMTP.sent, FakeSMTP.fail = [], False
    FakeIMAP.appended, FakeIMAP.fail = [], False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeIMAP)
    for k in ("IMAP_HOST", "IMAP_PORT", "SENT_FOLDER"):
        monkeypatch.delenv(k, raising=False)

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
                                   "lead_id": str(lead.id), "draft": d, "agent": "muse" if d["to"] else None})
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


def test_a_sent_email_is_copied_to_the_sent_folder_and_listed(api_client, test_db, smtp_env, fake_smtp):
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy)
    body = api_client.post(f"/api/actions/{item.id}/send").json()
    assert body["sent_copy"] == {"saved": True, "folder": "Sent Messages"}
    (host, port, mailbox, flags, raw), = FakeIMAP.appended
    assert (host, port, mailbox, flags) == ("imap.mail.me.com", 993, '"Sent Messages"', "(\\Seen)")
    assert b"Subject: Backend Engineer referral" in raw
    sent = api_client.get("/api/plan/today").json()["sent"]
    assert [(s["to"], s["subject"], s["company"], s["sent_copy"]) for s in sent] == [
        (["asha@acme.example"], "Backend Engineer referral", "Acme Corp", True)]


def test_a_failed_sent_copy_does_not_fail_the_send(api_client, test_db, smtp_env, fake_smtp):
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy)
    FakeIMAP.fail = True
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 200, r.text
    assert r.json()["sent_copy"]["saved"] is False and len(fake_smtp.sent) == 1
    test_db.expire_all()
    done = test_db.get(ActionItem, item.id)
    assert done.status == "done" and "no copy in Sent Messages" in done.result
    assert api_client.get("/api/plan/today").json()["sent"][0]["sent_copy"] is False


def test_a_draft_without_to_waits_for_one(api_client, test_db, smtp_env, fake_smtp):
    from backend.curator import actions
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy, to=[])
    assert item.draft["to"] == []
    text, kb = actions.ask_message(actions.row(test_db, item))
    assert all(not b["callback_data"].startswith(actions.CB_SEND) for b in kb["inline_keyboard"][0])
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 422 and "no recipient" in r.json()["detail"]
    assert api_client.post(f"/api/actions/{item.id}/send", json={"to": ["nope"]}).status_code == 422
    assert fake_smtp.sent == []
    r = api_client.post(f"/api/actions/{item.id}/send", json={"to": ["hm@acme.example"]})
    assert r.status_code == 200 and r.json()["to"] == ["hm@acme.example"]
    (_, _, msg), = fake_smtp.sent
    assert msg["To"] == "hm@acme.example"


def test_fill_markers_block_sending_until_the_draft_is_edited(api_client, test_db, smtp_env, fake_smtp):
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy, body="Hi Asha, I enjoyed [FILL: topic].")
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 422 and "[FILL:" in r.json()["detail"] and fake_smtp.sent == []
    r = api_client.patch(f"/api/actions/{item.id}/draft", json={"body": "Hi Asha, I enjoyed the API talk."})
    assert r.status_code == 200 and r.json()["draft"]["body"].endswith("API talk.")
    assert api_client.patch(f"/api/actions/{item.id}/draft", json={"to": ["bad"]}).status_code == 422
    assert api_client.post(f"/api/actions/{item.id}/send").status_code == 200


def test_resume_link_placeholder_is_filled_at_send(api_client, test_db, smtp_env, fake_smtp):
    """A cold email carries the résumé as a link: {resume_link} becomes the job's public link before it goes out."""
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy, attachments=[], subject="Backend Engineer | Varad Rane",
                body="Hi Asha,\nMy resume: {resume_link}\nThanks!")
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 200, r.text
    (_, _, msg), = fake_smtp.sent
    text = msg.get_body(("plain",)).get_content()
    assert "{resume_link}" not in text and "/r/" in text
    test_db.expire_all()
    assert "{resume_link}" not in test_db.get(Contact, lead.id).last_sent_text
    assert "/r/" in test_db.get(ActionItem, item.id).draft["body"]


def test_unknown_placeholders_block_sending(api_client, test_db, smtp_env, fake_smtp):
    job, app, lead, copy = _setup(test_db)
    item = _ask(test_db, job, lead, copy, body="Hi {first_name}, thanks!")
    r = api_client.post(f"/api/actions/{item.id}/send")
    assert r.status_code == 422 and "{first_name}" in r.json()["detail"] and fake_smtp.sent == []
