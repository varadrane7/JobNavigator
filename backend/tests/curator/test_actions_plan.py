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
    task = q["outreach"][0]
    assert task["company"] == "Stripe" and task["job_id"] == str(j.id)
    assert task["team"] == "Payments Platform" and "Python" in task["keywords"]
    lead = _call(test_db, "add_lead", {"name": "Hiring Manager", "company": "Stripe", "job_id": str(j.id),
                                       "status": "requested", "agent": "muse"})
    done = _call(test_db, "complete_outreach", {"task_id": task["id"], "lead_ids": [lead["id"]], "note": "HM found"})
    assert done["status"] == "done" and done["lead_ids"] == [lead["id"]]
    assert _call(test_db, "muse_queue")["totals"]["outreach"] == 0


def test_outreach_leaves_out_agencies_and_unnamed_companies(test_db):
    from backend.curator.actions import no_direct_employer
    why = lambda company, text="": no_direct_employer(Job(company=company, description=text))
    assert why("Acme Staffing") and why("Kforce Inc") and why("Stealth Startup") and why("")
    assert why("Wilson Brown", "Our client is a Series A startup") and why("Cloud Reboot", "A role for our client, a US fintech")
    assert why("Acme", "You build tools for our client-facing teams and our clients") is None
    assert why("NA-KD") is None and why("Stripe", "Join the Payments team") is None


def test_outreach_keeps_the_best_fit_of_each_day_and_closes_the_rest_in_the_upkeep(test_db):
    from backend.curator import plan
    put_setting(test_db, "outreach_jobs_per_day", "2")
    for name, fit in (("Low", 70), ("Best", 95), ("Mid", 85), ("Worked", 60)):
        j = _job(test_db, company=name, best_cv_score=fit)
        test_db.add(Application(job_id=j.id, status="applied"))
        test_db.commit()
    agency = _job(test_db, company="Acme Staffing", best_cv_score=99)
    test_db.add(Application(job_id=agency.id, status="applied"))
    test_db.commit()
    names = lambda: [t["company"] for t in _call(test_db, "muse_queue")["outreach"]]
    assert names() == ["Best", "Mid"]
    assert test_db.query(ActionItem).filter(ActionItem.status == "open").count() == 5      # a read closes nothing
    worked = test_db.query(ActionItem).join(Job, Job.id == ActionItem.job_id).filter(Job.company == "Worked").one()
    _call(test_db, "complete_outreach", {"task_id": str(worked.id), "skip": True})
    assert names() == ["Best"]                                       # a task Muse did takes one of the day's places
    assert plan.scorecard_numbers(test_db)["outreach_waiting"] == 1
    assert plan.daily_upkeep(test_db)["outreach_trimmed"] == 3
    assert names() == ["Best"] and plan.daily_upkeep(test_db)["outreach_trimmed"] == 0
    results = {r for (r,) in test_db.query(ActionItem.result).filter(ActionItem.result.like("Not queued: %"))}
    assert results == {"Not queued: staffing agency", "Not queued: outside the best 2 jobs of the day"}
    put_setting(test_db, "outreach_jobs_per_day", "0")
    assert names() == ["Best"]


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
                                        "attachments": ["a.pdf"]})
    test_db.commit()
    text, kb = actions.ask_message(actions.row(test_db, item))
    assert "&lt;b&gt;" in text and "attach: a.pdf" in text
    assert [b["callback_data"][:8] for b in kb["inline_keyboard"][0]] == ["askdone_", "asksnz_" + str(item.id)[0]]


def _apply_ask(db, job, **kw):
    return _call(db, "ask_varad", {"kind": "apply", "text": "Fresh and a strong fit", "job_id": str(job.id), **kw})


def test_an_apply_ask_needs_an_unapplied_job_and_is_not_duplicated(test_db):
    from backend.connector import tools
    with pytest.raises(tools.ToolError, match="needs a job_id"):
        tools.call(test_db, "ask_varad", {"kind": "apply", "text": "x"}, True)
    j = _job(test_db)
    assert _apply_ask(test_db, j)["id"] == _apply_ask(test_db, j)["id"]
    assert test_db.query(ActionItem).filter(ActionItem.kind == "apply").count() == 1
    marked, has_app = _job(test_db, company="B", status="applied"), _job(test_db, company="C")
    test_db.add(Application(job_id=has_app.id, status="rejected"))
    test_db.commit()
    for job in (marked, has_app):
        with pytest.raises(tools.ToolError, match="already has an application"):
            _apply_ask(test_db, job)


def test_a_reused_apply_ask_is_not_sent_to_telegram_twice(test_db, monkeypatch):
    from backend.curator import actions
    pushed = []

    def push(db, item):
        pushed.append(item.id)
        item.tg_chat_id, item.tg_message_id = "42", 7
        db.commit()
        return True
    monkeypatch.setattr(actions, "push_ask_sync", push)
    j = _job(test_db)
    assert _apply_ask(test_db, j)["sent_to_telegram"] is True
    assert _apply_ask(test_db, j)["sent_to_telegram"] is False
    assert len(pushed) == 1


def test_an_apply_ask_message_has_applied_skip_and_snooze(test_db):
    from backend.curator import actions
    j = _job(test_db, apply_url="https://acme.example/apply/1")
    r = _apply_ask(test_db, j)
    text, kb = actions.ask_message(r)
    assert "Apply now" in text and "Acme · Software Engineer" in text and "https://acme.example/apply/1" in text
    (buttons,) = kb["inline_keyboard"]
    assert [b["callback_data"] for b in buttons] == [f"applied_{j.id}", f"skip_{j.id}", actions.CB_SNOOZE + r["id"]]
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons)


@pytest.mark.asyncio
@pytest.mark.parametrize("button, status, result, apps", [("applied_", "applied", "applied", 1), ("skip_", "skip", "skipped", 0)])
async def test_the_apply_ask_buttons_change_the_job_and_close_the_ask(test_db, button, status, result, apps):
    from backend.notifier import telegram as tg
    j = _job(test_db, status="skip")            # closes even when the status was that already
    ask_id = _apply_ask(test_db, j)["id"]
    for _ in range(2):                          # a second tap changes nothing
        await tg.handle_callback(f"{button}{j.id}")
    test_db.expire_all()
    item = test_db.query(ActionItem).filter(ActionItem.kind == "apply").one()
    assert (str(item.id), item.status, item.result) == (ask_id, "done", result)
    assert test_db.get(Job, j.id).status == status
    assert test_db.query(Application).filter(Application.job_id == j.id).count() == apps


def test_applying_by_another_route_closes_a_snoozed_apply_ask(api_client, test_db):
    j, other = _job(test_db), _job(test_db, company="Other")
    ask = _apply_ask(test_db, j)
    _apply_ask(test_db, other)
    _call(test_db, "resolve_ask", {"ask_id": ask["id"], "action": "snooze"})
    assert api_client.patch(f"/api/jobs/{j.id}", json={"status": "applied"}).status_code == 200
    test_db.expire_all()
    left = test_db.query(ActionItem).filter(ActionItem.kind == "apply", ActionItem.status != "done").all()
    assert [i.job_id for i in left] == [other.id]


def test_an_agent_closing_an_apply_ask_does_not_mark_the_job_applied(test_db):
    j = _job(test_db)
    done = _call(test_db, "resolve_ask", {"ask_id": _apply_ask(test_db, j)["id"], "action": "done", "agent": "muse"})
    test_db.expire_all()
    assert done["status"] == "done" and test_db.get(Job, j.id).status == "new"
    assert test_db.query(Application).count() == 0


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
    assert raise_app_follow_ups(test_db, today) == []                # the jobs' own outreach is still open
    test_db.query(ActionItem).filter(ActionItem.kind == "outreach").update({"status": "done"})
    test_db.commit()
    new = raise_app_follow_ups(test_db, today)
    test_db.commit()
    # round 1 for A; B is in round 2's window but never had a first, so nothing (no flood on the first run)
    assert [i.dedupe_key.rsplit(":", 1)[1] for i in new] == ["1"] and new[0].job_id == j1.id
    assert new[0].owner == "muse"                                    # never Varad's to find someone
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
         posted_at=now - timedelta(hours=60), external_id="o")                       # older: after the fresh
    _job(test_db, company="Ancient", title="SWE", loc_country="US", best_cv_score=99,
         posted_at=now - timedelta(days=8), external_id="an")                       # past 7 days
    _job(test_db, company="Far", title="SWE", loc_country="DE", best_cv_score=99, posted_at=now, external_id="f")
    _job(test_db, company="Low", title="SWE", loc_country="US", best_cv_score=60, posted_at=now, external_id="l")
    test_db.add(Resume(name="Varad Rane - Fintech", is_base=True))
    test_db.commit()
    actions.create_ask(test_db, {"kind": "send_resume", "text": "Send the résumé to Asha"})
    test_db.commit()
    text, kb = plan.morning_plan(test_db, today=date(2026, 12, 6), now=now)       # a Sunday
    assert text.index("Goldman Sachs") < text.index("Acme")
    assert text.index("Acme") < text.index("Old") and "60h" not in text and "2d <i>older</i>" in text
    assert "(2 fresh + 1 older" in text
    assert "Ancient" not in text and "Far" not in text and "Low" not in text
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


# ── REST: asks, the curator switch, Undo of Applied ─────────────────────────

def test_rest_create_and_list_asks(api_client, test_db):
    j = _job(test_db)
    ask = {"kind": "send_email", "text": "Email Asha the résumé", "job_id": str(j.short_id or j.id),
           "attachments": ["cv.pdf"], "agent": "muse"}
    r = api_client.post("/api/actions", json=ask)                    # an agent's email needs a recipient
    assert r.status_code == 422 and "recipient" in r.json()["detail"]
    ask["draft"] = {"to": ["asha@acme.example"], "subject": "Hello", "body": "Hi"}
    r = api_client.post("/api/actions", json=ask)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "open" and body["agent"] == "muse" and body["company"] == "Acme"
    assert api_client.post("/api/actions", json={"kind": "fax", "text": "x"}).status_code == 422
    assert api_client.post("/api/actions", json={"kind": "other", "text": "x", "job_id": "999999"}).status_code == 404
    listed = api_client.get("/api/actions", params={"status": "open"}).json()
    assert listed["total"] == 1 and listed["asks"][0]["id"] == body["id"]
    api_client.post(f"/api/actions/{body['id']}/resolve", json={"action": "done"})
    assert api_client.get("/api/actions").json()["total"] == 0
    assert api_client.get("/api/actions", params={"status": "done"}).json()["total"] == 1


def test_today_says_the_curator_is_off(api_client, test_db):
    # the daily curator pick run was removed: Today always gets curator_on False
    assert api_client.get("/api/curator/today").json()["curator_on"] is False


def test_undoing_applied_takes_back_the_untouched_outreach_task(test_db):
    j = _job(test_db)
    a = Application(job_id=j.id, status="applied")
    test_db.add(a)
    test_db.commit()
    assert test_db.query(ActionItem).filter(ActionItem.kind == "outreach").count() == 1
    test_db.delete(a)
    test_db.commit()
    assert test_db.query(ActionItem).filter(ActionItem.kind == "outreach").count() == 0


def test_muse_over_rest_queue_and_complete(api_client, test_db):
    j = _job(test_db, company="Stripe", description="Join the Payments Platform team.")
    test_db.add(Application(job_id=j.id, status="applied"))
    test_db.commit()
    q = api_client.get("/api/muse/queue").json()
    task = q["outreach"][0]
    assert task["company"] == "Stripe" and "invites" in q and "follow_ups_due" in q
    lead = api_client.post("/api/contacts", json={"name": "HM", "company": "Stripe", "job_id": str(j.id),
                                                  "status": "requested", "agent": "muse"}).json()
    lead_id = (lead[0] if isinstance(lead, list) else lead)["id"]
    r = api_client.post(f"/api/muse/outreach/{task['id']}/complete", json={"lead_ids": [lead_id], "note": "HM"})
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["lead_ids"] == [lead_id]
    assert api_client.get("/api/muse/queue").json()["totals"]["outreach"] == 0
    assert api_client.post("/api/muse/outreach/not-an-id/complete", json={}).status_code == 404


def test_companies_with_no_sponsor_record_come_last(test_db):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "80")
    test_db.commit()
    now = datetime.now(timezone.utc)
    _job(test_db, company="Maven", title="SWE", loc_country="US", best_cv_score=95, posted_at=now,
         h1b_verdict="unlikely", external_id="m")
    _job(test_db, company="Spons", title="SWE", loc_country="US", best_cv_score=85, posted_at=now,
         h1b_verdict="likely", external_id="s")
    _job(test_db, company="Unk", title="SWE", loc_country="US", best_cv_score=82, posted_at=now, external_id="u")
    _job(test_db, company="Nope", title="SWE", loc_country="US", best_cv_score=90, posted_at=now,
         h1b_verdict="unlikely", external_id="n")
    assert [j.company for j in plan.apply_list(test_db, now=now)] == ["Spons", "Unk", "Maven", "Nope"]


def test_sponsors_first_then_easy_apply_after_other_links(test_db):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "80")
    test_db.commit()
    now = datetime.now(timezone.utc)
    _job(test_db, company="EasySpons", loc_country="US", best_cv_score=95, posted_at=now, h1b_verdict="likely",
         link_kind="easy_apply", url="https://www.linkedin.com/jobs/view/1", external_id="es")
    _job(test_db, company="DirectSpons", loc_country="US", best_cv_score=85, posted_at=now,
         h1b_verdict="possible", link_kind="direct", external_id="ds")
    _job(test_db, company="EasyUnk", loc_country="US", best_cv_score=99, posted_at=now, link_kind="easy_apply",
         url="https://www.linkedin.com/jobs/view/2", external_id="eu")
    _job(test_db, company="BoardUnk", loc_country="US", best_cv_score=81, posted_at=now, h1b_verdict="unknown",
         url="https://www.indeed.com/viewjob?jk=3", external_id="bu")
    _job(test_db, company="DirectNo", loc_country="US", best_cv_score=99, posted_at=now, h1b_verdict="unlikely",
         link_kind="direct", external_id="dn")
    assert [(j.company, j.link_kind) for j in plan.apply_list(test_db, now=now)] == [
        ("DirectSpons", "direct"), ("EasySpons", "easy_apply"), ("BoardUnk", "board"), ("EasyUnk", "easy_apply"),
        ("DirectNo", "direct")]


def test_the_apply_list_skips_agencies_and_globally_excluded_companies(test_db):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "80")
    put_setting(test_db, "company_exclude_global", json.dumps(["Globex, Inc."]))
    test_db.commit()
    now = datetime.now(timezone.utc)
    for i, name in enumerate(["Acme Staffing", "Insight Global Recruiting", "Jobgether", "Dice", "Apex Talent Solutions",
                              "Smith Search Group", "GLOBEX", "Real Co", "Recruitly"]):
        _job(test_db, company=name, loc_country="US", best_cv_score=90, posted_at=now, external_id=f"a{i}")
    assert sorted(j.company for j in plan.apply_list(test_db, now=now)) == ["Real Co", "Recruitly"]
    assert plan.AGENCY_RE.search("TEKsystems Recruiters")
    assert not plan.AGENCY_RE.search("Diced Labs")


def test_the_apply_list_stops_at_the_days_target_instead_of_refilling(test_db):
    from backend.curator import plan
    put_setting(test_db, "nag_apply_target", "2")
    for i in range(2):
        j = _job(test_db, title=f"Done {i}", company=f"Co{i}")
        test_db.add(Application(job_id=j.id))
    test_db.commit()
    assert plan.remaining_today(test_db) == (2, 2, 0)
    assert plan.remaining_today(test_db, more=5) == (2, 2, 5)


def test_older_jobs_fill_the_list_only_when_too_few_are_fresh(test_db, api_client):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "70")
    put_setting(test_db, "nag_apply_target", "3")
    test_db.commit()
    now = datetime.now(timezone.utc)
    _job(test_db, company="Fresh", title="SWE", loc_country="US", best_cv_score=75, posted_at=now - timedelta(hours=3),
         external_id="fr")
    _job(test_db, company="Older", title="SWE", loc_country="US", best_cv_score=95,
         posted_at=now - timedelta(days=3), external_id="ol")
    _job(test_db, company="OlderBlocked", title="SWE", loc_country="US", best_cv_score=96,
         posted_at=now - timedelta(days=2, hours=2), description="We are unable to sponsor visas for this role.", external_id="ob")
    _job(test_db, company="OlderNoSponsor", title="SWE", loc_country="US", best_cv_score=99,
         posted_at=now - timedelta(days=4), h1b_verdict="unlikely", external_id="on")
    _job(test_db, company="TooOld", title="SWE", loc_country="US", best_cv_score=99,
         posted_at=now - timedelta(days=9), external_id="to")
    rows = plan.apply_list_rows(test_db, now=now)
    assert [(j.company, o) for j, o in rows] == [("Fresh", False), ("Older", True), ("OlderNoSponsor", True)]
    assert [(j.company, o) for j, o in plan.apply_list_rows(test_db, limit=1, now=now)] == [("Fresh", False)]
    apply = api_client.get("/api/plan/today").json()["apply"]
    assert [(j["company"], j.get("older")) for j in apply] == [("Fresh", None), ("Older", True), ("OlderNoSponsor", True)]


def test_at_most_three_roles_per_company(test_db):
    from backend.curator import plan
    put_setting(test_db, "fit_score_threshold", "70")
    test_db.commit()
    now = datetime.now(timezone.utc)
    for i in range(5):
        _job(test_db, company="Big Co", title=f"SWE {i}", loc_country="US", best_cv_score=90 - i, posted_at=now,
             external_id=f"b{i}")
    _job(test_db, company="Small", title="SWE", loc_country="US", best_cv_score=80, posted_at=now, external_id="s")
    names = [j.title for j in plan.apply_list(test_db, now=now)]
    assert names == ["SWE 0", "SWE 1", "SWE 2", "SWE"]
    # three applications to the company already (any casing / spacing of its name): none of its jobs is listed
    for i in range(3):
        j = _job(test_db, company="BIG  co", title=f"Applied {i}", status="applied", external_id=f"ap{i}")
        test_db.add(Application(job_id=j.id))
    test_db.commit()
    assert [j.company for j in plan.apply_list(test_db, now=now)] == ["Small"]
