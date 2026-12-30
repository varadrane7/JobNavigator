"""Tailored résumés made in the background, for a job, a hiring post or a pasted job description.

A hiring post often names no company and has no job behind it, so an email about it had no résumé to link. Here the
post's own text is the job description: the base résumé is the one of the post's lane, and the copy is named after
the company, else after the poster ("Backend → Jane Doe"). The tailoring itself is the pick-only one of the
Résumés screen (routes_resumes.build_tailored_copy); `start_rewrite` asks for the AI rewrite instead.

`start` answers the copy that already exists or launches one run per job, post or text. `for_ask` says which résumé
an email ask links or attaches, and whether it is ready. A run that failed never blocks an email: the base résumé
of the lane goes out instead.
"""
import asyncio
import hashlib
import logging
from types import SimpleNamespace
from typing import NamedTuple, Optional

from backend import job_monitor
from backend.models.db import Contact, HiringPost, Job, JobRun, Resume, SessionLocal

logger = logging.getLogger("jobnavigator.curator.post_resume")

JOB_TYPE = "tailor_resume"
READY, MAKING, FAILED, NONE = "ready", "making", "failed", "none"


class ResumeError(ValueError):
    """Why no résumé can be made, in words for the caller."""


def base_for_text(db, company: Optional[str], title: Optional[str], text: Optional[str]) -> Resume:
    """The base résumé of the lane the text reads as (curator/plan.lane), else the oldest base."""
    from backend import public_links
    from backend.curator import plan
    lane = plan.lane(SimpleNamespace(company=company, title=title, description=text))
    try:
        return public_links.base_for_lane(db, lane)
    except public_links.LinkError as e:
        raise ResumeError(str(e))


def post_title(post: HiringPost) -> str:
    return (post.roles or [""])[0]


def post_label(post: HiringPost) -> str:
    """What the copy is named after: the company, else the person who posted."""
    return (post.company or post.author_name or "hiring post").strip()


def _text_key(text: str, label: str) -> str:
    return "text:" + hashlib.sha1(f"{label}\n{text}".encode()).hexdigest()[:16]


def making(key: str) -> bool:
    return job_monitor.is_running(JOB_TYPE, key) is not None


def failed_keys(db) -> set:
    """The keys whose newest run ended without a copy (failed, or cut off by a restart)."""
    newest: dict = {}
    for r in db.query(JobRun).filter(JobRun.job_type == JOB_TYPE).order_by(JobRun.started_at.desc()).limit(200).all():
        newest.setdefault((r.meta or {}).get("key"), r.status)
    return {key for key, status in newest.items() if key and status != "completed"}


def post_state(db, post: HiringPost, failed: Optional[set] = None) -> str:
    """`failed` is failed_keys(db), read once by a caller with many posts."""
    if post.resume_id:
        return READY
    key = f"post:{post.id}"
    if making(key):
        return MAKING
    return FAILED if key in (failed_keys(db) if failed is None else failed) else NONE


def _on_loop(fn):
    """Run `fn` on the app's event loop, which launch_background needs: here when already on it, else through it
    from the worker thread a sync route runs in."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        import anyio.from_thread
        return anyio.from_thread.run_sync(fn)
    return fn()


def _existing(db, base: Optional[Resume], job=None, post=None, key: str = "") -> Optional[Resume]:
    if post is not None:
        copy = db.query(Resume).filter(Resume.id == post.resume_id).first() if post.resume_id else None
        return copy if copy is not None and (base is None or copy.parent_id == base.id) else None
    q = db.query(Resume).filter(Resume.is_base.isnot(True)).order_by(Resume.created_at.desc())
    if base is not None:
        q = q.filter(Resume.parent_id == base.id)
    if job is not None:
        # an AI rewrite is the user's to review: a pick-only request makes its own copy
        return next((r for r in q.filter(Resume.job_id == job.id).all()
                     if (r.json_data or {}).get("_tailor_mode") != "rewrite"), None)
    return next((r for r in q.filter(Resume.job_id.is_(None)).limit(200).all()
                 if ((r.json_data or {}).get("_tailor_context") or {}).get("key") == key), None)


def start(db, job: Optional[Job] = None, post: Optional[HiringPost] = None, text: Optional[str] = None,
          label: Optional[str] = None, base: Optional[Resume] = None) -> dict:
    """{"state": "ready", "resume_id", "name"} when the copy exists, else {"state": "making", "run_id"} of the run
    that makes it (the one already going, if any). A post about a stored job gets that job's copy. Commits what the
    caller has pending: the run's row is written on another connection."""
    if post is not None and job is None and post.job_id:
        job = db.query(Job).filter(Job.id == post.job_id).first()
    if job is not None:
        key, title, company = f"job:{job.id}", job.title, job.company
        jd, name = None, (f"{job.company} — {job.title}" if job.company else job.title or "")
        post = None
    elif post is not None:
        key, title, company = f"post:{post.id}", post_title(post), post.company
        jd, name = post.text, post_label(post)
    else:
        jd, name = str(text or "").strip(), str(label or "").strip()
        if not jd or not name:
            raise ResumeError("give job_id, post_id, or text with a label")
        key, title, company = _text_key(jd, name), "", None
    copy = _existing(db, base, job, post, key)
    if copy is not None:
        return {"state": READY, "resume_id": str(copy.id), "name": copy.name}
    base = base or base_for_text(db, company, title, jd if job is None else job.description)
    args = dict(base_id=base.id, jd=jd, title=title or "", company=company, label=name, key=key,
                job_id=job.id if job is not None else None, post_id=post.id if post is not None else None)
    db.commit()

    def launch():
        try:
            return job_monitor.launch_background(JOB_TYPE, _run, scope_key=key, meta={"key": key, "label": name},
                                                 func_kwargs=args, target_job_id=args["job_id"])
        except job_monitor.JobAlreadyRunningError:
            run = job_monitor.is_running(JOB_TYPE, key)
            if run is None:
                raise
            return str(run.run_id)
    try:
        return {"state": MAKING, "run_id": _on_loop(launch)}
    except (RuntimeError, job_monitor.JobAlreadyRunningError) as e:
        raise ResumeError(f"the résumé could not be started: {e}")


def start_rewrite(db, job: Optional[Job] = None, post: Optional[HiringPost] = None, text: Optional[str] = None,
                  label: Optional[str] = None, base: Optional[Resume] = None, notes: Optional[str] = None) -> dict:
    """{"state": "making", "run_id"} of the AI rewrite (routes_resumes.launch_tailor) of the base for a job, a post's
    text or a pasted text; the run already going for the same pair, if any. Always a new copy, and never linked to
    the post: the user reviews it first."""
    from fastapi import HTTPException
    from backend.api import routes_resumes as rr
    if post is not None and job is None and post.job_id:
        job = db.query(Job).filter(Job.id == post.job_id).first()
    if job is not None:
        company, title, jd = job.company, job.title, None
    elif post is not None:
        company, title, jd, label = post.company, post_title(post), post.text, post_label(post)
    else:
        company, title, jd = None, "", str(text or "").strip()
        if not jd or not str(label or "").strip():
            raise ResumeError("give job_id, post_id, or text with a label")
    base = base or base_for_text(db, company, title, jd if job is None else job.description)
    base_id, job_id = str(base.id), str(job.id) if job is not None else None
    db.commit()

    def launch():
        try:
            return rr.launch_tailor(db, base_id, job_id, jd, notes=notes, label=label)[0]
        except job_monitor.JobAlreadyRunningError:
            run = job_monitor.is_running(JOB_TYPE, rr.tailor_scope(base_id, job_id, (jd or "").strip()))
            if run is None:
                raise
            return str(run.run_id)
    try:
        return {"state": MAKING, "run_id": _on_loop(launch)}
    except HTTPException as e:
        raise ResumeError(str(e.detail))
    except (RuntimeError, job_monitor.JobAlreadyRunningError) as e:
        raise ResumeError(f"the résumé could not be started: {e}")


async def _run(base_id, jd, title, company, label, key, job_id=None, post_id=None) -> str:
    """The background worker: make the copy and link it to its post."""
    from fastapi import HTTPException
    from backend.api import routes_resumes as rr
    db = SessionLocal()
    try:
        base = db.query(Resume).filter(Resume.id == base_id).first()
        job = db.query(Job).filter(Job.id == job_id).first() if job_id else None
        if base is None or (job_id and job is None):
            raise RuntimeError("the base résumé or the job is gone")
        context = None
        if job is not None:
            jd = await rr._resolve_generation_jd(job, db)
        else:
            context = {"job_description": jd, "label": label, "key": key,
                       "hiring_post_id": str(post_id) if post_id else None}
        try:
            copy, _report = await rr.build_tailored_copy(db, base, jd, title, label, job=job, company=company,
                                                         context=context)
        except HTTPException as e:
            raise RuntimeError(str(e.detail))
        if post_id:
            post = db.query(HiringPost).filter(HiringPost.id == post_id).first()
            if post is not None:
                post.resume_id = copy.id
                db.commit()
        job_monitor.note_run_created(resume_id=copy.id)
        return f"Résumé ready: {copy.name}"
    finally:
        db.close()


# ── The résumé of an email ask ───────────────────────────────────────────────

class AskResume(NamedTuple):
    state: str                       # ready | making | failed (the base goes out instead) | none
    resume: Optional[Resume]
    job: Optional[Job]
    label: Optional[str]             # who the public link is for


def wanted(item) -> bool:
    """Whether the ask's email carries a résumé: picked, linked with {resume_link}, or to be attached."""
    d = item.draft or {}
    return bool(item.resume_id or d.get("attach_resume")
                or "{resume_link}" in (d.get("subject") or "") + (d.get("body") or ""))


def for_ask(db, item) -> AskResume:
    """The résumé picked for the ask, else its job's (the tailored copy or the lane's base), else its post's, else
    the base of the lane the email reads as."""
    from backend import public_links
    post = db.query(HiringPost).filter(HiringPost.id == item.hiring_post_id).first() if item.hiring_post_id else None
    job_id = item.job_id or (post.job_id if post is not None else None)
    job = db.query(Job).filter(Job.id == job_id).first() if job_id else None
    lead = db.query(Contact).filter(Contact.id == item.lead_id).first() if item.lead_id else None
    label = (job.company if job is not None else None) or (post_label(post) if post is not None else None) \
        or ((lead.company or lead.name) if lead is not None else None)
    if item.resume_id:
        picked = db.query(Resume).filter(Resume.id == item.resume_id).first()
        if picked is not None:
            return AskResume(READY, picked, job, label)
    state = READY
    try:
        if job is not None:
            if making(f"job:{job.id}"):
                return AskResume(MAKING, None, job, label)
            return AskResume(READY, public_links.resume_for_job(db, job), job, label)
        if post is not None:
            found = post_state(db, post)
            if found == MAKING:
                return AskResume(MAKING, None, None, label)
            copy = db.query(Resume).filter(Resume.id == post.resume_id).first() if post.resume_id else None
            if copy is not None:
                return AskResume(READY, copy, None, label)
            state = FAILED if found == FAILED else READY
            return AskResume(state, base_for_text(db, post.company, post_title(post), post.text), None, label)
        d = item.draft or {}
        return AskResume(state, base_for_text(db, lead.company if lead is not None else None, d.get("subject"),
                                              d.get("body")), None, label)
    except (public_links.LinkError, ResumeError):
        return AskResume(NONE, None, job, label)
