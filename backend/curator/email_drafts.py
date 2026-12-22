"""Draft an email for Varad to approve (the connector's draft_email): a send_email ask with everything the send
needs. Nothing here sends; only curator/mailer.send_ask does, on Varad's tap.

What is left out is worked out from what the email is about: the recipient, a reply's subject and threading
headers, the job, the lead and the résumé. A draft about a hiring post with no job starts the tailoring of a
résumé for that post (curator/post_resume.py) when it has none.
"""
import logging
from typing import Optional

from backend.curator import actions, email_threads, post_resume, quarantine
from backend.models.db import ActionItem, Contact, EmailThread, HiringPost, Job

logger = logging.getLogger("jobnavigator.curator.email_drafts")


def _reply_subject(subject: Optional[str]) -> Optional[str]:
    text = (subject or "").strip()
    return text if not text or text.lower().startswith("re:") else f"Re: {text}"


def create(db, body: str, to=None, cc=None, subject: Optional[str] = None, lead: Optional[Contact] = None,
           job: Optional[Job] = None, post: Optional[HiringPost] = None, thread: Optional[EmailThread] = None,
           earlier: Optional[ActionItem] = None, resume: Optional[str] = None, attach_resume: bool = False,
           why: Optional[str] = None, agent: Optional[str] = None) -> ActionItem:
    """The new ask, committed. `earlier` is an email already sent from the app that this one follows up;
    `resume` is auto (None), none, or a résumé's id or name. Raises actions.ActionError."""
    from backend import public_links
    get = lambda model, ref: db.query(model).filter(model.id == ref).first() if ref else None
    application_id, extra = None, {}
    if earlier is not None:
        if earlier.kind != "send_email" or not (earlier.result or "").startswith("Sent:"):
            raise actions.ActionError("reply_to_ask must be an email that was already sent from the app")
        old = earlier.draft or {}
        to, subject = to or old.get("to"), subject or _reply_subject(old.get("subject"))
        lead, job = lead or get(Contact, earlier.lead_id), job or get(Job, earlier.job_id)
        post, thread = post or get(HiringPost, earlier.hiring_post_id), thread or get(EmailThread, earlier.email_thread_id)
        application_id = earlier.application_id
        extra = {"reply_to_ask": str(earlier.id),
                 **email_threads.reply_headers(old.get("message_id"), old.get("references"))}
    if thread is not None:
        to = to or ([thread.from_email] if thread.from_email else None)
        subject = subject or _reply_subject(thread.subject)
        lead, job = lead or get(Contact, thread.lead_id), job or get(Job, thread.job_id)
        application_id = application_id or thread.application_id
        # their latest message is what this answers, unless the follow-up comes after our own last email
        if earlier is None or not extra.get("in_reply_to"):
            extra.update(email_threads.reply_headers(thread.message_id, thread.references_text))
    if post is not None:
        to, job = to or ([post.email] if post.email else None), job or get(Job, post.job_id)
    if lead is not None:
        to = to or ([lead.email] if lead.email else None)
        job = job or (get(Job, lead.job_id) if post is None else None)
    draft = actions.clean_draft(db, {"to": to, "cc": cc, "subject": subject, "body": body})
    blocked = quarantine.block_of(db, urls=(lead.linkedin_url if lead is not None else None,
                                            post.author_url if post is not None else None),
                                  emails=draft["to"] + draft["cc"])
    if blocked is not None:
        raise actions.ActionError(quarantine.refusal(blocked))
    choice = str(resume or "auto").strip()
    no_resume, picked = choice.lower() == "none", None
    if no_resume and (attach_resume or "{resume_link}" in draft["subject"] + draft["body"]):
        raise actions.ActionError("resume is none, but the draft links or attaches one")
    if not no_resume and choice.lower() != "auto":
        try:
            picked = public_links.find_resume(db, choice)
        except public_links.LinkError as e:
            raise actions.ActionError(str(e))
    if attach_resume:
        extra["attach_resume"] = True
    if not draft["to"]:
        raise actions.ActionError("no recipient: give to, or find the address first (email_candidates), or contact "
                                  "the person on LinkedIn")
    item = actions.create_ask(db, {
        "kind": "send_email", "text": why or f"Email to {', '.join(draft['to'])}: {draft['subject']}"[:actions.MAX_TEXT],
        "draft": draft, "draft_extra": extra, "lead_id": lead.id if lead is not None else None, "job": job,
        "post": post, "thread": thread, "resume_row": picked, "application_id": application_id, "agent": agent})
    if thread is not None:
        thread.state = "needs_varad"
    db.commit()
    if post is not None and job is None and picked is None and not no_resume and not post.resume_id:
        try:
            post_resume.start(db, post=post)
        except Exception as e:          # the draft stands: the base résumé of the lane goes out instead
            db.rollback()
            logger.warning(f"could not start the résumé of hiring post {post.id}: {type(e).__name__}: {e}")
    return item


def resume_info(db, item: ActionItem) -> dict:
    """{id, name, state, url} of the résumé the ask's email carries; url is its page in the dashboard. Reads only."""
    if item.kind != "send_email" or not item.draft or not post_resume.wanted(item):
        return {"id": None, "name": item.resume_name, "state": post_resume.NONE, "url": None}
    found = post_resume.for_ask(db, item)
    r = found.resume
    return {"id": str(r.id) if r is not None else None, "name": r.name if r is not None else item.resume_name,
            "state": found.state, "url": f"/resumes/{r.id}" if r is not None else None}
