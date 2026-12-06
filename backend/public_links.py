"""Public résumé links: https://<host>/r/<token> serves a résumé's PDF with no sign-in.

A link is a TracerLink row with kind "public_pdf" (the table the /cv/{token} contact redirects use), so the
token namespace, the click log (TracerClickEvent) and the per-résumé tracer stats are shared. The token is
10 random URL-safe characters (secrets, 56 bits); revoking sets is_active false and the URL answers 404.

One link per (résumé, job): `for_resume` makes or returns the link of a résumé, optionally for a job or a
purpose ("LinkedIn featured", a company); `for_job` picks the job's tailored copy if there is one, else the
base résumé of the job's lane (curator/plan.py). The first open by a new visitor (an IP /24 not seen on this
link before, not a bot, not the signed-in owner) sends one Telegram line, at most one per link per
NOTIFY_DEBOUNCE.
"""
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.models.db import Job, Resume, TracerClickEvent, TracerLink

logger = logging.getLogger("jobnavigator.public_links")

KIND = "public_pdf"
PATH = "/r/"
TOKEN_BYTES = 7                      # 10 characters: the width of tracer_links.token
NOTIFY_DEBOUNCE = timedelta(minutes=30)
DEFAULT_BASE = "https://jobs.varadrane.com"


class LinkError(ValueError):
    """What was wrong with the request, in words for the caller."""


def base_url(db) -> str:
    from backend.accounts.settings import get_setting
    base = (get_setting(db, "tracer_links_base_url", "") or "").strip()
    if not base:
        base = (os.environ.get("OIDC_PUBLIC_URL") or os.environ.get("GMAIL_PUBLIC_URL") or DEFAULT_BASE).strip()
    return base.rstrip("/")


def url_of(db, link: TracerLink) -> str:
    return f"{base_url(db)}{PATH}{link.token}"


def lane_of(resume: Resume) -> str:
    """The base résumé's name: "Full-stack & AI" for a base and for "Full-stack & AI → Stripe"."""
    return (resume.name or "résumé").split(" → ")[0].strip() or "résumé"


def _any_account(db):
    return db.query(TracerLink).execution_options(jn_unscoped=True)


def _new_token(db) -> str:
    for _ in range(50):
        token = secrets.token_urlsafe(TOKEN_BYTES)
        if _any_account(db).filter(TracerLink.token == token).first() is None:
            return token
    raise LinkError("could not find a free token")


def find_resume(db, ref) -> Resume:
    """A résumé of the current account by id or exact name (case-insensitive)."""
    import uuid
    ref = str(ref or "").strip()
    if not ref:
        raise LinkError("give a résumé id or name")
    try:
        rid = uuid.UUID(ref)
    except ValueError:
        rid = None
    q = db.query(Resume)
    r = q.filter(Resume.id == rid).first() if rid else None
    if r is None:
        from sqlalchemy import func
        r = q.filter(func.lower(Resume.name) == ref.lower()).order_by(Resume.is_base.desc()).first()
    if r is None:
        raise LinkError(f"no such résumé: {ref}")
    return r


def resume_for_job(db, job: Job) -> Resume:
    """The job's tailored copy (newest) if it has one, else the base résumé of its lane."""
    from backend.curator import plan
    copy = (db.query(Resume).filter(Resume.job_id == job.id, Resume.is_base.isnot(True))
            .order_by(Resume.created_at.desc()).first())
    if copy is not None:
        return copy
    name = plan.base_resumes_by_lane(db).get(plan.lane(job))
    base = db.query(Resume).filter(Resume.is_base.is_(True), Resume.name == name).first() if name else None
    if base is None:
        base = db.query(Resume).filter(Resume.is_base.is_(True)).order_by(Resume.created_at).first()
    if base is None:
        raise LinkError("there is no base résumé to link")
    return base


def for_resume(db, resume: Resume, job: Optional[Job] = None, purpose: Optional[str] = None) -> tuple:
    """(link, created): the active public link of `resume` for `job` (None: the résumé's own link), made when
    missing. Commits a new link."""
    q = db.query(TracerLink).filter(TracerLink.kind == KIND, TracerLink.resume_id == resume.id,
                                    TracerLink.is_active.is_(True))
    q = q.filter(TracerLink.job_id == job.id) if job is not None else q.filter(TracerLink.job_id.is_(None))
    link = q.order_by(TracerLink.created_at).first()
    if link is not None:
        return link, False
    label = (purpose or (job.company if job is not None else None) or "general").strip()[:200]
    link = TracerLink(token=_new_token(db), resume_id=resume.id, kind=KIND, job_id=job.id if job else None,
                      source_label=label, destination_url="")
    link.destination_url = url_of(db, link)          # /cv/{token} for this token lands on the PDF too
    db.add(link)
    db.commit()
    return link, True


def for_job(db, job: Job, purpose: Optional[str] = None) -> tuple:
    """(link, created) for the résumé a job should get (resume_for_job)."""
    resume = resume_for_job(db, job)
    return for_resume(db, resume, job=job, purpose=purpose)


def describe(db, link: TracerLink, created: Optional[bool] = None) -> dict:
    from sqlalchemy import func
    resume = db.get(Resume, link.resume_id) if link.resume_id else None
    opens = (db.query(func.count(TracerClickEvent.id))
             .filter(TracerClickEvent.tracer_link_id == link.id, TracerClickEvent.is_likely_bot.is_(False)).scalar())
    last = (db.query(func.max(TracerClickEvent.clicked_at))
            .filter(TracerClickEvent.tracer_link_id == link.id, TracerClickEvent.is_likely_bot.is_(False)).scalar())
    out = {"url": url_of(db, link), "token": link.token, "active": bool(link.is_active),
           "resume_id": str(link.resume_id) if link.resume_id else None,
           "resume": resume.name if resume else None, "kind": ("tailored" if resume is not None and not resume.is_base
                                                               else "base"),
           "for": link.source_label, "job_id": str(link.job_id) if link.job_id else None,
           "opens": opens or 0, "last_opened": last.isoformat() if last else None,
           "created": link.created_at.isoformat() if link.created_at else None}
    if created is not None:
        out["created_now"] = created
    return out


def list_links(db, active_only: bool = True) -> list:
    q = db.query(TracerLink).filter(TracerLink.kind == KIND)
    if active_only:
        q = q.filter(TracerLink.is_active.is_(True))
    return [describe(db, l) for l in q.order_by(TracerLink.created_at.desc()).all()]


def revoke(db, token: str) -> TracerLink:
    link = db.query(TracerLink).filter(TracerLink.kind == KIND, TracerLink.token == str(token or "")).first()
    if link is None:
        raise LinkError("no such link")
    link.is_active = False
    db.commit()
    return link


# ── Opens ────────────────────────────────────────────────────────────────────

def is_new_visitor(db, link: TracerLink, event: TracerClickEvent) -> bool:
    """No earlier human open of this link from the same network (IP /24 hash)."""
    if event.is_likely_bot:
        return False
    q = db.query(TracerClickEvent.id).filter(TracerClickEvent.tracer_link_id == link.id,
                                             TracerClickEvent.id != event.id,
                                             TracerClickEvent.is_likely_bot.is_(False))
    q = q.filter(TracerClickEvent.ip_hash == event.ip_hash) if event.ip_hash else q.filter(
        TracerClickEvent.ip_hash.is_(None))
    return q.first() is None


def should_notify(link: TracerLink, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    last = link.notified_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return last is None or now - last >= NOTIFY_DEBOUNCE


def open_line(db, link: TracerLink) -> str:
    import html
    resume = db.get(Resume, link.resume_id) if link.resume_id else None
    lane = lane_of(resume) if resume else "résumé"
    what = link.source_label or "general"
    return f"📄 Your {html.escape(lane)} resume was opened (link for {html.escape(what)})"


async def notify_open(db, link: TracerLink) -> bool:
    """The Telegram line for a first open; stamps notified_at. Never raises."""
    try:
        from backend.notifier import telegram as tg
        link.notified_at = datetime.now(timezone.utc)
        db.commit()
        chat_id, token = tg.resolve_target()
        if not chat_id:
            return False
        return bool(await tg._send_message(chat_id, open_line(db, link), **tg._bot(token)))
    except Exception as e:
        logger.warning(f"resume-open notice failed: {e}")
        return False
