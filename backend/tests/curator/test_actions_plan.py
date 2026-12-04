"""Ask Varad, the applied -> outreach queue, application follow-ups, the course follow-up cadence and the
morning plan / scorecard texts (curator/actions.py, curator/plan.py, curator/followups.py)."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from backend.accounts.settings import put_setting
from backend.models.db import ActionItem, Application, Contact, Job, Resume
from backend.tz import day_start, local_today


def _job(db, **kw):
    j = Job(external_id=kw.pop("external_id", f"x-{kw.get('company', 'Acme')}-{kw.get('title', 'SWE')}"),
            company=kw.pop("company", "Acme"), title=kw.pop("title", "Software Engineer"),
            url=kw.pop("url", "https://acme.example/jobs/1"), status=kw.pop("status", "new"), **kw)
    db.add(j)
    db.commit()
    return j


def _call(db, name, args=None):
    from backend.connector import tools
    return json.loads(tools.call(db, name, args or {}, True))


# ── applied -> outreach task ────────────────────────────────────────────────

def test_a_new_applied_application_queues_one_outreach_task(test_db):
    j = _job(test_db, description="Join the Payments Platform team. Python, Kafka and AWS; Python again.")
    test_db.add(Application(job_id=j.id, status="applied"))
    test_db.commit()
    tasks = test_db.query(ActionItem).filter(ActionItem.kind == "outreach").all()
    assert len(tasks) == 1 and tasks[0].owner == "muse" and tasks[0].job_id == j.id
    assert tasks[0].account_id is not None
    # a second application to the same job (or the same one saved again) does not queue another
    test_db.add(Application(job_id=j.id, status="applied"))
    test_db.commit()
    assert test_db.query(ActionItem).filter(ActionItem.kind == "outreach").count() == 1


def test_moving_an_application_to_applied_queues_it_and_other_statuses_do_not(test_db):
    j = _job(test_db)
    a = Application(job_id=j.id, status="interview")
    test_db.add(a)
    test_db.commit()
    assert test_db.query(ActionItem).count() == 0
    a.status = "applied"
    test_db.commit()
    assert test_db.query(ActionItem).filter(ActionItem.kind == "outreach").count() == 1


def test_muse_queue_shows_the_task_with_hints_and_complete_outreach_links_leads(test_db):
    j = _job(test_db, company="Stripe", description="You will join the Payments Platform team. Python, Kafka, AWS.")
    test_db.add(Application(job_id=j.id, status="applied"))
    test_db.commit()
    q = _call(test_db, "muse_queue")
    task = q["outreach_tasks"]["tasks"][0]
    assert task["company"] == "Stripe" and task["job_url"] == j.url
    assert task["team"] == "Payments Platform" and "Python" in task["keywords"]
    lead = _call(test_db, "add_lead", {"name": "Hiring Manager", "company": "Stripe", "job_id": str(j.id),
                                       "status": "requested", "agent": "muse"})
    done = _call(test_db, "complete_outreach", {"task_id": task["id"], "lead_ids": [lead["id"]], "note": "HM found"})
    assert done["status"] == "done" and done["lead_ids"] == [lead["id"]]
    assert _call(test_db, "muse_queue")["outreach_tasks"]["total"] == 0


# ── Ask Varad ───────────────────────────────────────────────────────────────

def test_ask_varad_list_snooze_and_done(test_db):
    j = _job(test_db)
    a = _call(test_db, "ask_varad", {"kind": "send_resume", "text": "Send your résumé to Asha", "job_id": str(j.id),
                                     "resume": "Backend", "attachments": ["Varad_Rane_Backend.pdf"],
                                     "link": "https://www.linkedin.com/messaging/thread/1", "agent": "muse"})
    assert a["status"] == "open" and a["sent_to_telegram"] is False      # no chat in the test install
    assert _call(test_db, "list_asks")["total"] == 1
    s = _call(test_db, "resolve_ask", {"ask_id": a["id"], "action": "snooze"})
    assert s["status"] == "snoozed" and s["snoozed_until"] == (local_today() + timedelta(days=1)).isoformat()
    assert _call(test_db, "list_asks")["total"] == 0                     # back tomorrow
    d = _call(test_db, "resolve_ask", {"ask_id": a["id"], "action": "done", "note": "sent"})
    assert d["status"] == "done" and d["result"] == "sent"


def test_ask_varad_refuses_a_bad_kind_and_a_missing_text(test_db):
    from backend.connector import tools
    with pytest.raises(tools.ToolError, match="kind must be"):
        tools.call(test_db, "ask_varad", {"kind": "send_file", "text": "x"}, True)
    with pytest.raises(tools.ToolError, match="Missing"):
        tools.call(test_db, "ask_varad", {"kind": "other"}, True)


def test_ask_tools_need_update_access(test_db):
    from backend.connector import tools
    names = {t["name"] for t in tools.listing(False)}
    assert {"list_asks", "muse_queue"} <= names and not {"ask_varad", "resolve_ask", "complete_outreach"} & names


@pytest.mark.asyncio
async def test_the_telegram_buttons_resolve_an_ask(test_db):
    from backend.curator import actions
    from backend.notifier import telegram as tg
    item = actions.create_ask(test_db, {"kind": "other", "text": "Decide"})
    test_db.commit()
    assert await tg.handle_callback(actions.CB_SNOOZE + str(item.id)) == "Snoozed until tomorrow"
    test_db.expire_all()
    assert test_db.get(ActionItem, item.id).status == "snoozed"
    assert await tg.handle_callback(actions.CB_DONE + str(item.id)) == "Done ✓"
    test_db.expire_all()
    assert test_db.get(ActionItem, item.id).status == "done"
    assert await tg.handle_callback(actions.CB_DONE + "not-a-uuid") == "Unknown action"


def test_an_ask_message_has_done_and_snooze_buttons(test_db):
    from backend.curator import actions
    item = actions.create_ask(test_db, {"kind": "send_email", "text": "Email the recruiter <b>",
                                        "attachments": ["a.pdf"], "agent": "muse"})
    test_db.commit()
    text, kb = actions.ask_message(actions.row(test_db, item))
    assert "&lt;b&gt;" in text and "attach: a.pdf" in text
    assert [b["callback_data"][:8] for b in kb["inline_keyboard"][0]] == ["askdone_", "asksnz_" + str(item.id)[0]]


# ── application follow-ups ──────────────────────────────────────────────────

def test_business_days():
    from backend.curator.actions import business_days
    fri = date(2026, 12, 4)
    assert business_days(fri, fri + timedelta(days=3)) == 1         # Mon
    assert business_days(fri, fri + timedelta(days=7)) == 5
    assert business_days(fri, fri) == 0


def test_app_follow_ups_come_at_5_to_7_and_14_business_days_without_a_reply(test_db):
    from backend.curator.actions import raise_app_follow_ups
    today = date(2026, 12, 4)       # a Friday
    j1, j2, j3 = _job(test_db, company="A"), _job(test_db, company="B"), _job(test_db, company="C")
    ago = lambda d: datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=17)
    test_db.add(Application(job_id=j1.id, status="applied", applied_at=ago(today - timedelta(days=7))))   # 5 bd
    test_db.add(Application(job_id=j2.id, status="applied", applied_at=ago(today - timedelta(days=18))))  # 14 bd
    test_db.add(Application(job_id=j3.id, status="applied", applied_at=ago(today - timedelta(days=7)),
                            last_email_received=datetime.now(timezone.utc)))                               # replied
    test_db.commit()
    new = raise_app_follow_ups(test_db, today)
    test_db.commit()
    # round 1 for A; B is in round 2's window but never had a first, so nothing (no flood on the first run)
    assert [i.dedupe_key.rsplit(":", 1)[1] for i in new] == ["1"] and new[0].job_id == j1.id
    assert raise_app_follow_ups(test_db, today) == []                 # once per round
    # nine business days later A reaches round 2, which replaces the open first one
    later = today + timedelta(days=13)
    second = raise_app_follow_ups(test_db, later)
    test_db.commit()
    assert [i.dedupe_key.rsplit(":", 1)[1] for i in second] == ["2"]
    test_db.refresh(new[0])
    assert new[0].status == "done"


# ── the course cadence ──────────────────────────────────────────────────────

def _course(db):
    put_setting(db, "followup_max", "3")
    put_setting(db, "followup_days", "7,14,21")
    put_setting(db, "followup_close_after_days", "7")
    db.commit()


def test_a_request_logged_by_muse_gets_its_follow_up_dates(test_db):
    from backend.curator import followups
    _course(test_db)
    out = _call(test_db, "add_lead", {"name": "Asha", "company": "Acme", "status": "requested",
                                      "linkedin_url": "https://www.linkedin.com/in/asha", "agent": "muse"})
    c = test_db.get(Contact, __import__("uuid").UUID(out["id"]))
    assert c.next_action_at == local_today() + timedelta(days=7)
    sched = followups.schedule(test_db)
    for n, want in ((1, 14), (2, 21)):
        assert followups.record_sent(c, sched, today=local_today() + timedelta(days=7 * n)) == n
        assert c.next_action_at == local_today() + timedelta(days=want)
    followups.record_sent(c, sched, today=local_today() + timedelta(days=21))
    assert c.next_action_at is None                                   # all three sent: waits, then closes
    assert followups.info(c, local_today() + timedelta(days=28), sched)["closed"]


def test_an_accepted_connection_that_was_messaged_gets_two_follow_ups(test_db):
    from backend.curator import followups
    _course(test_db)
    sched = followups.schedule(test_db)
    c = Contact(name="Ben", company="Acme", linkedin_url="https://www.linkedin.com/in/ben", status="messaged",
                invited_on=local_today() - timedelta(days=3), contacted_on=local_today())
    assert followups.info(c, sched=sched)["of"] == 2
    cold = Contact(name="Cy", company="Acme", status="messaged", contacted_on=local_today())
    assert followups.info(cold, sched=sched)["of"] == 3


# ── morning plan and scorecard ──────────────────────────────────────────────

def test_the_morning_plan_lists_fresh_us_jobs_with_sponsor_lane_and_base_resume(test_db):
    from backend.curator import actions, plan
    put_setting(test_db, "fit_score_threshold", "80")
    test_db.commit()
    now = datetime.now(timezone.utc)
    _job(test_db, company="Goldman Sachs", title="Backend Engineer", loc_country="US", best_cv_score=91,
         posted_at=now - timedelta(hours=5), h1b_verdict="likely", h1b_company_lca_count=1200, external_id="g")
    _job(test_db, company="Acme", title="Full Stack Engineer", loc_country="US", best_cv_score=85,
         posted_at=now - timedelta(hours=2), external_id="a")
    _job(test_db, company="Old", title="SWE", loc_country="US", best_cv_score=99,
         posted_at=now - timedelta(hours=60), external_id="o")                       # too old
    _job(test_db, company="Far", title="SWE", loc_country="DE", best_cv_score=99, posted_at=now, external_id="f")
    _job(test_db, company="Low", title="SWE", loc_country="US", best_cv_score=60, posted_at=now, external_id="l")
    test_db.add(Resume(name="Varad Rane - Fintech", is_base=True))
    test_db.commit()
    actions.create_ask(test_db, {"kind": "send_resume", "text": "Send the résumé to Asha"})
    test_db.commit()
    text, kb = plan.morning_plan(test_db, today=date(2026, 12, 6), now=now)       # a Sunday
    assert text.index("Goldman Sachs") < text.index("Acme")
    assert "Old" not in text and "Far" not in text and "Low" not in text
    assert "H-1B ✓ 1200 LCA" in text and "Fintech/Banks → Varad Rane - Fintech" in text
    assert "Full-stack/AI" in text and "no Full-stack/AI base yet" in text
    assert "Send the résumé to Asha" in text and "weekly review with Claude" in text
    assert kb["inline_keyboard"][0][0]["text"] == "✅ 1"
    weekday, _ = plan.morning_plan(test_db, today=date(2026, 12, 4), now=now)
    assert "weekly review" not in weekday


def test_the_scorecard_counts_today(test_db):
    from backend.curator import plan
    j = _job(test_db)
    test_db.add(Application(job_id=j.id, status="applied", applied_at=day_start(local_today()) + timedelta(hours=1)))
    test_db.add(Contact(name="P", company="A", linkedin_url="l", status="requested", invited_on=local_today(),
                        source="agent:muse"))
    test_db.commit()
    text = plan.scorecard(test_db)
    assert "Applied 1/15" in text and "Connection requests 1/20 (Muse 1)" in text
    assert "Muse outreach waiting 1" in text


def test_lanes():
    from backend.curator.plan import lane
    assert lane(Job(company="JPMorgan Chase", title="Software Engineer")) == "Fintech/Banks"
    assert lane(Job(company="Acme", title="AI Engineer")) == "Full-stack/AI"
    assert lane(Job(company="Acme", title="Software Engineer II")) == "Backend"


def test_jd_hints_match_whole_words_only():
    from backend.curator.actions import jd_hints
    h = jd_hints("Join the Core Ledger team. We value trust and interest in scalable, reactive systems. Python, C++ and Go.")
    assert h["team"] == "Core Ledger"
    assert {"Python", "C++", "Go"} <= set(h["keywords"]) and not {"REST", "Scala", "Rust", "React"} & set(h["keywords"])


def test_the_apply_list_skips_postings_a_visa_holder_cannot_take(test_db):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "70")
    test_db.commit()
    now = datetime.now(timezone.utc)
    _job(test_db, company="NoSponsor", title="SWE", loc_country="US", best_cv_score=95, posted_at=now,
         description="We are unable to sponsor visas for this role.", external_id="ns")
    _job(test_db, company="Citizen", title="SWE", loc_country="US", best_cv_score=94, posted_at=now,
         description="Must be a U.S. citizen with an active security clearance.", external_id="cz")
    _job(test_db, company="Open", title="SWE", loc_country="US", best_cv_score=90, posted_at=now,
         description="Build APIs in Python.", external_id="op")
    names = [j.company for j in plan.apply_list(test_db, now=now)]
    assert names == ["Open"]
