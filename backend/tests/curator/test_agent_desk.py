"""The agents' desk: quarantined profiles, email drafts and threads, résumés made for hiring posts, sent-email
follow-ups, the two queues, the outreach history and the approval screens' endpoints."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from backend.accounts.context import use_account
from backend.models.db import (ActionItem, ActivityLog, Application, Contact, EmailThread, HiringPost, Job, JobRun,
                               Persona, QuarantinedProfile, Resume, TracerLink)
from backend.tests.curator.test_mailer import fake_smtp, smtp_env  # noqa: F401 (fixtures)
from backend.tests.r4_support import client  # noqa: F401 (fixture)
from backend.tests.test_connector import _bearer, _call as _mcp
from backend.tests.test_mt_auth import browser, owner  # noqa: F401 (fixtures)
from backend.tests.test_pick_tailoring import BANK, BASE
from backend.tz import local_today

JANE = "https://www.linkedin.com/in/jane-doe"
POST = {"post_url": "https://www.linkedin.com/posts/jane-doe_hiring-activity-1", "text": "Hiring a backend engineer. Go, SQL.",
        "author_name": "Jane Doe", "author_url": JANE, "email": "jane@acme.example"}


def _call(db, name, args=None):
    from backend.connector import tools
    return json.loads(tools.call(db, name, args or {}, True))


def _refused(db, name, args) -> str:
    from backend.connector.tools import ToolError, call
    with pytest.raises(ToolError) as e:
        call(db, name, args, True)
    db.rollback()
    return str(e.value)


def _events(db):
    return [(r.details or {}).get("what") for r in db.query(ActivityLog).filter(ActivityLog.type == "outreach")
            .order_by(ActivityLog.created_at, ActivityLog.id).all()]


def _bases(db):
    db.add_all([Resume(name=n, is_base=True, json_data=BASE) for n in ("Full-stack & AI", "Backend")])
    db.commit()


def _sent(db, to="hm@acme.example", days_ago=8, **kw):
    """An email that went out from the app `days_ago` days ago."""
    draft = {"to": [to], "cc": [], "subject": "Backend role", "body": "Hi", "attachments": [],
             "message_id": "<first@me.example>", **kw.pop("draft", {})}
    lead = db.query(Contact).filter(Contact.email == to).first() or Contact(name="Hiring Manager", email=to, status="new")
    db.add(lead)
    db.flush()
    item = ActionItem(owner="varad", kind="send_email", status="done", text="x", draft=draft, result="Sent: x",
                      lead_id=lead.id, done_at=datetime.now(timezone.utc) - timedelta(days=days_ago), **kw)
    db.add(item)
    db.commit()
    return item


# ── quarantine ───────────────────────────────────────────────────────────────

def test_quarantine_needs_evidence_blocks_the_person_and_closes_what_is_open(test_db):
    lead = _call(test_db, "add_lead", {"name": "Jane Doe", "linkedin_url": JANE + "/", "email": "jane@acme.example"})
    post = _call(test_db, "add_hiring_post", POST)
    ask = _call(test_db, "ask_varad", {"kind": "reply_decision", "text": "Answer Jane?", "lead_id": lead["id"]})
    _call(test_db, "draft_email", {"to": ["Jane@acme.example"], "subject": "s", "body": "b"})
    assert "evidence" in _refused(test_db, "quarantine", {"linkedin_url": JANE, "state": "quarantined", "reason": "sells"})
    assert test_db.query(QuarantinedProfile).count() == 0
    flagged = _call(test_db, "quarantine", {"linkedin_url": "https://linkedin.com/in/Jane-Doe?x=1", "reason": "sells"})
    assert (flagged["slug"], flagged["state"]) == ("jane-doe", "suspect")
    assert _call(test_db, "add_lead", {"name": "Jane Doe", "linkedin_url": JANE})["verify_first"] == "sells"
    _call(test_db, "quarantine", {"linkedin_url": JANE, "state": "quarantined", "evidence": "charges a fee", "agent": "muse"})
    test_db.expire_all()
    assert test_db.query(Contact).one().status == "skip" and test_db.query(HiringPost).one().status == "skipped"
    closed = test_db.query(ActionItem).filter(ActionItem.kind == "reply_decision").one()
    assert test_db.query(ActionItem).filter(ActionItem.status == "open").count() == 0
    assert str(closed.id) == ask["id"] and closed.status == "done" and closed.result == "quarantined: sells"
    for name, args in (("add_lead", {"name": "Jane D", "linkedin_url": JANE}), ("add_hiring_post", POST),
                       ("draft_email", {"to": ["JANE@acme.example"], "subject": "s", "body": "b"}),
                       ("draft_email", {"to": ["x@y.example"], "subject": "s", "body": "b", "post_id": post["id"]})):
        assert "quarantined: sells" in _refused(test_db, name, args), name
    # a second look does not lift it; clearing does, and restores nothing
    assert _call(test_db, "quarantine", {"linkedin_url": JANE, "state": "suspect"})["state"] == "quarantined"
    _call(test_db, "quarantine", {"linkedin_url": JANE, "state": "cleared"})
    test_db.expire_all()
    assert test_db.query(Contact).one().status == "skip"
    assert _call(test_db, "add_lead", {"name": "Jane Doe", "linkedin_url": JANE})["already_a_lead"]


def test_the_owner_may_quarantine_with_his_reason_alone(api_client, test_db):
    row = _call(test_db, "quarantine", {"linkedin_url": JANE})
    url = f"/api/quarantine/{row['id']}"
    assert api_client.patch(url, json={"state": "quarantined"}).status_code == 422
    r = api_client.patch(url, json={"state": "quarantined", "reason": "résumé seller"})
    assert r.status_code == 200 and r.json()["evidence"] == "résumé seller"
    assert api_client.get("/api/quarantine", params={"state": "quarantined"}).json()["total"] == 1
    assert api_client.patch(url, json={"state": "cleared"}).json()["state"] == "cleared"
    assert api_client.get("/api/quarantine", params={"state": "nope"}).status_code == 422


# ── drafts ───────────────────────────────────────────────────────────────────

def test_a_draft_needs_a_recipient_and_is_not_repeated(test_db):
    _bases(test_db)
    assert "recipient" in _refused(test_db, "draft_email", {"subject": "s", "body": "b"})
    assert "recipient" in _refused(test_db, "ask_varad", {"kind": "send_email", "text": "Email them"})
    first = _call(test_db, "draft_email", {"to": ["a@b.example"], "subject": "Hi", "body": "{resume_link}", "agent": "duet"})
    assert first["resume"]["name"] == "Backend" and first["resume"]["state"] == "ready" and first["status"] == "open"
    assert first["id"] in _refused(test_db, "draft_email", {"to": ["A@b.example"], "subject": "Again", "body": "b"})
    changed = _call(test_db, "update_draft", {"ask_id": first["id"], "body": "New {resume_link}"})
    assert changed["draft"]["body"] == "New {resume_link}" and changed["draft"]["subject"] == "Hi"
    assert "resume is none" in _refused(test_db, "draft_email", {"to": ["c@d.example"], "subject": "s", "resume": "none",
                                                                 "body": "{resume_link}"})
    assert _events(test_db) == ["email_drafted"]


def test_a_changed_draft_takes_the_buttons_off_its_old_telegram_message(test_db):
    from backend.curator import actions
    ask = _call(test_db, "draft_email", {"to": ["a@b.example"], "subject": "Hi", "body": "b"})
    item = test_db.query(ActionItem).filter(ActionItem.kind == "send_email").one()
    item.tg_chat_id, item.tg_message_id = "42", 7
    test_db.commit()
    actions.edit_draft(test_db, item, {"body": "c"})
    actions.retire_message(test_db, item)
    (edit,) = test_db.info[actions.EDITS_KEY].values()
    assert (edit["chat_id"], edit["message_id"]) == ("42", 7) and item.tg_message_id is None
    assert str(item.id) == ask["id"]
    test_db.rollback()
    test_db.info.pop(actions.EDITS_KEY, None)


def test_reply_headers_cannot_be_set_through_the_draft(test_db):
    from backend.curator import actions
    with pytest.raises(actions.ActionError):
        actions.create_ask(test_db, {"kind": "send_email", "text": "x", "draft": {
            "to": ["a@b.co"], "subject": "s", "body": "b", "in_reply_to": "<x@y>"}})


# ── threads and follow-ups ───────────────────────────────────────────────────

def test_log_email_upserts_by_thread_and_a_new_message_reopens_it(api_client, test_db):
    args = {"gmail_thread_id": "t1", "gmail_message_id": "m1", "message_id": "<m1@x.example>", "from_email": "r@x.example",
            "subject": "Role", "category": "recruiter", "agent": "claude-duet"}
    one = _call(test_db, "log_email", args)
    assert one["state"] == "needs_reply" and one["id"]
    r = api_client.patch(f"/api/emails/threads/{one['id']}", json={"state": "waiting", "due_on": local_today().isoformat()})
    assert r.status_code == 200, r.text
    assert api_client.patch(f"/api/emails/threads/{one['id']}", json={"state": "nope"}).status_code == 422
    q = _call(test_db, "duet_queue")                      # snoozed until today: it needs attention again
    assert [t["id"] for t in q["waiting_overdue"]] == [one["id"]] and q["totals"]["needs_reply"] == 0
    test_db.expire_all()
    again = _call(test_db, "log_email", {"gmail_thread_id": "t1", "gmail_message_id": "m2"})
    assert again["id"] == one["id"] and again["state"] == "needs_reply" and again["subject"] == "Role"
    assert test_db.query(EmailThread).one().message_id is None          # the old message's id is not the new one's
    assert "state" in _refused(test_db, "log_email", {"gmail_thread_id": "t1", "state": "nope"})
    assert _events(test_db) == ["email_received", "email_received"]
    assert _call(test_db, "list_emails", {"query": "role"})["total"] == 1


def test_the_thread_row_names_the_company(api_client, test_db):
    job = Job(external_id="c1", company="Acme", title="SWE", url="https://acme.example/1")
    test_db.add(job)
    test_db.commit()
    _call(test_db, "log_email", {"gmail_thread_id": "t1", "job_id": str(job.id)})
    assert api_client.get("/api/emails/threads").json()["threads"][0]["company"] == "Acme"


def test_a_sent_email_is_followed_up_twice_then_left(api_client, test_db):
    from backend.curator import email_threads
    first = _sent(test_db, days_ago=20)
    due = email_threads.follow_ups_due(test_db)
    assert [d["id"] for d in due] == [str(first.id)]
    second = _sent(test_db, days_ago=10, draft={"reply_to_ask": str(first.id)})
    due = email_threads.follow_ups_due(test_db)
    assert [(d["id"], d["follow_ups_sent"]) for d in due] == [(str(second.id), 1)]
    _sent(test_db, days_ago=9, draft={"reply_to_ask": str(second.id)})
    assert email_threads.follow_ups_due(test_db) == []                    # two follow-ups, then stop
    rows = api_client.get("/api/emails/sent", params={"days": 30}).json()["sent"]
    assert [r["follow_ups_sent"] for r in rows] == [2, 1, 0] and not any(r["answered"] for r in rows)


def test_someone_only_emailed_is_not_in_the_linkedin_follow_ups(test_db):
    from datetime import timedelta
    long_ago = local_today() - timedelta(days=8)
    item = _sent(test_db)
    lead = test_db.query(Contact).filter(Contact.id == item.lead_id).one()
    lead.status, lead.contacted_on = "messaged", long_ago
    test_db.add(Contact(name="On LinkedIn", status="messaged", invited_on=long_ago, contacted_on=long_ago))
    test_db.commit()
    assert [d["name"] for d in _call(test_db, "muse_queue")["follow_ups_due"]] == ["On LinkedIn"]


def test_an_email_about_no_one_known_is_not_followed_up(test_db):
    from backend.curator import email_threads
    item = _sent(test_db)
    item.lead_id = None
    test_db.commit()
    assert email_threads.follow_ups_due(test_db) == []


def test_an_answer_or_an_open_draft_stops_the_follow_up(test_db):
    from backend.curator import email_threads
    item = _sent(test_db)
    assert len(_call(test_db, "duet_queue")["follow_ups_due"]) == 1
    reply = _call(test_db, "draft_email", {"reply_to_ask": str(item.id), "body": "Any news?"})
    assert reply["draft"]["to"] == ["hm@acme.example"] and reply["draft"]["subject"] == "Re: Backend role"
    assert reply["draft"]["in_reply_to"] == "<first@me.example>"
    assert email_threads.follow_ups_due(test_db) == []
    test_db.query(ActionItem).filter(ActionItem.status == "open").delete()
    test_db.commit()
    _call(test_db, "log_email", {"gmail_thread_id": "t9", "from_email": "HM@acme.example"})
    assert email_threads.follow_ups_due(test_db) == []
    assert email_threads.sent_rows(test_db)[0]["answered"] is True
    assert "email_answered" in _events(test_db)


# ── queues, tasks, history ───────────────────────────────────────────────────

def test_muse_queue_stays_small_and_puts_post_leads_first(test_db):
    test_db.add(Persona(id=1, resume_content={"education": [{"school": "New Jersey Institute of Technology"}],
                                              "experience": [{"title": "SE", "company": "Oldco Securities", "date": "2022"}]}))
    for i in range(7):
        job = Job(external_id=f"q{i}", company=f"Company Number {i}", title="Senior Software Engineer, Payments Platform",
                  url=f"https://x.example/{i}", description="Join the Payments Platform team. Python, Kafka, AWS, Go.")
        test_db.add(job)
        test_db.flush()
        test_db.add(Application(job_id=job.id, status="applied"))
        test_db.add(Contact(name=f"Person {i}", company=f"Company Number {i}", status="new", score=90,
                            next_action_at=local_today(), linkedin_url=f"https://www.linkedin.com/in/person-{i}"))
    test_db.add(Contact(name="Poster", status="new", lead_kind="hiring_post", score=1))
    test_db.commit()
    q = _call(test_db, "muse_queue")
    assert q["new_leads"][0]["name"] == "Poster" and q["totals"]["outreach"] == 7 and len(q["outreach"]) == 6
    assert len(q["post_searches"]) == 3 and all("past-24h" in s["url"] and "date_posted" in s["url"] for s in q["post_searches"])
    assert len(json.dumps(_call(test_db, "muse_queue", {"limit": 7}), separators=(",", ":")).encode()) < 8000


def test_post_searches_move_on_every_hour():
    from backend.connector import queues
    at = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    assert queues.post_searches(at) == queues.post_searches(at)
    assert queues.post_searches(at) != queues.post_searches(at + timedelta(hours=1))


def test_company_follow_ups_carry_known_people_and_close_without_asking_varad(test_db):
    job = Job(external_id="f1", company="Acme", title="SWE", url="https://acme.example/1")
    test_db.add(job)
    test_db.commit()
    item = ActionItem(owner="muse", kind="app_follow_up", status="open", text="Follow up", job_id=job.id)
    test_db.add_all([item, Contact(name="Known", company="acme", email="k@acme.example", status="messaged")])
    test_db.commit()
    (row,) = _call(test_db, "muse_queue")["company_follow_ups"]
    assert row["known_people"][0]["name"] == "Known" and row["known_people"][0]["email"] == "k@acme.example"
    done = _call(test_db, "complete_task", {"task_id": str(item.id), "skip": True, "agent": "muse"})
    assert done["status"] == "done" and done["result"] == "nobody found"
    assert _call(test_db, "list_asks")["total"] == 0


def test_a_handoff_waits_in_the_other_agents_queue(test_db):
    made = _call(test_db, "handoff", {"to_agent": "duet", "text": "Email Sam", "agent": "muse"})
    assert [h["id"] for h in _call(test_db, "duet_queue")["handoffs"]] == [made["id"]]
    assert _call(test_db, "muse_queue")["totals"]["handoffs"] == 0
    _call(test_db, "complete_task", {"task_id": made["id"], "agent": "duet"})
    assert _call(test_db, "duet_queue")["totals"]["handoffs"] == 0
    ask = _call(test_db, "ask_varad", {"kind": "other", "text": "Decide"})
    assert "not a task" in _refused(test_db, "complete_task", {"task_id": ask["id"]})


def test_every_step_is_in_the_history_once(api_client, test_db):
    lead = _call(test_db, "add_lead", {"name": "Pat", "company": "Acme", "status": "requested", "agent": "muse"})
    _call(test_db, "add_lead", {"name": "Pat", "company": "Acme", "status": "requested"})            # nothing new
    _call(test_db, "update_lead", {"lead_id": lead["id"], "status": "connected", "agent": "muse"})
    for status in ("messaged", "messaged", "replied"):
        assert api_client.patch(f"/api/contacts/{lead['id']}", json={"status": status}).status_code == 200
    ask = _call(test_db, "ask_varad", {"kind": "other", "text": "Decide", "agent": "muse"})
    for _ in range(2):
        api_client.post(f"/api/actions/{ask['id']}/resolve", json={"action": "done"})
    (day,) = api_client.get("/api/outreach/history", params={"lane": "people"}).json()["days"]
    assert day["date"] == local_today().isoformat()
    assert day["counts"] == {"added": 1, "invited": 1, "connected": 1, "messaged": 1, "replied": 1, "ask_done": 1}
    assert api_client.get("/api/outreach/history", params={"lane": "email"}).json()["days"] == []
    assert _call(test_db, "history", {"days": 1})["days"][0]["counts"] == day["counts"]


# ── through the MCP server ───────────────────────────────────────────────────

@pytest.fixture
def model(monkeypatch):
    """The tailoring model, page count and scorer, mocked."""
    import backend.analyzer.llm_client as llm
    import backend.api.routes_resumes as rr
    state = {"fail": False}

    async def reply(*a, **k):
        if state["fail"]:
            raise RuntimeError("model down")
        return {"text": json.dumps({"summary_id": "sum-be", "bullet_ids": ["fw-b.a", "k-a.a"], "project_ids": ["p-x.a"],
                                    "jd_terms": ["Go"]}), "provider": "fake", "model": "m"}

    async def one_page(*a, **k):
        return 1

    async def scores(*a, **k):
        return {"base": 70, "tailored": 74, "recommend": "tailored", "depth": "light"}
    monkeypatch.setattr(llm, "call_tailor_llm", reply)
    monkeypatch.setattr(rr, "_html_page_count", one_page)
    monkeypatch.setattr(rr, "_score_base_and_tailored", scores)
    return state


def _execute(browser, headers, calls):
    out, failed = _mcp(browser, headers, "execute", {"agent": "claude-duet", "calls": calls})
    assert not failed and not [r for r in out if "error" in r], out
    return [r["result"] for r in out]


def _approval(browser):
    (row,) = browser.get("/api/approvals").json()["emails"]
    return row


def _finished(browser):
    for _ in range(100):
        row = _approval(browser)
        if row["resume"]["state"] != "making":
            return row
        time.sleep(0.05)
    raise AssertionError("the résumé was never made")


def _post_draft(browser, headers):
    return _execute(browser, headers, [
        {"op": "add_hiring_post", "args": POST},
        {"op": "add_lead", "args": {"name": "Jane Doe", "linkedin_url": JANE, "kind": "hiring_post"}},
        {"op": "draft_email", "args": {"post_id": "$0.id", "lead_id": "$1.id", "subject": "Backend role",
                                       "body": "Hi Jane, my résumé: {resume_link}", "why": "Jane is hiring"}}])


def _seed_resumes(db, account_id):
    with use_account(account_id):
        db.add(Persona(resume_bank=BANK, contact={"name": "Sam Rivera"}))
        _bases(db)


def test_a_post_without_a_company_gets_its_own_resume_named_after_the_author(browser, test_db, owner, model, smtp_env,
                                                                             fake_smtp):
    _seed_resumes(test_db, owner.id)
    post, lead, ask = _post_draft(browser, _bearer(test_db, owner, "write"))
    assert ask["draft"]["to"] == ["jane@acme.example"] and ask["lead_id"] == lead["id"]
    row = _finished(browser)
    assert row["id"] == ask["id"] and row["post"] == {"id": post["id"], "author": "Jane Doe", "url": post["post_url"]}
    assert row["resume"]["state"] == "ready" and row["resume"]["name"] == "Backend → Jane Doe"
    assert row["resume"]["url"] == f"/resumes/{row['resume']['id']}"
    assert fake_smtp.sent == []                                         # only the user's Send sends
    r = browser.post(f"/api/actions/{ask['id']}/send")
    assert r.status_code == 200, r.text
    (_, _, msg), = fake_smtp.sent
    test_db.expire_all()
    with use_account(owner.id):
        from backend.api.routes_resumes import _resume_download_name
        link = test_db.query(TracerLink).one()
        assert f"/r/{link.token}" in msg.get_content() and "{resume_link}" not in msg.get_content()
        assert str(link.resume_id) == row["resume"]["id"] and link.source_label == "Jane Doe"
        copy = test_db.get(Resume, link.resume_id)
        assert _resume_download_name(test_db, copy).endswith("_Resume_JaneDoe")
        assert copy.json_data["_tailor_context"]["hiring_post_id"] == post["id"]
        assert test_db.query(HiringPost).one().status == "emailed"
        assert test_db.query(ActionItem).filter(ActionItem.kind == "send_email").one().draft["message_id"] == msg["Message-ID"]
        assert _events(test_db) == ["post_added", "added", "email_drafted", "email_sent"]


def test_a_failed_tailoring_sends_the_lanes_base(browser, test_db, owner, model, smtp_env, fake_smtp):
    model["fail"] = True
    _seed_resumes(test_db, owner.id)
    _, _, ask = _post_draft(browser, _bearer(test_db, owner, "write"))
    row = _finished(browser)
    assert row["resume"]["state"] == "failed" and row["resume"]["name"] == "Backend"
    assert browser.post(f"/api/actions/{ask['id']}/send").status_code == 200 and len(fake_smtp.sent) == 1


def test_a_resume_still_being_made_holds_the_send(browser, test_db, owner, model, smtp_env, fake_smtp, monkeypatch):
    from backend.curator import post_resume
    _seed_resumes(test_db, owner.id)
    _, _, ask = _post_draft(browser, _bearer(test_db, owner, "write"))
    _finished(browser)
    test_db.expire_all()
    with use_account(owner.id):
        test_db.query(HiringPost).update({"resume_id": None})
        test_db.commit()
        assert test_db.query(JobRun).filter(JobRun.job_type == "tailor_resume").count() == 1
    monkeypatch.setattr(post_resume, "making", lambda key: key.startswith("post:"))
    assert _approval(browser)["resume"]["state"] == "making"
    r = browser.post(f"/api/actions/{ask['id']}/send")
    assert r.status_code == 422 and "still being made" in r.json()["detail"] and fake_smtp.sent == []


def test_a_reply_goes_out_in_its_thread(browser, test_db, owner, smtp_env, fake_smtp):
    thread, ask = _execute(browser, _bearer(test_db, owner, "write"), [
        {"op": "log_email", "args": {"gmail_thread_id": "t1", "message_id": "<q@x.example>", "references": "<p@x.example>",
                                     "from_email": "sam@x.example", "subject": "Backend role"}},
        {"op": "draft_email", "args": {"thread_id": "$0.id", "body": "Tuesday works.", "why": "Sam asks for times"}}])
    row = _approval(browser)
    assert row["id"] == ask["id"] and row["thread"] == {"id": thread["id"], "subject": "Backend role"}
    assert browser.get("/api/emails/threads").json()["threads"][0]["state"] == "needs_varad"
    assert browser.post(f"/api/actions/{ask['id']}/send").status_code == 200
    (_, _, msg), = fake_smtp.sent
    assert msg["To"] == "sam@x.example" and msg["Subject"] == "Re: Backend role"
    assert msg["In-Reply-To"] == "<q@x.example>" and msg["References"] == "<p@x.example> <q@x.example>"
    sent = browser.get("/api/emails/threads").json()["threads"][0]
    assert sent["state"] == "waiting" and sent["due_on"] > local_today().isoformat()


def test_a_thread_without_its_message_id_asks_gmail_and_sends_without_one(browser, test_db, owner, smtp_env, fake_smtp,
                                                                          monkeypatch):
    from backend.curator import email_threads
    seen = []

    async def fetch(ref):
        seen.append(ref)
        return {"message_id": "<got@x.example>", "references": None} if ref == "m1" else {}
    monkeypatch.setattr(email_threads, "_fetch_headers", fetch)
    headers = _bearer(test_db, owner, "write")
    for n in ("m1", "m2"):
        _, ask = _execute(browser, headers, [
            {"op": "log_email", "args": {"gmail_thread_id": n, "gmail_message_id": n, "from_email": f"{n}@x.example",
                                         "subject": "Hi"}},
            {"op": "draft_email", "args": {"thread_id": "$0.id", "body": "Yes."}}])
        assert browser.post(f"/api/actions/{ask['id']}/send").status_code == 200
    assert seen == ["m1", "m2"]
    assert [m["In-Reply-To"] for _, _, m in fake_smtp.sent] == ["<got@x.example>", None]
