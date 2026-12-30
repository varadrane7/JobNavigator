"""The two agents' work queues: muse_queue (LinkedIn and outreach) and duet_queue (email and scheduling).

They are read often by agents that are always on, so they hold only what changes: short rows, no instruction
text unless `guide` is asked for. Hiring-post leads come first: they answer far more often than anyone else.
Both only read.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_

from backend.models.db import ActionItem, ActivityLog, Application, Contact, EmailThread, Interview, Job, QuarantinedProfile, utcnow
from backend.tz import local_now, local_today

CHECKIN_CHARS = 700
MAX_NEW_LEADS = 10
MAX_SUSPECTS = 5
DEFAULT_TASKS = 6
# The searches of one outreach task, in order. No plain engineers (cold peers rarely answer), and the hiring manager's
# is a post search (post_searches).
FIND_ORDER = ("recruiter", "alum", "ex_colleague")
INTERVIEW_DAYS = 14

# LinkedIn content searches for "we're hiring" posts by the people who hire, per résumé lane
POST_QUERIES = {
    "Full-stack/AI": ('"my team is hiring" full stack engineer', '"we\'re hiring" AI engineer', '"I\'m hiring" full stack',
                      '"join my team" software engineer AI', '"looking for" "full stack engineer" startup'),
    "Backend": ('"I\'m hiring" backend engineer', '"my team is hiring" software engineer', '"we\'re hiring" backend python',
                '"join my team" backend engineer', '"looking for" "backend engineer" DM me'),
    "Fintech/Banks": ('"we\'re hiring" software engineer fintech', '"my team is hiring" engineer payments',
                      '"I\'m hiring" software engineer trading', '"join my team" engineer banking',
                      '"looking for" software engineer fintech'),
    "Forward-deployed/Platform": ('hiring "forward deployed engineer"', '"I\'m hiring" platform engineer AI',
                                  '"we\'re hiring" "forward deployed"', '"my team is hiring" platform engineer',
                                  '"founding engineer" hiring New York'),
    # people who offer to refer: by Dec 2026, 4 of the 10 contacted had answered
    "Referral offers": ('"happy to refer" software engineer', '"I can refer" engineer hiring',
                        '"DM me" referral software engineer', '"open to referring" engineer',
                        '"refer you" "software engineer" hiring'),
}


def post_searches(now: Optional[datetime] = None) -> list:
    """One search per lane, moving to the lane's next query every hour. Pure."""
    from backend.curator.linkedin_people import posts_url
    now = now or local_now()
    turn = now.date().toordinal() * 24 + now.hour
    return [{"lane": lane, "query": qs[turn % len(qs)],
             "url": _short_url(posts_url(qs[turn % len(qs)], date_posted="past-24h"))}
            for lane, qs in POST_QUERIES.items()]


def _short_url(url: str) -> str:
    return url.replace("origin=FACETED_SEARCH&", "").replace("&origin=FACETED_SEARCH", "")


def _short(text, n: int) -> Optional[str]:
    text = " ".join(str(text or "").split())
    return (text[:n - 1].rstrip() + "…" if len(text) > n else text) or None


def last_checkin(db, *agents) -> Optional[str]:
    """The newest journal note (log_note) of the agent, cut short."""
    for r in (db.query(ActivityLog).filter(ActivityLog.type == "journal")
              .order_by(ActivityLog.created_at.desc()).limit(100).all()):
        if str((r.details or {}).get("by") or "").strip().lower() in agents:
            return f"{r.created_at.date().isoformat()}: {_short(r.message, CHECKIN_CHARS)}"
    return None


def _is(agent_name, *agents) -> bool:
    return str(agent_name or "").strip().lower() in agents


def _handoffs(db, owner: str) -> list:
    from backend.curator import actions
    return [{"id": str(i.id), "from": i.agent, "text": _short(i.text, 400),
             "lead_id": str(i.lead_id) if i.lead_id else None, "job_id": str(i.job_id) if i.job_id else None,
             "link": i.link} for i in actions.open_items(db, owner, kinds=(actions.HANDOFF,))]


def _lead(c: Contact, step: Optional[str] = None) -> dict:
    return {"id": str(c.id), "name": c.name, "company": c.company, "title": _short(c.title, 60),
            "audience": c.audience, "url": c.linkedin_url, "step": step}


def _due_step(c: Contact, sched) -> str:
    from backend.curator import followups, sequence
    if c.status == "new":
        return "send the DM after your comment"
    info = followups.info(c, sched=sched)
    if info and info.get("due"):
        return info["label"]
    stage = sequence.stage_of(c)
    return stage["label"] if stage else c.status


def _find(db, job: Job, team: Optional[str], aff) -> list:
    from backend.curator import sequence
    if not job.company:
        return []
    plan = [p for p in sequence.people_plan(db, job.company, job.title or "", team, aff) if p["audience"] in FIND_ORDER]
    plan.sort(key=lambda p: FIND_ORDER.index(p["audience"]))
    return [{"who": p["audience"], "url": _short_url(p["url"])} for p in plan]


def muse_queue(db, limit: int = DEFAULT_TASKS, guide: bool = False) -> dict:
    from backend.curator import actions, audience, email_threads, followups, invites, quarantine, sequence
    now = datetime.now(timezone.utc)
    post_first = lambda c: not sequence.is_post_lead(c)
    suspects = (db.query(QuarantinedProfile).filter(QuarantinedProfile.state == quarantine.SUSPECT)
                .order_by(QuarantinedProfile.created_at).all())
    unverified = {q.slug for q in suspects}
    fresh = [c for c in db.query(Contact).filter(
        Contact.status == "new", or_(Contact.message_stage.is_(None), Contact.message_stage != sequence.COMMENTED))
        .order_by(*invites.due_order(db)).all() if quarantine.slug_of(c.linkedin_url) not in unverified]
    fresh.sort(key=post_first)
    since = utcnow() - timedelta(days=sequence.REFERRAL_WINDOW_DAYS)

    def workable(c):
        """A pending request cannot be messaged on LinkedIn, someone only emailed is the email agent's, and an old
        reply with no job has nothing to follow up."""
        if c.status in ("new", "requested") or (c.status == "messaged" and c.invited_on is None and c.id in emailed):
            return False
        if c.status != "replied":
            return True
        at = c.last_action_at if c.last_action_at is None or c.last_action_at.tzinfo else c.last_action_at.replace(tzinfo=timezone.utc)
        return at is not None and at >= since and (c.job_id is None or c.message_stage == sequence.REFERRAL_ASKED)
    emailed = {i.lead_id for i in actions.sent_items(db, email_threads.LOOKBACK_DAYS) if i.lead_id}
    today, sched = local_today(), followups.schedule(db)
    # filtered before any cut: due_leads' daily limit would be used up by the people left out here
    due = [c for c in db.query(Contact).filter(Contact.status.in_(("connected", "messaged", "replied")))
           .order_by(*invites.due_order(db)).all() if workable(c) and followups.is_due(c, today, sched)]
    due += [c for c in db.query(Contact).filter(Contact.status == "new", Contact.message_stage == sequence.COMMENTED).all()
            if (sequence.dm_due_at(c) or now) <= now]
    # an accepted request waits for its first message, then the follow-ups, then the older conversations
    due.sort(key=lambda c: ({"connected": 0, "new": 0, "messaged": 1}.get(c.status, 2), post_first(c)))
    referrals = [c for c in db.query(Contact).filter(Contact.status == "replied", Contact.job_id.isnot(None),
                                                     Contact.last_action_at >= since)
                 .order_by(Contact.last_action_at.desc()).all() if c.message_stage != sequence.REFERRAL_ASKED]
    tasks, _ = actions.split_outreach(db)
    company = actions.open_items(db, actions.MUSE, kinds=(actions.APP_FOLLOW_UP,))
    asks = [i for i in actions.open_items(db, actions.VARAD) if _is(i.agent, "muse")]
    handoffs = _handoffs(db, actions.MUSE)
    aff = audience.load_affiliations(db)
    jobs = {j.id: j for j in db.query(Job).filter(
        Job.id.in_({t.job_id for t in tasks[:limit] + company[:limit] if t.job_id})).all()}

    def job_bits(t):
        job = jobs.get(t.job_id)
        return {"id": str(t.id), **({"job_id": str(job.id), "no": job.short_id, "company": job.company,
                                     "title": _short(job.title, 80)} if job is not None else {})}

    def outreach(t):
        job = jobs.get(t.job_id)
        hints = actions.jd_hints(job.description, limit=4) if job is not None else {}
        return {**job_bits(t), **hints, "find": _find(db, job, hints.get("team"), aff) if job is not None else []}

    out = {"last_checkin": last_checkin(db, "muse"), "invites": invites.budget(db), "post_searches": post_searches(),
           "new_leads": [{**_lead(c), "post": sequence.is_post_lead(c) or None, "why": _short(c.why, 100)}
                         for c in fresh[:MAX_NEW_LEADS]],
           "follow_ups_due": [_lead(c, _due_step(c, sched)) for c in due[:limit]],
           "referral_asks_due": [_lead(c) for c in referrals[:limit]],
           "outreach": [outreach(t) for t in tasks[:limit]],
           "company_follow_ups": [{**job_bits(t), "round": 2 if (t.dedupe_key or "").endswith(":2") else 1,
                                   "known_people": actions.known_people(db, jobs.get(t.job_id), limit=3)}
                                  for t in company[:limit]],
           "suspects": [{"slug": q.slug, "name": q.name, "reason": _short(q.reason, 120), "related_to": q.related_to}
                        for q in suspects[:MAX_SUSPECTS]],
           "handoffs": handoffs[:limit],
           "asks_open": {"count": len(asks), "ids": [str(i.id) for i in asks[:5]]},
           "totals": {"new_leads": len(fresh), "requests_pending": db.query(Contact).filter(Contact.status == "requested").count(), "follow_ups_due": len(due), "referral_asks_due": len(referrals),
                      "outreach": len(tasks), "company_follow_ups": len(company), "suspects": len(suspects),
                      "handoffs": len(handoffs)}}
    if guide:
        out["guide"] = {"sequence": sequence.STAGES, "outreach": actions.OUTREACH_TEXT,
                        **({"hiring_posts": sequence.COMMENT_PLAY_TEXT} if sequence.comment_play_on(db) else {})}
    return out


def _thread(db, t: EmailThread) -> dict:
    from backend.curator import email_threads
    r = email_threads.row(db, t)
    return {k: r[k] for k in ("id", "gmail_thread_id", "subject", "from_name", "from_email", "company", "category", "state",
                              "next_step", "due_on", "last_at")} | {"summary": _short(r["summary"], 300)}


def duet_queue(db, limit: int = 10) -> dict:
    from backend.curator import actions, email_threads
    now = datetime.now(timezone.utc)
    needs = email_threads.query(db, state="needs_reply").all()
    overdue = email_threads.overdue(db).order_by(None).order_by(EmailThread.due_on, EmailThread.id).all()
    due = email_threads.follow_ups_due(db)
    drafts = [i for i in actions.open_items(db, actions.VARAD, kinds=("send_email",)) if i.draft]
    handoffs = _handoffs(db, actions.DUET)
    coming = (db.query(Interview, Job).join(Application, Application.id == Interview.application_id)
              .join(Job, Job.id == Application.job_id)
              .filter(Interview.when_at >= now, Interview.when_at <= now + timedelta(days=INTERVIEW_DAYS),
                      or_(Interview.status.is_(None), Interview.status != "done"))
              .order_by(Interview.when_at).all())

    def age_days(item):
        at = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=timezone.utc)
        return (now - at).days
    return {"last_checkin": last_checkin(db, "claude-duet", "duet"),
            "needs_reply": [_thread(db, t) for t in needs[:limit]],
            "waiting_overdue": [_thread(db, t) for t in overdue[:limit]],
            "follow_ups_due": [{"ask_id": r["id"], "to": r["to"], "subject": r["subject"], "company": r["company"],
                                "sent_at": r["sent_at"], "follow_ups_sent": r["follow_ups_sent"],
                                "due": r["follow_up_due"]} for r in due[:limit]],
            "interviews": [{"id": str(iv.id), "application_id": str(iv.application_id),
                            "when": iv.when_at.isoformat(), "what": iv.what, "company": job.company,
                            "title": job.title, "has_prep": bool((iv.prep or "").strip())} for iv, job in coming[:limit]],
            "drafts_open": [{"id": str(i.id), "to": i.draft.get("to"), "subject": i.draft.get("subject"),
                             "age_days": age_days(i)} for i in drafts[:limit]],
            "handoffs": handoffs[:limit],
            "totals": {"needs_reply": len(needs), "waiting_overdue": len(overdue), "follow_ups_due": len(due),
                       "interviews": len(coming), "drafts_open": len(drafts), "handoffs": len(handoffs)}}
