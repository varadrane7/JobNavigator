"""Email threads the email agent tracks, and the follow-ups on emails sent from the app.

The agent reads the mailbox itself and records each thread that matters with `upsert` (log_email): whose move it is
(`state`), the next step and its date, and the latest message's ids. A reply drafted for a thread is sent by the app
with In-Reply-To and References headers (`reply_headers`, `ensure_headers`), after which the thread waits for them.

`sent_state` works out, for the emails that went out, whether they were answered and when a follow-up is due:
FOLLOW_UP_DAYS business days after the last one, at most MAX_FOLLOW_UPS, then no more.
"""
import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, or_

from backend.models.db import ActionItem, Application, Contact, EmailThread, Job, utcnow
from backend.tz import local_today

logger = logging.getLogger("jobnavigator.curator.email_threads")

CATEGORIES = ("interview", "recruiter", "application", "offer", "rejection", "other")
STATES = ("needs_reply", "needs_varad", "waiting", "fyi", "done")
FOLLOW_UP_DAYS = 5          # business days without an answer
MAX_FOLLOW_UPS = 2
LOOKBACK_DAYS = 45          # older emails are left alone
MAX_REFERENCES = 20
_MSG_ID = re.compile(r"<[^<>\s]+>")


class ThreadError(ValueError):
    """What was wrong with the request, in words for the caller."""


def _text(value, what: str, limit: int = 500) -> Optional[str]:
    text = " ".join(str(value).split()) if value is not None else ""
    if len(text) > limit:
        raise ThreadError(f"{what} is longer than {limit} characters")
    return text or None


def _one_of(value, what: str, allowed: tuple) -> str:
    if value not in allowed:
        raise ThreadError(f"{what} must be one of " + ", ".join(allowed))
    return value


def message_ids(text) -> list:
    """The <...> message ids in a header value; a bare id gets its brackets."""
    found = _MSG_ID.findall(str(text or ""))
    bare = str(text or "").strip()
    return found or ([f"<{bare}>"] if re.fullmatch(r"[^<>\s]+@[^<>\s]+", bare) else [])


def _aware(d: Optional[datetime]) -> Optional[datetime]:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def _emailed(db, address: Optional[str]) -> bool:
    """Whether the app sent this address an email in the last LOOKBACK_DAYS."""
    from backend.curator import actions
    address = (address or "").lower()
    return bool(address) and any(address in [a.lower() for a in (i.draft or {}).get("to") or []]
                                 for i in actions.sent_items(db, LOOKBACK_DAYS))


def upsert(db, data: dict) -> tuple:
    """(thread, created). `data` has the log_email fields, with application, lead and job as rows (or None) and
    last_at / due_on as dates. Only the fields present change. A new message on a known thread makes it needs_reply
    again unless a state is given. Does not commit."""
    from backend.curator import history
    ref = _text(data.get("gmail_thread_id"), "gmail_thread_id", 100)
    if not ref:
        raise ThreadError("gmail_thread_id is required")
    t = db.query(EmailThread).filter(EmailThread.gmail_thread_id == ref).first()
    created = t is None
    if created:
        t = EmailThread(gmail_thread_id=ref, state="needs_reply", category="other")
        db.add(t)
    new_id = _text(data.get("gmail_message_id"), "gmail_message_id", 100)
    new_message = created or bool(new_id and new_id != t.gmail_message_id)
    if new_message and not created:
        t.message_id = t.references_text = None      # they belong to the message before
        t.state = "needs_reply"
        t.due_on = None
    if new_id:
        t.gmail_message_id = new_id
    if data.get("message_id"):
        ids = message_ids(data["message_id"])
        if not ids:
            raise ThreadError("message_id is not a Message-ID like <abc@mail.example.com>")
        t.message_id = ids[0]
    if data.get("references"):
        t.references_text = " ".join(message_ids(data["references"])[-MAX_REFERENCES:]) or None
    for key, limit in (("subject", 500), ("from_name", 200), ("from_email", 200), ("summary", 2000), ("next_step", 2000)):
        if key in data:
            setattr(t, key, _text(data[key], key, limit))
    if data.get("category"):
        t.category = _one_of(data["category"], "category", CATEGORIES)
    if data.get("state"):
        t.state = _one_of(data["state"], "state", STATES)
    if "due_on" in data:
        t.due_on = data["due_on"]
    if data.get("last_at") or new_message:
        t.last_at = data.get("last_at") or utcnow()
    app, lead, job = data.get("application"), data.get("lead"), data.get("job")
    if lead is None and t.lead_id is None and t.from_email:
        lead = db.query(Contact).filter(func.lower(Contact.email) == t.from_email.lower()).first()
    if app is not None:
        t.application_id = app.id
        t.job_id = t.job_id or app.job_id
    if lead is not None:
        t.lead_id = lead.id
    if job is not None:
        t.job_id = job.id
    agent = (_text(data.get("agent"), "agent") or "")[:40] or None
    t.agent = agent or t.agent
    t.updated_at = utcnow()
    db.flush()
    if new_message:
        what = "email_answered" if _emailed(db, t.from_email) else "email_received"
        history.log_event(db, what, f"{t.from_name or t.from_email or 'Email'}: {t.subject or t.summary or ''}".strip(": "),
                          history.EMAIL, agent=agent, company=company_of(db, t), thread_id=t.id, lead_id=t.lead_id)
    return t, created


def get(db, ref) -> EmailThread:
    import uuid
    try:
        tid = uuid.UUID(str(ref))
    except (TypeError, ValueError):
        raise ThreadError("thread_id is not an id")
    t = db.query(EmailThread).filter(EmailThread.id == tid).first()
    if t is None:
        raise ThreadError("no such email thread")
    return t


def company_of(db, t: EmailThread) -> Optional[str]:
    if t.job_id:
        job = db.query(Job).filter(Job.id == t.job_id).first()
        if job is not None and job.company:
            return job.company
    if t.application_id:
        app = db.query(Application).filter(Application.id == t.application_id).first()
        if app is not None and app.job is not None and app.job.company:
            return app.job.company
    lead = db.query(Contact).filter(Contact.id == t.lead_id).first() if t.lead_id else None
    return lead.company if lead is not None else None


def query(db, state: Optional[str] = None, text: Optional[str] = None, since: Optional[datetime] = None):
    """Threads, latest message first."""
    q = db.query(EmailThread)
    if state:
        wanted = [s.strip() for s in str(state).split(",") if s.strip()]
        for s in wanted:
            _one_of(s, "state", STATES)
        q = q.filter(EmailThread.state.in_(wanted))
    if text and str(text).strip():
        like = f"%{str(text).strip()}%"
        q = q.filter(or_(*[c.ilike(like) for c in (EmailThread.subject, EmailThread.from_name, EmailThread.from_email,
                                                   EmailThread.summary)]))
    if since is not None:
        q = q.filter(func.coalesce(EmailThread.last_at, EmailThread.created_at) >= since)
    return q.order_by(func.coalesce(EmailThread.last_at, EmailThread.created_at).desc(), EmailThread.id)


def overdue(db, today: Optional[date] = None):
    """Waiting threads whose date has come (a snoozed one included): they need attention again."""
    return query(db, state="waiting").filter(EmailThread.due_on <= (today or local_today()))


def row(db, t: EmailThread) -> dict:
    iso = lambda d: d.isoformat() if d else None
    ref = lambda v: str(v) if v else None
    return {"id": str(t.id), "gmail_thread_id": t.gmail_thread_id, "gmail_message_id": t.gmail_message_id,
            "subject": t.subject, "from_name": t.from_name, "from_email": t.from_email, "company": company_of(db, t),
            "summary": t.summary, "category": t.category, "state": t.state, "next_step": t.next_step,
            "due_on": iso(t.due_on), "application_id": ref(t.application_id), "lead_id": ref(t.lead_id),
            "job_id": ref(t.job_id), "agent": t.agent, "last_at": iso(_aware(t.last_at))}


# ── Replies ──────────────────────────────────────────────────────────────────

def reply_headers(message_id: Optional[str], references: Optional[str]) -> dict:
    """{in_reply_to, references} for a reply to the message with these headers; {} when its id is not known."""
    ids = message_ids(message_id)
    if not ids:
        return {}
    return {"in_reply_to": ids[0], "references": " ".join((message_ids(references) + ids[:1])[-MAX_REFERENCES:])}


async def _fetch_headers(gmail_message_id: str) -> dict:
    """{message_id, references} of a message through the account's own Gmail connection; {} on any failure."""
    import httpx
    from backend.email_monitor import gmail_client
    if not re.fullmatch(r"[A-Za-z0-9_-]+", gmail_message_id or ""):
        return {}
    try:
        token = await gmail_client._get_access_token()
        if not token:
            return {}
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"{gmail_client.GMAIL_API_BASE}/users/me/messages/{gmail_message_id}",
                                 params={"format": "metadata", "metadataHeaders": ["Message-ID", "References"]},
                                 headers={"Authorization": f"Bearer {token}"})
        if r.status_code != 200:
            return {}
        found = {h["name"].lower(): h["value"] for h in (r.json().get("payload") or {}).get("headers") or []}
        return {"message_id": found.get("message-id"), "references": found.get("references")}
    except Exception as e:
        logger.warning(f"could not read the headers of a Gmail message: {type(e).__name__}")
        return {}


async def ensure_headers(db, item: ActionItem) -> None:
    """Give a reply's draft its threading headers when they are not on it yet (the thread was logged without the
    Message-ID: it is read from Gmail). Without them the reply still goes out. Commits."""
    if not item.email_thread_id or (item.draft or {}).get("in_reply_to"):
        return
    t = db.query(EmailThread).filter(EmailThread.id == item.email_thread_id).first()
    if t is None:
        return
    if not t.message_id and t.gmail_message_id:
        ref, thread_id = t.gmail_message_id, t.id
        db.commit()                                  # no transaction is held across the request
        try:
            got = await asyncio.wait_for(_fetch_headers(ref), 25)
        except asyncio.TimeoutError:
            got = {}
        t = db.query(EmailThread).filter(EmailThread.id == thread_id).first()
        if t is None:
            return
        ids = message_ids(got.get("message_id"))
        if ids:
            t.message_id = ids[0]
            t.references_text = " ".join(message_ids(got.get("references"))[-MAX_REFERENCES:]) or t.references_text
    headers = reply_headers(t.message_id, t.references_text)
    if headers:
        item.draft = {**item.draft, **headers}
    db.commit()


def mark_sent(db, item: ActionItem) -> None:
    """The reply went out: the thread waits for them, and comes back after FOLLOW_UP_DAYS business days."""
    from backend.curator.interviews import add_business_days
    t = db.query(EmailThread).filter(EmailThread.id == item.email_thread_id).first() if item.email_thread_id else None
    if t is not None:
        t.state, t.next_step = "waiting", None
        t.due_on = add_business_days(local_today(), FOLLOW_UP_DAYS)


# ── Sent emails: answered, or due a follow-up ────────────────────────────────

def _to(item: ActionItem) -> list:
    return [a.lower() for a in (item.draft or {}).get("to") or []]


def _about(item: ActionItem) -> Optional[tuple]:
    """What makes a later email a follow-up of an earlier one even when it was not drafted as a reply."""
    subject = item.job_id or item.hiring_post_id or item.lead_id
    return (_to(item)[0], subject) if subject and _to(item) else None


def sent_state(db) -> dict:
    """{ask id: {answered, follow_ups_sent, follow_up_due}} for the emails sent in the last LOOKBACK_DAYS.
    follow_up_due (a date) is only on the last email of an unanswered exchange that may still be followed up."""
    from backend.curator import actions
    from backend.curator.followups import local_date
    from backend.curator.interviews import add_business_days
    items = actions.sent_items(db, LOOKBACK_DAYS)[::-1]           # oldest first
    if not items:
        return {}
    addresses = {a for i in items for a in _to(i)}
    leads = {c.id: c for c in db.query(Contact).filter(Contact.id.in_({i.lead_id for i in items if i.lead_id})).all()}
    apps = db.query(Application).filter(or_(
        Application.id.in_({i.application_id for i in items if i.application_id}),
        Application.job_id.in_({i.job_id for i in items if i.job_id}))).all()
    heard: dict = {}                                              # address or thread id -> their latest message
    for t in db.query(EmailThread).filter(or_(func.lower(EmailThread.from_email).in_(addresses), EmailThread.id.in_(
            {i.email_thread_id for i in items if i.email_thread_id}))).all():
        at = _aware(t.last_at or t.created_at)
        for key in ((t.from_email or "").lower(), t.id):
            heard[key] = max(heard.get(key, at), at)
    drafts = (db.query(ActionItem).filter(ActionItem.kind == "send_email", ActionItem.status != "done").all())
    drafting = {(i.draft or {}).get("reply_to_ask") for i in drafts} | {_about(i) for i in drafts}

    def replies_of(item):
        return [a.last_email_received for a in apps if a.last_email_received is not None
                and (a.id == item.application_id or (item.job_id and a.job_id == item.job_id))]

    def answered(item) -> bool:
        lead, sent_at = leads.get(item.lead_id), _aware(item.done_at)
        return (any(heard.get(k) and heard[k] > sent_at for k in _to(item) + [item.email_thread_id])
                or (lead is not None and lead.status in ("replied", "referral"))
                or any(_aware(at) > sent_at for at in replies_of(item)))

    root_of, chains, by_about, out = {}, {}, {}, {}
    for item in items:
        key, about = str(item.id), _about(item)
        root = root_of.get((item.draft or {}).get("reply_to_ask")) or (by_about.get(about) if about else None) or key
        root_of[key] = root
        if about:
            by_about[about] = root
        chains.setdefault(root, []).append(item)
    for chain in chains.values():
        n, prev_answered = -1, False
        for item in chain:
            n = 0 if prev_answered else n + 1        # an answer starts the count again
            prev_answered = answered(item)
            out[str(item.id)] = {"answered": prev_answered, "follow_ups_sent": n, "follow_up_due": None}
        last, lead = chain[-1], leads.get(chain[-1].lead_id)
        # a thread's reply comes back through the thread's own date, an interview's check-ins are the app's
        # an email about no one the app knows (a test, a note to oneself) is not followed up
        known = any(i.lead_id or i.job_id or i.hiring_post_id or i.application_id for i in chain)
        if (not known or prev_answered or n >= MAX_FOLLOW_UPS or last.email_thread_id or replies_of(last)
                or (last.dedupe_key or "").startswith("interview_") or (lead is not None and lead.status == "skip")
                or {str(i.id) for i in chain} & drafting or (_about(last) and _about(last) in drafting)):
            continue
        out[str(last.id)]["follow_up_due"] = add_business_days(local_date(last.done_at), FOLLOW_UP_DAYS).isoformat()
    return out


def sent_rows(db, days: int = 30, limit: int = 500) -> list:
    """actions.sent_emails with whether each was answered, the follow-ups sent and when the next one is due."""
    from backend.curator import actions
    state = sent_state(db)
    blank = {"answered": False, "follow_ups_sent": 0, "follow_up_due": None}
    return [{**r, **state.get(r["id"], blank)} for r in actions.sent_emails(db, days=days, limit=limit)]


def follow_ups_due(db, today: Optional[date] = None) -> list:
    """The sent emails whose follow-up is due today or earlier, oldest first."""
    today = (today or local_today()).isoformat()
    due = [r for r in sent_rows(db, LOOKBACK_DAYS) if r["follow_up_due"] and r["follow_up_due"] <= today]
    return sorted(due, key=lambda r: r["follow_up_due"])
