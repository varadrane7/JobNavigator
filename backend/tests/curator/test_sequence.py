"""The staged outreach sequence (curator/sequence.py): where a lead is, the proof points from the point bank,
the stage prompts (curator/drafting.py) and what the connector tools tell Muse."""
import json
from datetime import timedelta

from backend.curator import drafting, sequence
from backend.models.db import Contact, Job, Persona, utcnow

BANK = {"points": [
    {"id": "a", "entry": "Oldco", "section": "experience",
     "wordings": [{"id": "a.s", "text": "Built auth for trading APIs used by 2 million customers.", "keywords": ["auth"]}]},
    {"id": "b", "entry": "Oldco", "section": "experience",
     "wordings": [{"id": "b.s", "text": "Cut p95 latency from 237 ms to 145 ms on Kafka consumers.", "keywords": ["Kafka"]}]},
    {"id": "c", "entry": "Oldco", "section": "experience",
     "wordings": [{"id": "c.s", "text": "Raised accuracy from 72% to 93%.", "keywords": []}]},
    {"id": "d", "entry": "Newco", "section": "experience",
     "wordings": [{"id": "d.s", "text": "Wrote clean code without numbers.", "keywords": []}]},
    {"id": "e", "entry": "Newco", "section": "experience",
     "wordings": [{"id": "e.s", "text": "Shipped 10 tool-calling functions.", "keywords": []}]},
], "skills_inventory": [{"name": "Kafka"}]}


def _persona(**kw):
    return Persona(id=1, contact={"first_name": "Sam", "portfolio": "https://sam.example"}, resume_bank=BANK, **kw)


def test_stage_of_follows_the_status():
    st = lambda **kw: sequence.stage_of(Contact(name="P", **kw))
    assert st(status="new")["stage"] == "hook" and st(status="new")["due"]
    assert st(status="requested") == {"stage": "hook", "due": False, "label": sequence.WAITING["requested"]}
    assert st(status="connected")["stage"] == "proof" and st(status="connected")["due"]
    assert not st(status="messaged")["due"]
    assert st(status="replied")["stage"] == "referral" and st(status="replied")["due"]
    assert not st(status="replied", message_stage=sequence.REFERRAL_ASKED)["due"]
    assert st(status="referral") is None and st(status="skip") is None


def test_proof_points_are_quantified_bank_wordings_best_for_the_job_first():
    pts = sequence.proof_points(_persona(), Job(description="We use Kafka every day."))
    assert pts[0].startswith("Cut p95 latency")                     # names the job's skill
    assert "Wrote clean code without numbers." not in pts           # no number, no proof
    assert len(pts) == 3 and sum(p in {w["text"] for x in BANK["points"][:3] for w in x["wordings"]} for p in pts) == 2
    assert sequence.proof_points(None) == [] and sequence.proof_points(Persona(id=1, resume_bank={})) == []


SENDER = drafting.Sender(name="Sam Rivera", first_name="Sam", facts="Name: Sam Rivera")


def test_stage_prompts_carry_proof_and_the_job_link_only_where_they_belong():
    b = drafting.Brief(sender=SENDER, name="Pat Lee", company="Acme", job_title="Engineer",
                       proof=["Cut p95 latency from 237 ms to 145 ms."], job_url="https://acme.example/jobs/1")
    note, message, referral = b.prompt("note"), b.prompt("message"), b.prompt("referral")
    assert "237 ms" not in note and "acme.example" not in note
    assert "stage 1 of 3" in note and "No referral" in note and "15-minute" in note
    assert "237 ms" in message and "stage 2 of 3" in message and "acme.example" not in message
    assert "237 ms" in referral and "https://acme.example/jobs/1" in referral and "referring" in referral
    assert "237 ms" in " ".join(b.inputs()) and "https://acme.example/jobs/1" in b.inputs()   # the fact check sees them
    assert "if there is a role, to be considered" not in drafting.KIND_BLOCKS["email"]


def _call(db, name, args=None):
    from backend.connector import tools
    return json.loads(tools.call(db, name, args or {}, True))


def test_tools_tell_muse_the_stage_and_record_stage_messages(test_db):
    test_db.add(_persona())
    j = Job(external_id="j1", company="Acme", title="Engineer", url="https://acme.example/jobs/1", status="new",
            description="Kafka")
    test_db.add(j)
    test_db.commit()
    c = Contact(name="Pat Lee", company="Acme", status="connected", job_id=j.id)
    test_db.add(c)
    test_db.commit()
    lead = _call(test_db, "get_lead", {"lead_id": str(c.id)})
    assert lead["step"].startswith("2 proof") and lead["next_step"] == sequence.STAGES["proof"]
    assert lead["proof_points"][0].startswith("Cut p95 latency")
    assert "guide" not in _call(test_db, "muse_queue")
    q = _call(test_db, "muse_queue", {"guide": True})
    assert set(q["guide"]["sequence"]) >= {"hook", "proof", "referral"}
    assert any(r["id"] == str(c.id) and r["step"].startswith("2 proof") for r in q["follow_ups_due"])
    # stage 2 sent: the text goes in with the status and is remembered as the text a follow-up refers to
    out = _call(test_db, "update_lead", {"lead_id": str(c.id), "status": "messaged", "message_draft": "Thanks Pat ..."})
    test_db.refresh(c)
    assert c.last_sent_text == "Thanks Pat ..." and out["step"] == sequence.WAITING["messaged"]
    # they answered: the referral ask is due, then recorded
    _call(test_db, "update_lead", {"lead_id": str(c.id), "status": "replied"})
    q = _call(test_db, "muse_queue")
    assert [r["id"] for r in q["referral_asks_due"]] == [str(c.id)]
    _call(test_db, "update_lead", {"lead_id": str(c.id), "referral_asked": True})
    assert _call(test_db, "muse_queue")["totals"]["referral_asks_due"] == 0


def test_referral_asked_needs_a_reply_and_old_replies_are_not_offered(test_db):
    c = Contact(name="Old", company="Acme", status="new")
    test_db.add(c)
    test_db.commit()
    from backend.connector.tools import ToolError, call
    import pytest
    with pytest.raises(ToolError):
        call(test_db, "update_lead", {"lead_id": str(c.id), "referral_asked": True}, True)
    j = Job(external_id="j2", company="Acme", title="E", url="https://a.example/2", status="new")
    test_db.add(j)
    test_db.commit()
    test_db.add(Contact(name="Stale", company="Acme", status="replied", job_id=j.id,
                        last_action_at=utcnow() - timedelta(days=sequence.REFERRAL_WINDOW_DAYS + 1)))
    test_db.commit()
    assert _call(test_db, "muse_queue")["totals"]["referral_asks_due"] == 0


# ── comment-then-DM on hiring posts ──────────────────────────────────────────

def test_comment_then_dm_waits_24_hours_and_leaves_the_invite_plan(test_db):
    from backend.curator import invites
    from backend.tz import local_today
    test_db.add(_persona())
    c = Contact(name="Pat Poster", company="Acme", status="new", lead_kind="hiring_post", found_on=local_today(),
                next_action_at=local_today(), evidence="We're hiring a backend engineer. DM me.")
    test_db.add(c)
    test_db.commit()
    assert [(r["id"], r["post"]) for r in _call(test_db, "muse_queue")["new_leads"]] == [(str(c.id), True)]
    assert c.id in invites.plan(test_db)["send"]
    _call(test_db, "update_lead", {"lead_id": str(c.id), "commented": True, "comment_text": "Interested: I built X."})
    test_db.refresh(c)
    assert c.message_stage == sequence.COMMENTED and c.last_sent_text == "Interested: I built X."
    assert c.id not in invites.plan(test_db)["send"] + invites.plan(test_db)["carried"]
    q = _call(test_db, "muse_queue")
    assert q["totals"]["new_leads"] == 0 and q["totals"]["follow_ups_due"] == 0
    # 24 hours later the DM is due, with a draft from the point bank
    c.last_action_at = utcnow() - timedelta(hours=24, minutes=1)
    test_db.commit()
    due = _call(test_db, "muse_queue")["follow_ups_due"]
    assert [r["id"] for r in due] == [str(c.id)] and "DM" in due[0]["step"]
    row = _call(test_db, "get_lead", {"lead_id": str(c.id)})
    assert row["step"] == "commented; DM due now" and row["commented"] == "Interested: I built X."
    assert "Hi Pat," in row["dm_draft"] and row["proof_points"][0] in row["dm_draft"]
    assert "15 minutes" in row["dm_draft"] and "https://sam.example" in row["dm_draft"]
    # the DM went out: the normal follow-ups take over, remembering the DM as the text sent
    _call(test_db, "update_lead", {"lead_id": str(c.id), "status": "messaged", "message_draft": "Hi Pat, the DM"})
    test_db.refresh(c)
    assert c.last_sent_text == "Hi Pat, the DM" and c.message_stage != sequence.COMMENTED


def test_comment_play_switch_and_only_before_contact(test_db):
    import pytest
    from backend.accounts.settings import put_setting
    from backend.connector.tools import ToolError, call
    c = Contact(name="Pat", company="Acme", status="requested", lead_kind="hiring_post")
    test_db.add(c)
    test_db.commit()
    with pytest.raises(ToolError):
        call(test_db, "update_lead", {"lead_id": str(c.id), "commented": True}, True)
    put_setting(test_db, "hiring_post_comment_dm", "false")
    test_db.commit()
    assert "hiring_post_play" not in _call(test_db, "muse_queue")
    c.status = "new"
    test_db.commit()
    with pytest.raises(ToolError, match="turned off"):
        call(test_db, "update_lead", {"lead_id": str(c.id), "commented": True}, True)


# ── who to look for at a company ─────────────────────────────────────────────

def test_people_plan_puts_alumni_and_ex_colleagues_first_with_facet_urls(test_db):
    from urllib.parse import parse_qs, urlparse
    from backend.curator import audience as aud
    aff = aud.Affiliations(["New Jersey Institute of Technology", "University of Mumbai"], ["Kotak Securities"])
    plan = sequence.people_plan(test_db, "Stripe", "Backend Engineer", "Payments", aff)
    assert [p["audience"] for p in plan] == ["alum", "ex_colleague", "engineer", "recruiter", "hiring_manager"]
    q = lambda u: {k: v[0] for k, v in parse_qs(urlparse(u).query).items()}
    alum, ex, eng, rec, hm = (q(p["url"]) for p in plan)
    assert alum["currentCompany"] == '["2135371"]' and alum["schoolFilter"] == '["165198","15093732"]'
    assert ex["pastCompany"] == '["110647982"]' and "keywords" not in ex
    assert eng["title"] == '"software engineer"' and eng["keywords"] == "Payments" and rec["title"] == '"recruiter"'
    assert "/search/results/content/" in plan[-1]["url"] and hm["authorCompany"] == '["2135371"]'
    assert "only if they posted" in plan[-1]["who"]
    # a company with no known id is named in the keywords; the facets that are known still apply
    unknown = [q(p["url"]) for p in sequence.people_plan(test_db, "Tiny AI", "", None, aff)]
    assert unknown[0]["keywords"] == "Tiny AI" and unknown[0]["schoolFilter"] == '["165198","15093732"]'
    assert "currentCompany" not in unknown[0] and unknown[1]["pastCompany"] == '["110647982"]'


def test_muse_queue_tasks_carry_the_people_plan_and_the_priority_text(test_db):
    from backend.curator import actions
    from backend.models.db import Application
    test_db.add(Persona(id=1, resume_content={"education": [{"school": "New Jersey Institute of Technology"}],
                                              "experience": [{"title": "SE", "company": "Kotak Securities", "date": "2022 - 2024"}]}))
    j = Job(external_id="j3", company="Stripe", title="SWE", url="https://stripe.example/1", status="new")
    test_db.add(j)
    test_db.commit()
    test_db.add(Application(job_id=j.id, status="applied"))
    test_db.commit()
    q = _call(test_db, "muse_queue", {"guide": True})
    text = q["guide"]["outreach"]
    assert text == actions.OUTREACH_TEXT and "alumni" in text and "only if they posted" in text
    assert [p["who"] for p in q["outreach"][0]["find"]] == ["recruiter", "alum", "ex_colleague"]
    assert all(p["url"].startswith("https://www.linkedin.com/search/results/people/?") for p in q["outreach"][0]["find"])

