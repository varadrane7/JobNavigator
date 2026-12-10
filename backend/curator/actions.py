"""Action items: the things the app keeps in front of someone until they are done.

Two queues in one table (`ActionItem`):

* Varad's ("Ask Varad"): steps only the user can take. The LinkedIn agent (Muse) raises them through
  the connector (`ask_varad`): send a résumé to someone, send an email with attachments, decide how to
  answer a reply, or anything else. The app raises one more kind itself: `app_follow_up`, an email
  follow-up on an application with no reply after 5-7 business days, and again after 14. Each new ask is
  pushed to Telegram with Done / Snooze 1 day buttons; open asks show on Today and in the morning plan.
* Muse's: an `outreach` task per application that moves to applied (`queue_outreach_for_flush`, from a
  before_flush listener in models/db.py, so every path counts: dashboard, extension, connector,
  Telegram). Muse lists them with `muse_queue` and closes them with `complete_outreach`, linking the
  leads it created.

A snoozed item is open again on `snoozed_until`. Nothing is deleted; done items keep `result`.
"""
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy import inspect as sa_inspect

from backend.models.db import ActionItem, Application, Contact, Job, utcnow
from backend.tz import local_today

logger = logging.getLogger("jobnavigator.curator.actions")

ASK_KINDS = ("send_resume", "send_email", "reply_decision", "other")
APP_FOLLOW_UP = "app_follow_up"
OUTREACH = "outreach"
VARAD, MUSE = "varad", "muse"
MAX_TEXT = 2000
# Business days after applying when Varad emails a follow-up (a standard cadence): the first between
# 5 and 7, the second from 14 (only after a first). Applications already past a window when it is first
# checked are left alone, so turning this on does not raise an ask for every old application at once.
FOLLOW_UP_WINDOWS = ((1, 5, 7), (2, 14, 16))

# Who to look for, in the owner's priority order (curator/sequence.people_plan
# gives each its LinkedIn search URL): alumni first, hiring managers only when they posted (cold messages to them rarely get replies).
OUTREACH_TEXT = ("Find at most 3 people for this application, in the order of people_plan, and stop once you have "
                 "them: 1) alumni of Varad's schools at the company (up to 2), 2) people who worked at his past "
                 "employers, 3) a software engineer on the team, 4) the recruiter for the role (skip agency recruiters "
                 "with no named role), 5) the hiring manager only if they posted about this role. Each people_plan "
                 "entry has a ready LinkedIn search URL. Log each person with add_lead (job_id, audience, agent muse) "
                 "and send the stage-1 note (sequence.hook), then complete_outreach with their lead ids.")


class ActionError(ValueError):
    """What was wrong with the request, in words for the caller."""


# ── Reading ──────────────────────────────────────────────────────────────────

def open_filter(today: Optional[date] = None):
    """Open now: status open, or snoozed until today or earlier."""
    today = today or local_today()
    return or_(ActionItem.status == "open",
               and_(ActionItem.status == "snoozed", ActionItem.snoozed_until <= today))


def open_items(db, owner: str, today: Optional[date] = None, kinds=None) -> list:
    q = db.query(ActionItem).filter(ActionItem.owner == owner, open_filter(today))
    if kinds:
        q = q.filter(ActionItem.kind.in_(kinds))
    return q.order_by(ActionItem.created_at).all()


def get_item(db, ref) -> ActionItem:
    import uuid
    try:
        item_id = uuid.UUID(str(ref))
    except (TypeError, ValueError):
        raise ActionError("not an id")
    item = db.query(ActionItem).filter(ActionItem.id == item_id).first()
    if item is None:
        raise ActionError("no such item")
    return item


_TEAM_RE = re.compile(r"\b(?:the|our|join)\s+((?:[A-Z][\w&+/.-]*\s+){0,3}[A-Z][\w&+/.-]*)\s+(?:team|group|org|organization)\b")
_KEYWORDS = ("Python", "Java", "Go", "Golang", "TypeScript", "JavaScript", "React", "Node.js", "Next.js", "Kotlin",
             "Scala", "C++", "C#", ".NET", "Rust", "Ruby", "SQL", "PostgreSQL", "Kafka", "Spark", "Airflow",
             "AWS", "GCP", "Azure", "Kubernetes", "Docker", "Terraform", "microservices", "distributed systems",
             "GraphQL", "REST", "LLM", "RAG", "machine learning", "MLOps", "GenAI", "agents", "payments",
             "trading", "risk", "fraud", "data pipelines", "streaming", "full-stack", "backend", "frontend",
             "platform", "infrastructure", "security", "mobile", "iOS", "Android")


def jd_hints(description: Optional[str], limit: int = 8) -> dict:
    """{"team": ..., "keywords": [...]} from the posting, for finding the right people. Pure."""
    text = description or ""
    team = None
    m = _TEAM_RE.search(text)
    if m:
        team = m.group(1).strip()
    low = text.lower()
    found = []
    for k in _KEYWORDS:      # whole words only: "REST" is not in "interest", nor "Scala" in "scalable"
        n = len(re.findall(r"(?<![a-z0-9])" + re.escape(k.lower()) + r"(?![a-z0-9])", low))
        if n:
            found.append((n, k))
    found.sort(key=lambda x: -x[0])
    return {"team": team, "keywords": [k for _, k in found[:limit]]}


def _job_bits(job: Optional[Job]) -> dict:
    if job is None:
        return {}
    return {"job_id": str(job.id), "job_no": job.short_id, "company": job.company, "title": job.title,
            "job_url": job.apply_url or job.url}


def row(db, item: ActionItem, full: bool = False) -> dict:
    """The item as the tools and the dashboard show it."""
    job = db.query(Job).filter(Job.id == item.job_id).first() if item.job_id else None
    lead = db.query(Contact).filter(Contact.id == item.lead_id).first() if item.lead_id else None
    out = {"id": str(item.id), "kind": item.kind, "status": item.status, "text": item.text,
           "created": item.created_at.isoformat() if item.created_at else None,
           **_job_bits(job),
           "lead_id": str(item.lead_id) if item.lead_id else None,
           "lead": f"{lead.name} ({lead.company})" if lead and lead.company else (lead.name if lead else None),
           "resume": item.resume_name, "attachments": item.attachments or None, "link": item.link,
           "agent": item.agent, "snoozed_until": item.snoozed_until.isoformat() if item.snoozed_until else None,
           "result": item.result, "lead_ids": item.lead_ids or None, "draft": item.draft or None,
           "prompt": item.prompt or None}
    if item.kind == OUTREACH and job is not None and full:
        out.update(jd_hints(job.description))
        linked = (db.query(Contact).filter(Contact.job_id == job.id).count())
        out["leads_logged_for_job"] = linked
    return out


def sent_emails(db, days: int = 14, limit: int = 50, today_only: bool = False) -> list:
    """send_email asks sent from the app (done with a "Sent:" result) in the last `days` (or, with
    `today_only`, since local midnight), newest first: to, subject, when, the job and the lead, and whether
    the copy reached the Sent folder."""
    from backend.tz import day_start
    since = day_start() if today_only else datetime.now(timezone.utc) - timedelta(days=days)
    items = (db.query(ActionItem).filter(ActionItem.owner == VARAD, ActionItem.kind == "send_email",
                                         ActionItem.status == "done", ActionItem.done_at >= since,
                                         ActionItem.result.like("Sent:%"))
             .order_by(ActionItem.done_at.desc()).limit(limit).all())
    out = []
    for item in items:
        r = row(db, item)
        d = item.draft or {}
        out.append({"id": r["id"], "to": d.get("to") or [], "cc": d.get("cc") or [], "subject": d.get("subject"),
                    "sent_at": item.done_at.isoformat() if item.done_at else None,
                    "job_id": r.get("job_id"), "job_no": r.get("job_no"), "company": r.get("company"),
                    "title": r.get("title"), "lead_id": r.get("lead_id"), "lead": r.get("lead"),
                    "attachments": len(d.get("attachments") or []),
                    "sent_copy": "no copy in" not in (item.result or "")})
    return out


# ── Writing ──────────────────────────────────────────────────────────────────

def _short_text(value, what: str, required: bool = False) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    if required and not text:
        raise ActionError(f"{what} is required")
    if len(text) > MAX_TEXT:
        raise ActionError(f"{what} is longer than {MAX_TEXT} characters")
    return text or None


_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MAX_BODY = 10000


def _addresses(value, what: str, required: bool = False) -> list:
    if value is None or value == "" or value == []:
        if required:
            raise ActionError(f"draft.{what} is required")
        return []
    items = value if isinstance(value, list) else re.split(r"[,;]", str(value))
    out = [str(a).strip() for a in items if str(a).strip()]
    bad = [a for a in out if not _EMAIL_RE.match(a)]
    if bad:
        raise ActionError(f"draft.{what}: not an email address: {bad[0]}")
    if required and not out:
        raise ActionError(f"draft.{what} is required")
    return out


def clean_draft(db, draft) -> Optional[dict]:
    """A send_email ask's ready email: {to, cc, subject, body, attachments}; addresses as lists, attachments as
    résumé ids (a tailored copy or a base) that must exist. Plain-text body. None when no draft was given."""
    import uuid as _uuid
    from backend.models.db import Resume
    if draft is None:
        return None
    if not isinstance(draft, dict):
        raise ActionError("draft must be an object with to, subject and body")
    unknown = set(draft) - {"to", "cc", "subject", "body", "attachments"}
    if unknown:
        raise ActionError("draft takes to, cc, subject, body and attachments, not " + ", ".join(sorted(unknown)))
    subject = _short_text(draft.get("subject"), "draft.subject", required=True)
    if "\n" in subject or "\r" in subject:
        raise ActionError("draft.subject must be one line")
    body = str(draft.get("body") or "").strip()
    if not body:
        raise ActionError("draft.body is required")
    if len(body) > MAX_BODY:
        raise ActionError(f"draft.body is longer than {MAX_BODY} characters")
    ids = draft.get("attachments") or []
    if not isinstance(ids, list):
        raise ActionError("draft.attachments must be a list of résumé ids")
    resume_ids = []
    for ref in ids:
        try:
            rid = _uuid.UUID(str(ref))
        except (TypeError, ValueError):
            raise ActionError(f"draft.attachments: not a résumé id: {ref}")
        if db.query(Resume.id).filter(Resume.id == rid).first() is None:
            raise ActionError(f"no such résumé: {ref}")
        resume_ids.append(str(rid))
    # `to` may be left empty (Varad fills it on Today before sending); a send refuses an empty one (mailer)
    return {"to": _addresses(draft.get("to"), "to"), "cc": _addresses(draft.get("cc"), "cc"),
            "subject": subject, "body": body, "attachments": resume_ids}


def create_ask(db, data: dict) -> ActionItem:
    """A new ask for Varad from an agent. Keys: kind, text, lead_id, job_id (a Job), resume, attachments,
    link, agent, and for kind send_email an optional `draft` (clean_draft) that Varad can send from the app.
    Does not commit."""
    kind = str(data.get("kind") or "").strip()
    if kind not in ASK_KINDS:
        raise ActionError("kind must be one of " + ", ".join(ASK_KINDS))
    text = _short_text(data.get("text"), "text", required=True)
    attachments = data.get("attachments")
    if attachments is not None and (not isinstance(attachments, list) or not all(isinstance(a, str) for a in attachments)):
        raise ActionError("attachments must be a list of file names")
    lead_id = None
    if data.get("lead_id"):
        lead_id = get_lead_id(db, data["lead_id"])
    job: Optional[Job] = data.get("job")
    draft = data.get("draft")
    if draft is not None and kind != "send_email":
        raise ActionError("a draft goes only with kind send_email")
    draft = clean_draft(db, draft)
    item = ActionItem(owner=VARAD, kind=kind, status="open", text=text, lead_id=lead_id,
                      job_id=job.id if job is not None else None,
                      resume_name=_short_text(data.get("resume"), "resume"),
                      attachments=[a.strip() for a in attachments if a.strip()] if attachments else None,
                      link=_short_text(data.get("link"), "link"),
                      agent=(_short_text(data.get("agent"), "agent") or "")[:40] or None, draft=draft)
    db.add(item)
    return item


def get_lead_id(db, ref):
    import uuid
    try:
        lead_id = uuid.UUID(str(ref))
    except (TypeError, ValueError):
        raise ActionError("lead_id is not an id")
    if db.query(Contact.id).filter(Contact.id == lead_id).first() is None:
        raise ActionError("no such lead")
    return lead_id


def resolve(db, item: ActionItem, action: str, days: int = 1, note: Optional[str] = None,
            today: Optional[date] = None) -> ActionItem:
    """done or snooze (for `days`, 1 to 30). Does not commit."""
    today = today or local_today()
    if action == "done":
        item.status = "done"
        item.done_at = utcnow()
        item.snoozed_until = None
    elif action == "snooze":
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise ActionError("days must be a whole number")
        if not 1 <= days <= 30:
            raise ActionError("days must be from 1 to 30")
        item.status = "snoozed"
        item.snoozed_until = today + timedelta(days=days)
    else:
        raise ActionError("action must be done or snooze")
    if note:
        item.result = _short_text(note, "note")
    note_resolved(db, item)
    return item


def complete_outreach(db, item: ActionItem, lead_ids=None, note: Optional[str] = None,
                      skip: bool = False) -> ActionItem:
    """Muse found the people (or there was nobody to find): close the task with the leads it logged."""
    if item.kind != OUTREACH:
        raise ActionError("not an outreach task")
    ids = []
    for ref in lead_ids or []:
        ids.append(str(get_lead_id(db, ref)))
    item.lead_ids = ids or item.lead_ids
    item.status = "done"
    item.done_at = utcnow()
    item.result = _short_text(note, "note") or ("skipped" if skip else None)
    return item


# ── Applied -> outreach task ─────────────────────────────────────────────────

def _became_applied(app: Application, is_new: bool) -> bool:
    if app.status != "applied":
        return False
    if is_new:
        return True
    hist = sa_inspect(app).attrs.status.history
    return bool(hist.added) and hist.added[0] == "applied" and (not hist.deleted or hist.deleted[0] != "applied")


def jd_snapshot(job: Job) -> dict:
    """The posting as it is now, frozen on the application (Application.jd_snapshot)."""
    def iso(d):
        return d.isoformat() if d is not None else None
    return {"title": job.title, "company": job.company, "url": job.apply_url or job.url,
            "location": job.location, "source": job.source, "posted_at": iso(job.posted_at or job.discovered_at),
            "description": job.description, "captured_at": utcnow().isoformat()}


def _aware(d):
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def tailored_coverage(session, job_id) -> tuple:
    """(résumé id, coverage_pct) of the newest tailored copy for the job that has a coverage report
    (pick_tailor.coverage_report, at json_data['_tailor_report']['coverage']), or (None, None)."""
    from backend.models.db import Resume
    rows = (session.query(Resume.id, Resume.json_data)
            .filter(Resume.job_id == job_id, Resume.is_base.is_(False))
            .order_by(Resume.updated_at.desc()).all())
    for rid, data in rows:
        rep = (data or {}).get("_tailor_report") or {}
        pct = (rep.get("coverage") or {}).get("coverage_pct") if isinstance(rep.get("coverage"), dict) \
            else rep.get("coverage_pct")
        if isinstance(pct, (int, float)):
            return str(rid), round(pct)
    return None, None


def apply_signals(session, job: Job, applied_at: Optional[datetime] = None) -> dict:
    """What the job looked like to the apply list when Varad applied (Application.apply_signals): fit
    (best_cv_score), keyword coverage (ats_coverage), lane, source, posting age in hours, and the coverage of
    the newest tailored résumé for it when there is one."""
    from backend.curator.plan import lane
    when = _aware(applied_at) or datetime.now(timezone.utc)
    posted = _aware(job.posted_at or job.discovered_at)
    rid, cov = tailored_coverage(session, job.id)
    return {"fit": round(job.best_cv_score) if job.best_cv_score is not None else None,
            "coverage": job.ats_coverage, "lane": lane(job), "source": job.source,
            "posting_age_hours": round((when - posted).total_seconds() / 3600, 1) if posted else None,
            "tailored_resume_id": rid, "tailored_coverage": cov,
            "captured_at": utcnow().isoformat()}


def snapshot_jd_for_flush(session) -> None:
    """before_flush: an application that is new as applied or just moved to applied gets a frozen copy of its
    job's posting (when it has none yet) and the apply-time signals (when it has none yet)."""
    apps = [(o, True) for o in session.new if isinstance(o, Application)]
    apps += [(o, False) for o in session.dirty if isinstance(o, Application)]
    for app, is_new in apps:
        try:
            if (app.jd_snapshot and app.apply_signals) or app.job_id is None or not _became_applied(app, is_new):
                continue
            with session.no_autoflush:
                job = app.job if "job" in sa_inspect(app).dict else session.get(Job, app.job_id)
                if job is not None and not app.jd_snapshot:
                    app.jd_snapshot = jd_snapshot(job)
                if job is not None and not app.apply_signals:
                    app.apply_signals = apply_signals(session, job, app.applied_at)
        except Exception as e:      # never block the application write itself
            logger.warning(f"could not snapshot the posting of application {getattr(app, 'id', None)}: {e}")


def backfill_apply_signals(db) -> dict:
    """Apply-time signals for the current account's applications that have none (or only backfilled ones), from
    what is still stored: the job's fit, lane and source now (they may have moved since; marked `backfilled`),
    keyword coverage (the job's, else the check run now on the stored posting with the current point bank), the
    posting age at applied_at, the newest tailored copy's coverage. Commits."""
    from backend.analyzer.ats_check import account_bank, check
    bank = account_bank(db)
    done = skipped = 0
    for app in db.query(Application).all():
        if app.apply_signals and not app.apply_signals.get("backfilled"):
            continue        # taken at apply time: never overwritten
        job = app.job
        if job is None:
            skipped += 1
            continue
        sig = apply_signals(db, job, app.applied_at)
        text = job.description or (app.jd_snapshot or {}).get("description") or ""
        if sig["coverage"] is None and text.strip() and bank.get("skills_inventory"):
            # the check was not run on applied jobs before 2026-12-09: run it now (deterministic, current bank)
            sig["coverage"] = check(text, bank, job.company or "")["coverage_pct"]
            if sig["coverage"] is not None:
                sig["coverage_from"] = "backfill, current point bank"
        snap_posted = (app.jd_snapshot or {}).get("posted_at")
        if sig["posting_age_hours"] is None and snap_posted and app.applied_at:
            try:
                sig["posting_age_hours"] = round(
                    (_aware(app.applied_at) - _aware(datetime.fromisoformat(snap_posted))).total_seconds() / 3600, 1)
            except (TypeError, ValueError):
                pass
        app.apply_signals = {**sig, "backfilled": True}
        done += 1
    db.commit()
    return {"backfilled": done, "skipped_no_job": skipped}


def queue_outreach_for_flush(session) -> None:
    """before_flush: every application that is new as applied or just moved to applied gets one open
    outreach task for its job (one per job, ever: re-applying does not queue it again)."""
    _drop_outreach_of_deleted(session)
    apps = [(o, True) for o in session.new if isinstance(o, Application)]
    apps += [(o, False) for o in session.dirty if isinstance(o, Application)]
    pending = {o.dedupe_key for o in session.new if isinstance(o, ActionItem)}
    for app, is_new in apps:
        try:
            if not _became_applied(app, is_new) or app.job_id is None:
                continue
            key = f"{OUTREACH}:{app.job_id}"
            if key in pending:
                continue
            with session.no_autoflush:
                if session.query(ActionItem.id).filter(ActionItem.dedupe_key == key).first() is not None:
                    continue
            item = ActionItem(owner=MUSE, kind=OUTREACH, status="open", text=OUTREACH_TEXT,
                              job_id=app.job_id, dedupe_key=key)
            if app.account_id is not None:
                item.account_id = app.account_id
            session.add(item)
            pending.add(key)
        except Exception as e:      # never block the application write itself
            logger.warning(f"could not queue outreach for application {getattr(app, 'id', None)}: {e}")


def _drop_outreach_of_deleted(session) -> None:
    """An application deleted (the dashboard's Undo of Applied, a delete) takes back the outreach task it
    queued, while Muse has not started it (still open, no leads linked) and no other application is left."""
    gone = [o for o in session.deleted if isinstance(o, Application) and o.job_id is not None]
    for app in gone:
        try:
            with session.no_autoflush:
                others = (session.query(Application.id)
                          .filter(Application.job_id == app.job_id, Application.id != app.id).first())
                if others is not None:
                    continue
                for item in session.query(ActionItem).filter(ActionItem.dedupe_key == f"{OUTREACH}:{app.job_id}",
                                                             ActionItem.status == "open").all():
                    if not item.lead_ids:
                        session.delete(item)
        except Exception as e:
            logger.warning(f"could not take back the outreach task of application {getattr(app, 'id', None)}: {e}")


# ── Application follow-ups (Varad's email) ───────────────────────────────────

def business_days(start: date, end: date) -> int:
    """Weekdays after `start` up to and including `end`. Pure."""
    if end <= start:
        return 0
    days = (end - start).days
    weeks, rest = divmod(days, 7)
    n = weeks * 5
    for i in range(1, rest + 1):
        if (start + timedelta(days=weeks * 7 + i)).weekday() < 5:
            n += 1
    return n


def raise_app_follow_ups(db, today: Optional[date] = None) -> list:
    """Raise the application follow-up asks that have come due (no reply, still applied, inside a window).
    Returns the new items; does not commit. Idempotent: one item per application and round."""
    from backend.curator.followups import local_date
    today = today or local_today()
    since = datetime.now(timezone.utc) - timedelta(days=30)
    rows = (db.query(Application, Job).join(Job, Job.id == Application.job_id)
            .filter(Application.status == "applied", Application.applied_at >= since,
                    Application.last_email_received.is_(None)).all())
    new = []
    for app, job in rows:
        applied_on = local_date(app.applied_at)
        if applied_on is None:
            continue
        age = business_days(applied_on, today)
        for n, low, high in FOLLOW_UP_WINDOWS:
            if not low <= age <= high:
                continue
            key = f"{APP_FOLLOW_UP}:{app.id}:{n}"
            if db.query(ActionItem.id).filter(ActionItem.dedupe_key == key).first() is not None:
                continue
            if n == 2:
                # the second email follows a first one: an application that never had round 1 raised (it was
                # older than the window when this started) gets none, and a first still open is replaced
                if db.query(ActionItem.id).filter(ActionItem.dedupe_key == f"{APP_FOLLOW_UP}:{app.id}:1").first() is None:
                    continue
                for old in db.query(ActionItem).filter(ActionItem.dedupe_key == f"{APP_FOLLOW_UP}:{app.id}:1",
                                                       ActionItem.status != "done").all():
                    old.status, old.done_at, old.result = "done", utcnow(), "replaced by the second follow-up"
                    note_resolved(db, old)
            text = (f"Email a follow-up on your application to {job.company or 'this company'} "
                    f"({job.title or 'the role'}): {age} business days, no reply."
                    + (" Second and last follow-up." if n == 2 else " Send it to the recruiter or hiring manager."))
            item = ActionItem(owner=VARAD, kind=APP_FOLLOW_UP, status="open", text=text, job_id=job.id,
                              application_id=app.id, dedupe_key=key)
            db.add(item)
            new.append(item)
    return new


# ── Telegram ─────────────────────────────────────────────────────────────────

KIND_LABEL = {"send_resume": "Send résumé", "send_email": "Send email", "reply_decision": "Reply needs a decision",
              "other": "Ask", APP_FOLLOW_UP: "Application follow-up", OUTREACH: "Outreach",
              "interview_prep": "Interview prep", "interview_docs": "Interview prep prompt"}


def draft_ready(d: Optional[dict]) -> bool:
    """A draft the app may send: it has a recipient and no [FILL: ...] part left (curator/interviews.py)."""
    return bool(d and d.get("to") and "[FILL:" not in (d.get("subject") or "") + (d.get("body") or ""))
CB_DONE, CB_SNOOZE = "askdone_", "asksnz_"
# Send a draft: the first tap asks "Send to <email>? Yes", only the Yes sends (curator/mailer.py)
CB_SEND, CB_SEND_OK = "asksend_", "asksendok_"
CALLBACK_PREFIXES = (CB_DONE, CB_SNOOZE, CB_SEND, CB_SEND_OK)


def ask_line(r: dict, html_mode: bool = True) -> str:
    """One line for an ask, as Telegram and the plan show it."""
    import html as _h
    esc = (lambda s: _h.escape(str(s), quote=False)) if html_mode else str
    parts = [esc(r["text"] or "")]
    if r.get("lead"):
        parts.append("to " + esc(r["lead"]))
    if r.get("resume"):
        parts.append("résumé: " + esc(r["resume"]))
    if r.get("attachments"):
        parts.append("attach: " + esc(", ".join(r["attachments"])))
    return " · ".join(parts)


def ask_message(r: dict) -> tuple[str, dict]:
    """(HTML text, inline keyboard) for one ask."""
    import html as _h
    lines = [f"🙋 <b>Ask Varad · {_h.escape(KIND_LABEL.get(r['kind'], r['kind']))}</b>", ask_line(r)]
    if r.get("company") and r["kind"] != APP_FOLLOW_UP:
        lines.append(f"Job: {_h.escape(r['company'])} · {_h.escape(r.get('title') or '')}")
    link = r.get("link") or (r.get("job_url") if r["kind"] in (APP_FOLLOW_UP, "interview_prep") else None)
    if link:
        lines.append(_h.escape(link, quote=False))
    d = r.get("draft")
    if d:
        lines.append(f"<b>Draft</b> to {_h.escape(', '.join(d.get('to') or []) or '(nobody yet: add the To on Today)')}"
                     + (f" (cc {_h.escape(', '.join(d['cc']))})" if d.get("cc") else "")
                     + f"\nSubject: {_h.escape(d.get('subject') or '')}"
                     + (f"\nAttach: {len(d['attachments'])} résumé PDF{'s' if len(d['attachments']) != 1 else ''}"
                        if d.get("attachments") else "")
                     + f"\n<pre>{_h.escape((d.get('body') or '')[:1500])}</pre>")
    if r.get("prompt"):
        # tap a <pre> block to copy it; a long prompt is split over several messages (one block each)
        lines.append("<b>Prompt for Claude desktop</b> (tap to copy):")
        lines.append(f"<pre>{_h.escape(r['prompt'], quote=False)}</pre>")
    if r.get("agent"):
        lines.append(f"<i>from {_h.escape(r['agent'])}</i>")
    buttons = [{"text": "✅ Done", "callback_data": CB_DONE + r["id"]},
               {"text": "💤 Snooze 1 day", "callback_data": CB_SNOOZE + r["id"]}]
    if draft_ready(d):
        buttons.insert(0, {"text": "📧 Send", "callback_data": CB_SEND + r["id"]})
    return "\n".join(lines), {"inline_keyboard": [buttons]}


def confirm_send_message(r: dict) -> tuple[str, dict]:
    """(HTML text, inline keyboard) of the second step: "Send to <email>? Yes"."""
    import html as _h
    d = r.get("draft") or {}
    to = ", ".join(d.get("to") or [])
    text = (f"📧 Send to <b>{_h.escape(to)}</b>?\nSubject: {_h.escape(d.get('subject') or '')}")
    return text, {"inline_keyboard": [[{"text": f"Yes, send to {to}"[:60], "callback_data": CB_SEND_OK + r["id"]}]]}


def _sent_ids(tg, ok) -> tuple:
    """(sent, message id or None) after a _send_message call in this context."""
    return bool(ok), (tg.last_message_id.get() if ok else None)


def _remember_message(db, item: ActionItem, chat_id, message_id) -> None:
    """Keep the Telegram message an ask went out as, so resolving it can edit that message. Commits."""
    if not message_id:
        return
    try:
        item.tg_chat_id, item.tg_message_id = str(chat_id), int(message_id)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"could not keep the Telegram message of ask {item.id}: {e}")


def push_ask_sync(db, item: ActionItem) -> bool:
    """Send one ask to the current account's chat now (called from a sync tool or route, in a worker
    thread or with no event loop running). Never raises: an ask is recorded even when Telegram is off."""
    try:
        from backend.notifier import telegram as tg
        if not tg.feature_on("telegram_digest"):
            return False
        chat_id, token = tg.resolve_target()
        if not chat_id:
            return False
        text, kb = ask_message(row(db, item))

        async def _go():
            tg.last_message_id.set(None)
            return _sent_ids(tg, await tg._send_message(chat_id, text, reply_markup=kb, **tg._bot(token)))
        try:
            import anyio.from_thread
            sent, mid = anyio.from_thread.run(_go)      # a worker thread of the running app
        except RuntimeError:
            import asyncio
            try:
                asyncio.get_running_loop()
                return False                              # on the loop itself: use push_ask
            except RuntimeError:
                sent, mid = asyncio.run(_go())            # no loop at all (a script)
        _remember_message(db, item, chat_id, mid)
        return sent
    except Exception as e:
        logger.warning(f"ask push failed: {e}")
        return False


async def push_ask(db, item: ActionItem) -> bool:
    """The async twin of push_ask_sync, for code already on the event loop."""
    try:
        from backend.notifier import telegram as tg
        if not tg.feature_on("telegram_digest"):
            return False
        chat_id, token = tg.resolve_target()
        if not chat_id:
            return False
        text, kb = ask_message(row(db, item))
        tg.last_message_id.set(None)
        sent, mid = _sent_ids(tg, await tg._send_message(chat_id, text, reply_markup=kb, **tg._bot(token)))
        _remember_message(db, item, chat_id, mid)
        return sent
    except Exception as e:
        logger.warning(f"ask push failed: {e}")
        return False


# ── Editing the Telegram message of a resolved ask ───────────────────────────
# resolve() (and the app's own closes: interview asks, replaced follow-ups) queue an edit on the session;
# a listener in models/db.py sends them once the session commits (send_ask_edits), so a rolled-back
# resolve edits nothing. The edit marks the message (✅ Done / 💤 Snoozed until / 📧 Sent to), strikes
# the ask through and drops its buttons. Never raises and never blocks the resolve.

EDITS_KEY = "jn_ask_edits"
_EDIT_TASKS: set = set()


def _when_day(iso_day: Optional[str]) -> str:
    try:
        d = date.fromisoformat(iso_day)
        return f"{d:%a %b} {d.day}"
    except (TypeError, ValueError):
        return "later"


def ask_edit_text(r: dict) -> str:
    """The HTML an ask's Telegram message becomes once it is resolved. Pure; fits one message."""
    import html as _h
    from backend.notifier.telegram import TELEGRAM_MAX_TEXT, _u16
    esc = lambda s: _h.escape(str(s), quote=False)
    result = r.get("result") or ""
    if r.get("status") == "snoozed":
        head = f"💤 Snoozed until {_when_day(r.get('snoozed_until'))}"
    elif result.startswith("Sent:"):
        to = ", ".join((r.get("draft") or {}).get("to") or [])
        head = f"📧 Sent to {to}" if to else "📧 Sent"
    else:
        head = "✅ Done"
    note = result if r.get("status") == "done" and result and not result.startswith("Sent:") else ""
    original = "\n".join(x for x in (
        f"Ask Varad · {KIND_LABEL.get(r.get('kind'), r.get('kind'))}", ask_line(r, html_mode=False),
        f"Job: {r['company']} · {r.get('title') or ''}" if r.get("company") else None) if x)

    def build(orig):
        return (f"<b>{esc(head)}</b>\n<s>{esc(orig)}</s>" + (f"\n<i>{esc(note[:300])}</i>" if note else ""))
    text = build(original)
    while _u16(text) > TELEGRAM_MAX_TEXT and len(original) > 20:
        original = original[:int(len(original) * 0.8)].rstrip() + "…"
        text = build(original)
    return text


def note_resolved(db, item: ActionItem) -> None:
    """Queue the edit of the ask's Telegram message (if it has one) for when the session commits."""
    if not (item.tg_chat_id and item.tg_message_id):
        return
    try:
        edits = db.info.setdefault(EDITS_KEY, {})
        edits[str(item.id)] = {"chat_id": item.tg_chat_id, "message_id": item.tg_message_id,
                               "text": ask_edit_text(row(db, item))}
    except Exception as e:
        logger.warning(f"could not queue the Telegram edit of ask {item.id}: {e}")


def _run_soon(factory) -> None:
    """Run the coroutine `factory()`: as a task when on the event loop (not awaited), through the loop
    from a worker thread, else with asyncio.run (a script)."""
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        task = loop.create_task(factory())
        _EDIT_TASKS.add(task)
        task.add_done_callback(_EDIT_TASKS.discard)
        return
    try:
        import anyio.from_thread
        anyio.from_thread.run(factory)
        return
    except RuntimeError:
        pass
    asyncio.run(factory())


def send_ask_edits(edits) -> None:
    """Edit each queued message ({chat_id, message_id, text}) with the current account's bot. Never raises."""
    edits = list(edits.values()) if isinstance(edits, dict) else list(edits or [])
    if not edits:
        return
    try:
        from backend.notifier import telegram as tg
        try:
            token = tg._own_bot_token()
        except Exception:
            token = None

        async def _go():
            for e in edits:
                try:
                    await tg._edit_message(e["chat_id"], e["message_id"], e["text"], **tg._bot(token))
                except Exception as exc:
                    logger.warning(f"Telegram edit of an ask failed: {exc}")
        _run_soon(_go)
    except Exception as e:
        logger.warning(f"Telegram edits of resolved asks failed: {e}")
