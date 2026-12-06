"""Asks around an interview, raised by the app for Varad.

When an application is at `interview`:

* prep (kind interview_prep): re-read the résumé sent and the posting, research the interviewer, write 3
  questions to ask. With an interview date (the next scheduled Interview row with a time) it comes at 18:00
  the evening before; without one, at once.
* thank-you (send_email with a draft): after the interview (an hour after its time), or the next morning when
  there is no date. To is the recruiter or hiring manager logged on the job when one has an email, else empty
  for Varad to fill; the parts only he can write are marked [FILL: ...] and the app will not send the draft
  while one is left.
* check-ins (send_email with a draft): 2 business days after the interview date (or the day it moved to
  interview), then every 4 days, at most 4. A new one closes the one before it.

Every ask has a dedupe key (interview_prep / interview_thanks / interview_follow_up : application : interview
or "none" [: n]), so each is raised once. When the application leaves `interview`, its open interview asks
are closed. An application whose interview (or move to interview, when undated) is more than STALE_DAYS old is
left alone, so turning this on does not raise asks for old interviews.
"""
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from backend.models.db import ActionItem, Application, Contact, Interview, Job, Persona, utcnow
from backend.tz import APP_TZ

logger = logging.getLogger("jobnavigator.curator.interviews")

PREP, THANKS, FOLLOW_UP = "interview_prep", "interview_thanks", "interview_follow_up"
PREP_HOUR = 18             # the evening before
THANKS_AFTER = timedelta(hours=1)
THANKS_WINDOW = timedelta(days=4)
FIRST_CHECK_IN_BUSINESS_DAYS = 2
CHECK_IN_EVERY_DAYS = 4
MAX_CHECK_INS = 4
STALE_DAYS = 14
FILL = "[FILL:"


def _aware(d: Optional[datetime]) -> Optional[datetime]:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def _local(d: datetime) -> datetime:
    return _aware(d).astimezone(APP_TZ)


def add_business_days(start: date, n: int) -> date:
    d = start
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def check_in_dates(base: date) -> list:
    """The MAX_CHECK_INS check-in dates after an interview on `base`. Pure."""
    first = add_business_days(base, FIRST_CHECK_IN_BUSINESS_DAYS)
    return [first + timedelta(days=CHECK_IN_EVERY_DAYS * i) for i in range(MAX_CHECK_INS)]


def entered_interview(app: Application) -> Optional[datetime]:
    """When the application first moved to interview (status history), else its last update."""
    for t in app.status_transitions or []:
        if t.get("to") == "interview" and t.get("at"):
            try:
                return _aware(datetime.fromisoformat(t["at"]))
            except (TypeError, ValueError):
                continue
    return _aware(app.updated_at)


def anchor(app: Application, now: datetime) -> tuple:
    """(interview or None, when, dated): the interview the asks are about. The next scheduled one with a time
    (or the one that just happened), else the latest past one, else the move to interview (undated)."""
    timed = sorted((i for i in (app.interviews or []) if i.when_at is not None and (i.status or "scheduled") != "cancelled"),
                   key=lambda i: _aware(i.when_at))
    upcoming = [i for i in timed if _aware(i.when_at) >= now - THANKS_WINDOW]
    if upcoming:
        return upcoming[0], _aware(upcoming[0].when_at), True
    if timed:
        return timed[-1], _aware(timed[-1].when_at), True
    return None, entered_interview(app), False


def recipient(db, job: Job) -> Optional[Contact]:
    """The recruiter or hiring manager logged on the job with an email, else anyone on it with one."""
    people = (db.query(Contact).filter(Contact.job_id == job.id, Contact.email.isnot(None), Contact.email != "")
              .order_by(Contact.last_action_at.desc().nullslast()).all())
    for roles in (("recruiter", "hiring_manager"), None):
        for c in people:
            if roles is None or c.kind in roles or c.audience in roles:
                return c
    return None


def signature(db) -> str:
    p = db.query(Persona).first()
    c = (p.contact or {}) if p is not None else {}
    name = " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x) or "Varad Rane"
    strip = lambda u: re.sub(r"^https?://(www\.)?", "", (u or "").strip()).rstrip("/")
    digits = re.sub(r"\D", "", c.get("phone") or "")
    phone = f"+1 {digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else (c.get("phone") or "")
    links = " | ".join(x for x in (strip(c.get("linkedin")), strip(c.get("github")), phone) if x)
    return f"{name}\nSoftware Engineer" + (f"\n{links}" if links else "")


def _first_name(person: Optional[Contact]) -> str:
    name = (person.name or "").strip().split() if person is not None else []
    return name[0] if name else f"{FILL} first name]"


def _when_text(when: datetime) -> str:
    loc = _local(when)
    return f"{loc:%a %b} {loc.day}, {loc:%I:%M %p}".replace(" 0", " ")


def prep_text(job: Job, iv: Optional[Interview], when: Optional[datetime], dated: bool, resume: Optional[str]) -> str:
    what = (iv.what if iv is not None and iv.what else "interview")
    head = f"Prep for your {what} with {job.company or 'the company'} ({job.title or 'the role'})"
    head += f" on {_when_text(when)}" if dated and when else ""
    return (f"{head}: 1) re-read the résumé you sent ({resume or 'the one on the application'}) and the job "
            "description; 2) research the people you are meeting (LinkedIn, their team, what they built or posted "
            "lately); 3) write down 3 questions to ask them. Open the job for the posting.")


def thanks_draft(db, job: Job, person: Optional[Contact]) -> dict:
    title = job.title or "the role"
    body = (f"Hi {_first_name(person)},\n\n"
            f"Thank you for your time today. I enjoyed talking about {FILL} a specific topic from the call]. "
            f"It made me more excited about the {title} role, especially {FILL} one detail].\n\n"
            "Please let me know if there is anything else I can share.\n\n"
            f"Best,\nVarad\n\n{signature(db)}")
    return {"to": [person.email] if person is not None else [], "cc": [],
            "subject": f"Thank you - {title} conversation", "body": body, "attachments": []}


def check_in_draft(db, job: Job, person: Optional[Contact], iv: Optional[Interview], when: datetime, n: int) -> dict:
    title = job.title or "the role"
    rnd = (iv.what if iv is not None and iv.what else "interview").strip()
    loc = _local(when)
    body = (f"Hi {_first_name(person)},\n\n"
            f"I wanted to check in on the {title} role after my {rnd[:1].lower() + rnd[1:]} "
            f"on {loc:%B} {loc.day}. I'm still very interested. Is there an update on timing, or anything else "
            "you need from me?\n\n"
            f"Best,\nVarad\n\n{signature(db)}")
    return {"to": [person.email] if person is not None else [], "cc": [],
            "subject": f"{title} - checking in", "body": body, "attachments": []}


def _exists(db, key: str) -> bool:
    return db.query(ActionItem.id).filter(ActionItem.dedupe_key == key).first() is not None


def _new(db, app: Application, job: Job, kind: str, key: str, text: str, draft: Optional[dict] = None,
         person: Optional[Contact] = None) -> ActionItem:
    item = ActionItem(owner="varad", kind=kind, status="open", text=text[:2000], job_id=job.id,
                      application_id=app.id, dedupe_key=key, draft=draft,
                      lead_id=person.id if person is not None else None,
                      resume_name=(app.cv_version_used or None) if kind == PREP else None)
    db.add(item)
    db.flush()          # the session does not autoflush: later _exists checks must see it
    return item


def close_finished(db) -> int:
    """Close the open interview asks of applications no longer at interview. Does not commit."""
    rows = (db.query(ActionItem, Application).join(Application, Application.id == ActionItem.application_id)
            .filter(ActionItem.status != "done", ActionItem.dedupe_key.like("interview\\_%", escape="\\"),
                    Application.status != "interview").all())
    for item, app in rows:
        item.status, item.done_at = "done", utcnow()
        item.result = f"closed: the application moved to {app.status}"
    return len(rows)


def raise_interview_asks(db, now: Optional[datetime] = None) -> list:
    """Raise the interview asks that have come due; returns the new items. Does not commit."""
    now = _aware(now) or datetime.now(timezone.utc)
    today = _local(now).date()
    close_finished(db)
    new = []
    apps = (db.query(Application, Job).join(Job, Job.id == Application.job_id)
            .filter(Application.status == "interview").all())
    for app, job in apps:
        try:
            iv, when, dated = anchor(app, now)
            if when is None or when < now - timedelta(days=STALE_DAYS):
                continue
            part = str(iv.id) if iv is not None else "none"
            person = recipient(db, job)
            local_when = _local(when)

            # prep: 18:00 the evening before a dated interview (at once when that has passed), else at once
            key = f"{PREP}:{app.id}:{part}"
            if not _exists(db, key):
                due = (datetime.combine(local_when.date() - timedelta(days=1), time(PREP_HOUR), APP_TZ)
                       if dated else now)
                if now >= due and (not dated or now < when):
                    new.append(_new(db, app, job, PREP, key, prep_text(job, iv, when, dated, app.cv_version_used)))

            # thank-you: an hour after a dated interview; the next morning after an undated move to interview
            key = f"{THANKS}:{app.id}:{part}"
            if dated:
                thanks_due = when + THANKS_AFTER
            else:
                thanks_due = datetime.combine(local_when.date() + timedelta(days=1), time(8), APP_TZ)
            if not _exists(db, key) and thanks_due <= now <= thanks_due + THANKS_WINDOW:
                text = (f"Send a thank-you to {job.company or 'the company'} for the {(iv.what if iv else None) or 'interview'}"
                        f" ({job.title or 'the role'}) within 24 hours. Fill in the [FILL: ...] parts"
                        + ("" if person is not None else " and the To address (the interviewer or recruiter)")
                        + ", then Send.")
                new.append(_new(db, app, job, "send_email", key, text, thanks_draft(db, job, person), person))

            # check-ins: +2 business days, then every 4 days, at most 4
            due_dates = check_in_dates(local_when.date())
            for n in range(MAX_CHECK_INS, 0, -1):          # the latest one due, once
                if due_dates[n - 1] > today:
                    continue
                key = f"{FOLLOW_UP}:{app.id}:{part}:{n}"
                if _exists(db, key):
                    break
                for old in (db.query(ActionItem).filter(ActionItem.application_id == app.id,
                                                        ActionItem.dedupe_key.like(f"{FOLLOW_UP}:{app.id}:{part}:%"),
                                                        ActionItem.status != "done").all()):
                    old.status, old.done_at, old.result = "done", utcnow(), "replaced by the next check-in"
                text = (f"Check in with {job.company or 'the company'} on the {job.title or 'role'} "
                        f"({n} of {MAX_CHECK_INS}; no update since the {(iv.what if iv else None) or 'interview'})."
                        + ("" if person is not None else " Add the To address, then Send.")
                        + (" Last one: after this, assume they moved on." if n == MAX_CHECK_INS else ""))
                new.append(_new(db, app, job, "send_email", key, text, check_in_draft(db, job, person, iv, when, n),
                                person))
                break
        except Exception as e:
            logger.warning(f"interview asks for application {app.id} failed: {e}")
    return new


async def run(db, now: Optional[datetime] = None) -> int:
    """Raise what is due, commit, and push each new ask to Telegram. Returns how many were raised."""
    from backend.curator import actions
    new = raise_interview_asks(db, now)
    db.commit()
    for item in new:
        await actions.push_ask(db, item)
    return len(new)
