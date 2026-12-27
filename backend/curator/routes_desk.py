"""API for the approval screens (Today, People, Emails): what waits for Varad, the tracked email threads, sent
emails, flagged profiles and the day-by-day outreach history. The rules are in the modules it calls."""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.models.db import ActionItem, EmailThread, HiringPost, QuarantinedProfile, Resume, get_db

router = APIRouter(tags=["curator"])
MAX_ROWS = 500


def _group(item: ActionItem) -> str:
    if item.kind == "apply":
        return "other"
    if item.kind == "send_email":
        return "emails"
    if item.kind in ("send_resume", "reply_decision") or item.lead_id or "linkedin.com" in (item.link or "").lower():
        return "people"
    return "other"


def approval_row(db, item: ActionItem) -> dict:
    """The ask as actions.row, with the post it is about, the email thread it answers and the résumé it carries."""
    from sqlalchemy import func
    from backend.curator import actions, email_drafts
    get = lambda model, ref: db.query(model).filter(model.id == ref).first() if ref else None
    post, thread = get(HiringPost, item.hiring_post_id), get(EmailThread, item.email_thread_id)
    resume = email_drafts.resume_info(db, item)
    if item.kind != "send_email" and item.resume_name:       # named by the agent: link it when it is a stored one
        named = (db.query(Resume).filter(func.lower(Resume.name) == item.resume_name.lower())
                 .order_by(Resume.is_base.desc()).first())
        if named is not None:
            resume = {"id": str(named.id), "name": named.name, "state": "ready", "url": f"/resumes/{named.id}"}
    return {**actions.row(db, item),
            "post": {"id": str(post.id), "author": post.author_name, "url": post.post_url} if post is not None else None,
            "thread": {"id": str(thread.id), "subject": thread.subject} if thread is not None else None,
            "resume": resume}


@router.get("/approvals", summary="What waits for Varad: email drafts, people decisions and the rest")
def approvals(db: Session = Depends(get_db)):
    from backend.curator import actions
    out = {"emails": [], "people": [], "other": []}
    for item in actions.open_items(db, actions.VARAD):
        out[_group(item)].append(approval_row(db, item))
    return {**out, "total": sum(len(v) for v in out.values())}


@router.get("/emails/threads", summary="Tracked email threads, latest first")
def email_threads_list(state: Optional[str] = Query(None, description="Comma-separated states"),
                       q: Optional[str] = Query(None, description="Sender, subject or summary"),
                       limit: int = Query(200, ge=1, le=MAX_ROWS), db: Session = Depends(get_db)):
    from backend.curator import email_threads as et
    try:
        query = et.query(db, state=state, text=q)
    except et.ThreadError as e:
        raise HTTPException(422, str(e))
    return {"total": query.count(), "threads": [et.row(db, t) for t in query.limit(limit).all()]}


class ThreadPatch(BaseModel):
    model_config = {"extra": "forbid"}
    state: Optional[str] = None
    next_step: Optional[str] = None
    due_on: Optional[date] = None


@router.patch("/emails/threads/{thread_id}", summary="Move an email thread along (state, next step, date)")
def email_thread_patch(thread_id: str, body: ThreadPatch, db: Session = Depends(get_db)):
    """A thread set to waiting with a due_on is back in the email agent's queue on that day."""
    from backend.curator import email_threads as et
    try:
        t = et.get(db, thread_id)
    except et.ThreadError as e:
        raise HTTPException(404, str(e))
    data = body.model_dump(exclude_unset=True)
    if data.get("state") is None:
        data.pop("state", None)
    if "state" in data and data["state"] not in et.STATES:
        raise HTTPException(422, "state must be one of " + ", ".join(et.STATES))
    for k, v in data.items():
        setattr(t, k, v)
    db.commit()
    return et.row(db, t)


@router.get("/emails/sent", summary="Emails sent from the app: answered or not, follow-ups sent, next one due")
def emails_sent(days: int = Query(30, ge=1, le=365), db: Session = Depends(get_db)):
    from backend.curator import email_threads as et
    return {"sent": et.sent_rows(db, days=days, limit=MAX_ROWS)}


@router.get("/quarantine", summary="Flagged LinkedIn profiles, newest first")
def quarantine_list(state: Optional[str] = Query(None, description="suspect, quarantined, cleared (comma-separated)"),
                    limit: int = Query(200, ge=1, le=MAX_ROWS), db: Session = Depends(get_db)):
    from backend.curator import quarantine as qn
    try:
        query = qn.profiles(db, state=state)
    except qn.QuarantineError as e:
        raise HTTPException(422, str(e))
    return {"total": query.count(), "profiles": [qn.row(p) for p in query.limit(limit).all()]}


class QuarantinePatch(BaseModel):
    model_config = {"extra": "forbid"}
    state: str                         # cleared | quarantined
    reason: Optional[str] = None


@router.patch("/quarantine/{quarantine_id}", summary="Clear or quarantine a flagged profile")
def quarantine_patch(quarantine_id: str, body: QuarantinePatch, db: Session = Depends(get_db)):
    """Varad's own decision: his reason stands in for the evidence when the row has none."""
    from backend.accounts.owned import get_owned_or_404
    from backend.curator import quarantine as qn
    profile = get_owned_or_404(db, QuarantinedProfile, quarantine_id, "No such profile")
    try:
        qn.decide(db, profile, body.state, body.reason)
    except qn.QuarantineError as e:
        db.rollback()
        raise HTTPException(422, str(e))
    db.commit()
    return qn.row(profile)


@router.get("/outreach/history", summary="What was done each day: people (LinkedIn) and email")
def outreach_history(days: int = Query(14, ge=1, le=90), lane: Optional[str] = Query(None, pattern="^(people|email)$"),
                     db: Session = Depends(get_db)):
    from backend.curator import history
    return {"days": history.days(db, days, lane)}
