"""Sent today on the plan, editing a resolved ask's Telegram message, /asks, and the interview prep prompt
for Claude desktop (curator/actions.py, notifier/telegram.py, curator/interviews.py). No network: httpx is
replaced by a recorder."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.models.db import ActionItem, Application, Contact, Interview, Job


@pytest.fixture
def bot(monkeypatch):
    """httpx replaced: every post is recorded; sendMessage answers message_id 501, 502, ..."""
    from backend.notifier import telegram as tg
    posted = []

    async def fake_post(url, json=None, **kwargs):
        posted.append({"url": url, "json": json})
        resp = MagicMock()
        resp.status_code = 200
        resp.json = MagicMock(return_value={"ok": True, "result": {"message_id": 500 + len(posted)}})
        return resp

    client = MagicMock()
    client.post = AsyncMock(side_effect=fake_post)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client)
    monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(tg, "resolve_target", lambda: ("42", None))
    monkeypatch.setattr(tg, "feature_on", lambda key: True)
    monkeypatch.setattr(tg, "_own_bot_token", lambda: None)
    return posted


def _job(db, company="Acme", title="Backend Engineer"):
    job = Job(external_id=f"x-{company}-{title}", company=company, title=title, url=f"https://{company}.example/1",
              status="new", description="Build payments APIs in Python.")
    db.add(job)
    db.commit()
    return job


def _ask(db, text="Send the résumé to Dana", **kw):
    item = ActionItem(owner="varad", kind=kw.pop("kind", "send_resume"), status="open", text=text, **kw)
    db.add(item)
    db.commit()
    return item


async def _drain():
    from backend.curator import actions
    for _ in range(5):
        if not actions._EDIT_TASKS:
            return
        await asyncio.gather(*list(actions._EDIT_TASKS))


# ── Sent today ───────────────────────────────────────────────────────────────

def test_the_plan_lists_only_emails_sent_today(test_db):
    from backend.curator import actions
    from backend.tz import day_start
    now = datetime.now(timezone.utc)
    for subject, at in (("today", now), ("yesterday", day_start() - timedelta(hours=2))):
        test_db.add(ActionItem(owner="varad", kind="send_email", status="done", text="x", done_at=at,
                               result="Sent: to dana@acme.example", draft={"to": ["dana@acme.example"], "subject": subject}))
    test_db.commit()
    assert [m["subject"] for m in actions.sent_emails(test_db, today_only=True)] == ["today"]
    assert len(actions.sent_emails(test_db)) == 2         # other callers keep the 14 days


# ── Editing a resolved ask ───────────────────────────────────────────────────

def test_the_edit_text_marks_strikes_and_escapes():
    from backend.curator import actions
    r = {"kind": "send_resume", "status": "done", "text": "Send <b> & tell", "company": "Acme", "title": "SWE",
         "result": None}
    text = actions.ask_edit_text(r)
    assert text.startswith("<b>✅ Done</b>\n<s>Ask Varad · Send résumé\n") and text.endswith("</s>")
    assert "Send &lt;b&gt; &amp; tell" in text and "Job: Acme · SWE" in text
    snoozed = actions.ask_edit_text({**r, "status": "snoozed", "snoozed_until": "2026-12-10"})
    assert snoozed.startswith("<b>💤 Snoozed until Thu Dec 10</b>")
    sent = actions.ask_edit_text({**r, "kind": "send_email", "result": "Sent: hi", "draft": {"to": ["d@a.io"]}})
    assert sent.startswith("<b>📧 Sent to d@a.io</b>")
    closed = actions.ask_edit_text({**r, "result": "closed: the application moved to rejected"})
    assert "<i>closed: the application moved to rejected</i>" in closed
    long = actions.ask_edit_text({**r, "text": "&" * 3000})
    from backend.notifier.telegram import _u16
    assert _u16(long) <= 4096 and long.endswith("</s>")


@pytest.mark.asyncio
async def test_a_pushed_ask_keeps_its_message_id(test_db, bot):
    from backend.curator import actions
    item = _ask(test_db)
    assert await actions.push_ask(test_db, item) is True
    test_db.refresh(item)
    assert (item.tg_chat_id, item.tg_message_id) == ("42", 501)
    assert bot[0]["url"].endswith("/sendMessage")


def test_resolving_from_the_web_edits_the_message_and_drops_the_buttons(test_db, bot):
    from backend.curator import actions
    item = _ask(test_db, tg_chat_id="42", tg_message_id=7)
    actions.resolve(test_db, item, "done")
    assert bot == []                          # nothing before the commit
    test_db.commit()
    (edit,) = bot
    assert edit["url"].endswith("/editMessageText")
    assert edit["json"]["message_id"] == 7 and edit["json"]["chat_id"] == "42"
    assert edit["json"]["text"].startswith("<b>✅ Done</b>") and "Send the résumé to Dana</s>" in edit["json"]["text"]
    assert "reply_markup" not in edit["json"]


def test_applying_to_the_job_edits_the_message_of_its_apply_ask(test_db, bot):
    from backend.models.db import ActivityLog
    job = _job(test_db)
    item = _ask(test_db, kind="apply", job_id=job.id, dedupe_key=f"apply:{job.id}", tg_chat_id="42", tg_message_id=7)
    test_db.add(Application(job_id=job.id, status="applied"))
    test_db.commit()
    (edit,) = bot
    assert edit["json"]["message_id"] == 7 and "<i>applied</i>" in edit["json"]["text"]
    test_db.refresh(item)
    assert item.status == "done"
    logged = [r for r in test_db.query(ActivityLog).all() if (r.details or {}).get("ask_id") == str(item.id)]
    assert len(logged) == 1 and logged[0].account_id == item.account_id


def test_a_rolled_back_resolve_edits_nothing_and_an_ask_without_a_message_neither(test_db, bot):
    from backend.curator import actions
    item = _ask(test_db, tg_chat_id="42", tg_message_id=7)
    actions.resolve(test_db, item, "snooze", days=2)
    test_db.rollback()
    test_db.commit()
    plain = _ask(test_db, text="no message")
    actions.resolve(test_db, plain, "done")
    test_db.commit()
    assert bot == []


def test_a_failing_edit_never_blocks_the_resolve(test_db, monkeypatch):
    from backend.curator import actions
    from backend.notifier import telegram as tg

    async def boom(*a, **kw):
        raise RuntimeError("telegram down")
    monkeypatch.setattr(tg, "_edit_message", boom)
    monkeypatch.setattr(tg, "_own_bot_token", lambda: None)
    item = _ask(test_db, tg_chat_id="42", tg_message_id=7)
    actions.resolve(test_db, item, "done")
    test_db.commit()
    test_db.refresh(item)
    assert item.status == "done"


@pytest.mark.asyncio
async def test_the_snooze_button_edits_the_message_it_was_pressed_on(test_db, bot):
    from backend.notifier import telegram as tg
    from backend.curator import actions
    item = _ask(test_db)                      # pushed before ids were kept: the button's message is used
    reply = await tg.handle_callback(actions.CB_SNOOZE + str(item.id), message_id=99)
    await _drain()
    assert reply == "Snoozed until tomorrow"
    (edit,) = bot
    assert edit["json"]["message_id"] == 99 and "💤 Snoozed until" in edit["json"]["text"]


@pytest.mark.asyncio
async def test_closing_interview_asks_edits_their_messages(test_db, bot):
    from backend.curator import interviews
    job = _job(test_db)
    app = Application(job_id=job.id, status="rejected")
    test_db.add(app)
    test_db.commit()
    _ask(test_db, kind="interview_prep", application_id=app.id, dedupe_key=f"interview_prep:{app.id}:none",
         tg_chat_id="42", tg_message_id=11)
    assert await interviews.run(test_db) == 0
    await _drain()
    (edit,) = bot
    assert edit["json"]["message_id"] == 11 and "moved to rejected" in edit["json"]["text"]


# ── /asks ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_asks_command_lists_the_open_asks_as_a_checklist(test_db, monkeypatch):
    from backend.models.db import get_owner_id
    from backend.notifier import telegram as tg
    owner = get_owner_id(test_db)
    job = _job(test_db, company="Stripe")
    _ask(test_db, text="Send the résumé to Dana", job_id=job.id)
    _ask(test_db, text="Decide <how> to answer " + "x" * 200)
    done = _ask(test_db, text="already done")
    done.status = "done"
    test_db.commit()
    sent = []

    async def send(chat_id, text, reply_markup=None, parse_mode="HTML", token=None):
        sent.append((chat_id, text))
        return True
    monkeypatch.setattr(tg, "_send_message", send)
    monkeypatch.setattr(tg, "household_chat_account", lambda chat_id: owner)
    reply = await tg.handle_message({"chat": {"id": 42}, "text": "/asks"})
    assert sent == [("42", reply)]
    lines = reply.split("\n")
    assert lines[0] == "📋 <b>Open asks · 2</b>"
    assert lines[1] == "1. ☐ Send the résumé to Dana (Stripe)"
    assert lines[2].startswith("2. ☐ Decide &lt;how&gt; to answer") and lines[2].endswith("…")
    monkeypatch.setattr(tg, "household_chat_account", lambda chat_id: tg.NOT_LINKED)
    assert await tg.handle_message({"chat": {"id": 43}, "text": "/asks"}) == tg.NOT_LINKED_TEXT


# ── The interview prep prompt ────────────────────────────────────────────────

def _interviewing(db, when=None, status="interview"):
    job = _job(db)
    app = Application(job_id=job.id, status=status, cv_version_used="Backend")
    db.add(app)
    db.commit()
    iv = None
    if when is not None:
        iv = Interview(application_id=app.id, what="Technical Interview", when_at=when, where_text="Zoom")
        db.add(iv)
    db.add(Contact(name="Dana Lee", title="Engineering Manager", company="Acme", job_id=job.id,
                   kind="hiring_manager", linkedin_url="https://linkedin.com/in/danalee"))
    db.commit()
    return job, app, iv


def test_the_prompt_names_the_interview_and_the_tools(test_db):
    from backend.curator import interviews
    when = datetime.now(timezone.utc) + timedelta(days=2)
    job, app, iv = _interviewing(test_db, when=when)
    prompt = interviews.docs_prompt(test_db, app, job, iv, when, True)
    for part in (str(app.id), str(job.id), "Acme", "Backend Engineer", "Technical Interview", "Zoom", "Backend",
                 "Dana Lee", "https://linkedin.com/in/danalee", "get_application", "get_job", "get_resume",
                 "get_profile", "get_interview_prep", "list_leads", "STAR", "sponsorship", "never invent",
                 "Confirm with Varad", "log_note"):
        assert part in prompt, part
    assert len(prompt) < 3500
    assert "{" not in prompt


def test_the_prompt_template_setting_replaces_it(test_db):
    from backend.accounts.settings import put_setting
    from backend.curator import interviews
    job, app, _ = _interviewing(test_db)
    put_setting(test_db, interviews.PROMPT_SETTING, "Prep {company} {round} for app {application_id} {unknown}")
    test_db.commit()
    prompt = interviews.docs_prompt(test_db, app, job, None, None, False)
    assert prompt == f"Prep Acme interview for app {app.id} {{unknown}}"


def test_the_prompt_ask_comes_at_once_once_and_a_dated_round_replaces_the_undated_one(test_db):
    from backend.curator import interviews
    job, app, _ = _interviewing(test_db)
    (first,) = interviews.raise_docs_asks(test_db)
    assert first.kind == "interview_docs" and first.dedupe_key == f"interview_docs:{app.id}:none"
    assert first.text.startswith("Interview prep prompt for Acme interview") and "Claude desktop" in first.text
    assert "get_application" in first.prompt
    test_db.commit()
    assert interviews.raise_docs_asks(test_db) == []
    iv = Interview(application_id=app.id, what="Onsite", when_at=datetime.now(timezone.utc) + timedelta(days=5))
    test_db.add(iv)
    test_db.commit()
    (dated,) = interviews.raise_docs_asks(test_db)
    test_db.commit()
    test_db.refresh(first)
    assert dated.dedupe_key == f"interview_docs:{app.id}:{iv.id}" and "Onsite on " in dated.text
    assert first.status == "done" and "replaced" in first.result
    # the evening-before prep ask is unchanged: not due two days out
    assert [i.kind for i in interviews.raise_interview_asks(test_db)] == []


def test_adding_an_interview_raises_the_prompt_ask_at_once(api_client, test_db):
    job, app, _ = _interviewing(test_db, status="applied")
    when = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    r = api_client.post(f"/api/applications/{app.id}/interviews", json={"what": "Recruiter screen", "when_at": when})
    assert r.status_code == 201, r.text
    test_db.expire_all()
    items = test_db.query(ActionItem).filter(ActionItem.kind == "interview_docs").all()
    assert len(items) == 1 and "Recruiter screen" in items[0].text and items[0].prompt


def test_moving_to_interview_from_the_connector_raises_it_and_get_application_shows_the_prompt(test_db):
    from backend.connector import tools
    job, app, _ = _interviewing(test_db, status="applied")
    out = tools.update_application(test_db, {"application_id": str(app.id), "status": "interview"})
    assert test_db.query(ActionItem).filter(ActionItem.kind == "interview_docs").count() == 1
    assert str(app.id) in out["interview_prep_prompt"]


def test_the_ask_row_and_telegram_message_carry_the_prompt(test_db):
    from backend.curator import actions, interviews
    _interviewing(test_db)
    (item,) = interviews.raise_docs_asks(test_db)
    test_db.commit()
    r = actions.row(test_db, item)
    assert r["prompt"] == item.prompt
    text, kb = actions.ask_message(r)
    assert "Interview prep prompt" in text and "<pre>" in text and "get_application" in text
    assert [b["text"] for b in kb["inline_keyboard"][0]] == ["✅ Done", "💤 Snooze 1 day"]
