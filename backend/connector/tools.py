"""The connector's operations, run through the two MCP tools read and execute (backend/mcp_server.py,
backend/connector/ops.py) next to the REST-backed ones.

Each tool answers one question with the fewest fields that answer it: lists are short rows
with ids, and a `get_*` tool returns one item in full. Empty fields are left out. A tool runs
inside the caller's account context, so every query sees that account's rows only.

A tool is `Tool(name, description, input schema, function, write)`; `write` tools need a
token with the write scope and are hidden from a read-only one.
"""
import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from sqlalchemy import func, or_

import re

from backend.models.db import (ActivityLog, Application, Contact, EmailThread, HiringPost, Interview, Job, JobRun,
                               Persona, Resume, utcnow)
from backend.tz import local_today

DESCRIPTION_CHARS = 6000
MAX_ROWS = 50


class ToolError(Exception):
    """A message for the model: what was wrong with the call."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict
    fn: Callable
    write: bool = False
    title: str = ""


# ── Helpers ──────────────────────────────────────────────────────────────────

def _lean(value):
    """Drop None, empty strings and empty containers, recursively."""
    if isinstance(value, dict):
        out = {k: _lean(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_lean(v) for v in value]
    return value


def _day(value) -> Optional[str]:
    if value is None:
        return None
    return (value.date() if isinstance(value, datetime) else value).isoformat()


def _limit(args: dict, default: int) -> int:
    try:
        return max(1, min(MAX_ROWS, int(args.get("limit") or default)))
    except (TypeError, ValueError):
        return default


def _offset(args: dict) -> int:
    try:
        return max(0, int(args.get("offset") or 0))
    except (TypeError, ValueError):
        return 0


def _since(args: dict, key: str = "since_days") -> Optional[datetime]:
    try:
        days = int(args.get(key) or 0)
    except (TypeError, ValueError):
        days = 0
    return datetime.now(timezone.utc) - timedelta(days=days) if days > 0 else None


def _uuid(value, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, AttributeError, TypeError):
        raise ToolError(f"{what} must be an id from a list tool, got {value!r}")


def _date(value, what: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ToolError(f"{what} must be a date like 2026-01-31")


def _moment(value, what: str) -> Optional[datetime]:
    """An ISO date or time (UTC when it names no zone), or None."""
    if value in (None, ""):
        return None
    try:
        moment = datetime.fromisoformat(str(value).strip())
    except ValueError:
        raise ToolError(f"{what} must be an ISO time like 2026-01-31 or 2026-01-31T09:00:00Z")
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _like(column, text: str):
    return column.ilike(f"%{text.strip()}%")


def _job(db, ref) -> Job:
    """A job by id or by the short number the dashboard shows (#1234)."""
    text = str(ref or "").strip().lstrip("#")
    job = None
    if text.isdigit():
        job = db.query(Job).filter(Job.short_id == int(text)).first()
    elif text:
        job = db.query(Job).filter(Job.id == _uuid(text, "job_id")).first()
    if job is None:
        raise ToolError(f"No job {ref!r}")
    return job


def _pay(job: Job) -> Optional[str]:
    lo, hi = job.salary_min, job.salary_max
    if not lo and not hi:
        return None
    k = lambda n: f"{round(n / 1000)}k"
    return f"{k(lo)}-{k(hi)}" if lo and hi and lo != hi else k(lo or hi)


def _job_row(job: Job) -> dict:
    return {"id": str(job.id), "no": job.short_id, "company": job.company, "title": job.title,
            "location": job.location, "pay": _pay(job),
            "fit": round(job.best_cv_score) if job.best_cv_score is not None else None,
            "kw": job.ats_coverage,
            "status": job.status, "h1b": job.h1b_verdict, "posted": _day(job.posted_at or job.discovered_at),
            "everify": _everify_of(job)}


def _everify_of(job: Job) -> str:
    """yes | no | unknown, shown only (curator/everify.py)."""
    from sqlalchemy.orm import object_session
    from backend.curator import everify
    sess = object_session(job)
    return everify.flag(sess, job.company, job.description) if sess is not None else "unknown"


# ── Read tools ───────────────────────────────────────────────────────────────

def overview(db, args):
    today = local_today()
    now = datetime.now(timezone.utc)
    week, month = now - timedelta(days=7), now - timedelta(days=30)
    jobs = dict(db.query(Job.status, func.count()).group_by(Job.status).all())
    apps = dict(db.query(Application.status, func.count()).group_by(Application.status).all())
    total_apps = sum(apps.values())
    heard = sum(n for s, n in apps.items() if s in ("interview", "offer", "rejected"))
    leads = dict(db.query(Contact.status, func.count()).group_by(Contact.status).all())
    upcoming = (db.query(Interview, Application).join(Application, Interview.application_id == Application.id)
                .filter(Interview.status == "scheduled", Interview.when_at >= now)
                .order_by(Interview.when_at).limit(5).all())
    due_apps = (db.query(Application).filter(Application.next_action_date.isnot(None),
                                             Application.next_action_date <= today,
                                             Application.status.in_(("applied", "interview"))).count())
    return {
        "date": today.isoformat(),
        "jobs": {"in_feed": sum(n for s, n in jobs.items() if s not in ("duplicate", "ignored")),
                 "new": jobs.get("new", 0), "saved": jobs.get("saved", 0),
                 "found_last_7d": db.query(Job).filter(Job.discovered_at >= week, Job.status != "duplicate").count(),
                 "curated_today": db.query(Job).filter(Job.curated_on == today, Job.curated_rank.isnot(None)).count()},
        "applications": {"total": total_apps, "by_status": apps,
                         "sent_last_7d": db.query(Application).filter(Application.applied_at >= week).count(),
                         "sent_last_30d": db.query(Application).filter(Application.applied_at >= month).count(),
                         "heard_back_pct": round(100 * heard / total_apps) if total_apps else None,
                         "interview_pct": round(100 * (apps.get("interview", 0) + apps.get("offer", 0)) / total_apps)
                         if total_apps else None,
                         "acknowledged_pct": round(100 * db.query(Application).filter(
                             Application.acknowledged_at.isnot(None)).count() / total_apps) if total_apps else None,
                         "next_step_due": due_apps},
        "interviews_upcoming": [{"when": i.when_at.isoformat() if i.when_at else None, "what": i.what,
                                 "where": i.where_text, "company": a.job.company if a.job else None,
                                 "title": a.job.title if a.job else None, "application_id": str(a.id)}
                                for i, a in upcoming],
        "leads": {"by_status": leads,
                  "due_today": db.query(Contact).filter(Contact.next_action_at.isnot(None),
                                                        Contact.next_action_at <= today,
                                                        Contact.status.notin_(("skip", "referral"))).count()},
    }


# ── Insights ─────────────────────────────────────────────────────────────────

_LANES = (("fullstack", r"full.?stack"), ("fde / applied", r"forward deployed|solutions|applied ai"),
          ("ml / ai", r"machine learning|\bml\b|research|data scien|\bai\b"), ("frontend", r"front.?end"),
          ("platform / infra", r"platform|infra|cloud|devops|\bsre\b|reliab"), ("security", r"security"),
          ("backend", r"back.?end"))
_SENIOR = re.compile(r"\b(senior|sr\.?|staff|principal|lead|manager|director|architect|iii|iv)\b", re.I)
_JOURNAL = "journal"


def _lane(title: str) -> str:
    return next((name for name, rx in _LANES if re.search(rx, title or "", re.I)), "generic swe / other")


def _age_bucket(days) -> str:
    if days is None:
        return "unknown"
    return "0-2 days" if days <= 2 else "3-7 days" if days <= 7 else "8-14 days" if days <= 14 else "15+ days"


def _tally(rows: list, key) -> list:
    """[{group, applied, rejected, interviews, heard_pct}] for `rows` of (application, job), largest first.
    Interviews count applications that ever reached interview or offer (status_transitions)."""
    from backend.curator import patterns as pt
    groups: dict = {}
    for a, j in rows:
        g = groups.setdefault(key(a, j) or "(none)", [0, 0, 0, 0])
        g[0] += 1
        g[1] += a.status == "rejected"
        g[2] += pt.interviewed(a)
        g[3] += a.status != "applied" or a.last_email_received is not None
    return [{"group": k, "applied": n, "rejected": rej, "interviews": iv, "heard_pct": round(100 * heard / n)}
            for k, (n, rej, iv, heard) in sorted(groups.items(), key=lambda kv: -kv[1][0])]


def _ordered(rows: list, order) -> list:
    rank = {k: i for i, k in enumerate(order)}
    return sorted(rows, key=lambda r: rank.get(r["group"], len(rank)))


def insights(db, args):
    from backend.curator import history, patterns as pt
    since = _since(args)
    q = db.query(Application, Job).join(Job, Application.job_id == Job.id)
    if since is not None:
        q = q.filter(Application.applied_at >= since)
    rows = q.all()
    contacted = {(c or "").strip().lower() for (c,) in db.query(Contact.company).filter(
        Contact.status.in_(("requested", "connected", "messaged", "replied", "referral"))).all() if c}

    def age(a, j):
        seen = j.posted_at or j.discovered_at
        if not a.applied_at or not seen:
            return None
        aware = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)   # SQLite hands back naive times
        return (aware(a.applied_at) - aware(seen)).days

    def week(a, j):
        d = a.applied_at.date() if a.applied_at else None
        return (d - timedelta(days=d.weekday())).isoformat() if d else None

    # a lead closed later still counts as contacted, and as replied when its history says so
    answered = {(d or {}).get("lead_id") for (d,) in db.query(ActivityLog.details).filter(
        ActivityLog.type == history.TYPE).all() if (d or {}).get("what") in ("replied", "referral")}
    by_role, by_kind = {}, {}
    for lead_id, status, role, kind, invited, messaged in db.query(
            Contact.id, Contact.status, Contact.kind, Contact.lead_kind, Contact.invited_on, Contact.contacted_on).all():
        replied = status in ("replied", "referral") or str(lead_id) in answered
        if replied or invited or messaged or status in ("requested", "connected", "messaged"):
            r = by_role.setdefault(role or "unknown", {"contacted": 0, "replied": 0, "referral": 0})
            r["contacted"] += 1
            r["replied"] += replied
            r["referral"] += status == "referral"
            by_kind[kind or "job"] = by_kind.get(kind or "job", 0) + 1
    runs = (db.query(JobRun).filter(JobRun.job_type.in_(("curate", "network_scout")))
            .order_by(JobRun.started_at.desc()).limit(6).all())
    n = len(rows)
    acked = sum(a.acknowledged_at is not None for a, _ in rows)
    return {
        "window": f"last {args['since_days']} days" if since is not None else "all time",
        "applications": n,
        "interviews": sum(a.status in ("interview", "offer") for a, _ in rows),
        "acknowledged": acked, "acknowledged_pct": round(100 * acked / n) if n else None,
        "by_source": _tally(rows, lambda a, j: j.source)[:12],
        "by_lane": _tally(rows, lambda a, j: _lane(j.title)),
        "by_resume": _tally(rows, lambda a, j: (a.cv_version_used or "").split(" → ")[0] or "(not recorded)")[:8],
        "by_posting_age": _tally(rows, lambda a, j: _age_bucket(age(a, j))),
        "by_sponsor_record": _tally(rows, lambda a, j: j.h1b_verdict or "unknown"),
        "by_keyword_coverage": _ordered(_tally(rows, pt.job_coverage), pt.COVERAGE_BANDS),
        "by_fit": _ordered(_tally(rows, pt.job_fit), pt.FIT_BANDS),
        "by_tailored_coverage": _ordered(_tally(rows, pt.tailored_coverage), ("not tailored",) + pt.COVERAGE_BANDS),
        "by_apply_link": _tally(rows, lambda a, j: j.link_kind or "unknown"),
        "by_week": sorted(_tally(rows, week), key=lambda r: r["group"])[-10:],
        "flags": {"senior_title": sum(bool(_SENIOR.search(j.title or "")) for _, j in rows),
                  "with_a_contacted_person_at_the_company": sum((j.company or "").strip().lower() in contacted
                                                                for _, j in rows),
                  "resume_not_recorded": sum(not a.cv_version_used for a, _ in rows)},
        "outreach": {"by_role": by_role, "by_kind": by_kind},
        "recent_runs": [{"run": r.job_type, "at": r.started_at.isoformat(timespec="minutes") if r.started_at else None,
                         "status": r.status, "summary": _short(r.result_summary or r.error, 400)} for r in runs],
        "note": "Small groups prove little: read a rate only where applied is 30 or more.",
    }


def journal(db, args):
    q = db.query(ActivityLog).filter(ActivityLog.type == _JOURNAL)
    if args.get("query"):
        q = q.filter(_like(ActivityLog.message, args["query"]))
    since = _since(args)
    if since is not None:
        q = q.filter(ActivityLog.created_at >= since)
    total = q.count()
    rows = q.order_by(ActivityLog.created_at.desc()).limit(_limit(args, 20)).all()
    return {"total": total, "entries": [{"at": _day(r.created_at), "by": (r.details or {}).get("by"),
                                         "topic": r.company, "note": r.message} for r in rows]}


def log_note(db, args):
    note = str(args.get("note") or "").strip()
    if not note:
        raise ToolError("note is required")
    row = ActivityLog(type=_JOURNAL, message=note[:4000], company=(str(args.get("topic") or "").strip() or None),
                      details={"by": str(args.get("agent") or "connector")[:40]})
    db.add(row)
    db.commit()
    return {"saved": True, "at": _day(row.created_at), "topic": row.company}


def email_candidates(db, args):
    from backend.curator import email_finder
    name = str(args.get("name") or "").strip()
    if not email_finder.name_parts(name)[0]:
        raise ToolError("name must hold the person's name")
    return email_finder.find(db, name, str(args.get("company") or ""), str(args.get("domain") or ""),
                             str(args.get("linkedin_url") or ""))


def list_applications(db, args):
    q = db.query(Application).join(Job, Application.job_id == Job.id)
    if args.get("status"):
        q = q.filter(Application.status.in_([s.strip() for s in str(args["status"]).split(",")]))
    if args.get("query"):
        q = q.filter(or_(_like(Job.company, args["query"]), _like(Job.title, args["query"])))
    since = _since(args)
    if since:
        q = q.filter(Application.applied_at >= since)
    total = q.count()
    rows = q.order_by(Application.updated_at.desc()).offset(_offset(args)).limit(_limit(args, 20)).all()
    return {"total": total, "applications": [{
        "id": str(a.id), "company": a.job.company, "title": a.job.title, "status": a.status,
        "applied": _day(a.applied_at), "updated": _day(a.updated_at),
        "next": a.next_action, "next_date": _day(a.next_action_date),
        "last_email": _day(a.last_email_received),
        "interviews": len(a.interviews or []) or None} for a in rows]}


def get_application(db, args):
    a = db.query(Application).filter(Application.id == _uuid(args.get("application_id"), "application_id")).first()
    if a is None:
        raise ToolError("No such application")
    job = a.job
    return {"id": str(a.id), "status": a.status, "applied": _day(a.applied_at), "updated": _day(a.updated_at),
            "resume_used": a.cv_version_used, "notes": a.notes,
            "next": a.next_action, "next_date": _day(a.next_action_date),
            "last_email": {"on": _day(a.last_email_received), "snippet": a.last_email_snippet},
            "acknowledged": _day(a.acknowledged_at),
            "posting_at_apply": ({k: (_short(v, DESCRIPTION_CHARS) if k == "description" else v)
                                  for k, v in a.jd_snapshot.items()} if a.jd_snapshot else None),
            "signals_at_apply": a.apply_signals,
            "history": [{"to": t.get("to"), "at": (t.get("at") or "")[:10], "by": t.get("source")}
                        for t in (a.status_transitions or [])],
            "interviews": [{"what": i.what, "when": i.when_at.isoformat() if i.when_at else None,
                            "where": i.where_text, "status": i.status, "prep": i.prep} for i in (a.interviews or [])],
            "interview_prep_prompt": _prep_prompt(db, a),
            "job": _job_row(job) if job else None}


def _prep_prompt(db, a):
    """The Claude desktop prep prompt of the application's next interview (curator/interviews.py), for an
    application at interview; None otherwise."""
    if a.status != "interview" or a.job is None:
        return None
    from backend.curator import interviews
    try:
        iv, when, dated = interviews.anchor(a, datetime.now(timezone.utc))
        return interviews.docs_prompt(db, a, a.job, iv, when, dated)
    except Exception:
        return None


def search_jobs(db, args):
    q = db.query(Job)
    status = args.get("status")
    q = q.filter(Job.status.in_([s.strip() for s in str(status).split(",")])) if status \
        else q.filter(Job.status.notin_(("duplicate", "ignored")))
    if args.get("query"):
        q = q.filter(or_(_like(Job.company, args["query"]), _like(Job.title, args["query"])))
    if args.get("location"):
        q = q.filter(_like(Job.location, args["location"]))
    if args.get("min_fit") is not None:
        q = q.filter(Job.best_cv_score >= float(args["min_fit"]))
    since = _since(args)
    if since:
        q = q.filter(Job.discovered_at >= since)
    total = q.count()
    order = Job.discovered_at.desc() if args.get("sort") == "newest" else Job.best_cv_score.desc().nullslast()
    return {"total": total, "jobs": [_job_row(j) for j in q.order_by(order, Job.discovered_at.desc())
                                     .limit(_limit(args, 10)).all()]}


def apply_queue(db, args):
    """Jobs still to apply to, with what an apply run needs to choose and open them."""
    q = db.query(Job).filter(Job.status.in_(("new", "saved")), Job.duplicate_of.is_(None),
                             func.coalesce(Job.open_state, "") != "closed", ~Job.applications.any(),
                             Job.best_cv_score >= float(args["min_fit"] if args.get("min_fit") is not None else 82))
    total = q.count()
    jobs = (q.order_by(Job.best_cv_score.desc(), Job.discovered_at.desc(), Job.id)
            .offset(_offset(args)).limit(_limit(args, MAX_ROWS)).all())
    names = {(j.company or "").lower() for j in jobs}
    company = func.lower(Job.company)
    applied = dict(db.query(company, func.count(Application.id)).join(Application, Application.job_id == Job.id)
                   .filter(company.in_(names)).group_by(company).all()) if names else {}
    return {"total": total, "jobs": [{
        **_job_row(j), "url": j.apply_url or j.url, "ats": j.apply_ats, "link_kind": j.link_kind,
        "needs_account": j.needs_account, "open": j.open_state, "found": _day(j.discovered_at),
        "h1b_flag": j.h1b_jd_flag, "applied_at_company": applied.get((j.company or "").lower(), 0)} for j in jobs]}


def get_job(db, args):
    job = _job(db, args.get("job_id"))
    report = job.scoring_report if isinstance(job.scoring_report, dict) else {}
    text = job.description or ""
    out = _job_row(job)
    out.update({
        "url": job.apply_url or job.url, "source": job.source, "found": _day(job.discovered_at), "open": job.open_state,
        "h1b_note": job.h1b_jd_snippet, "best_resume": job.best_cv,
        "fit_summary": report.get("summary") if isinstance(report.get("summary"), str) else None,
        "curation": (job.curation or {}).get("reason") if isinstance(job.curation, dict) else None,
        "application": [{"id": str(a.id), "status": a.status} for a in (job.applications or [])],
        "keywords": ({k: job.ats_report.get(k) for k in ("matched", "gaps", "blockers")}
                     if isinstance(job.ats_report, dict) else None),
    })
    if args.get("description", True):
        out["description"] = text[:DESCRIPTION_CHARS]
        if len(text) > DESCRIPTION_CHARS:
            out["description_cut"] = f"{len(text) - DESCRIPTION_CHARS} more characters not shown"
    return out


def today(db, args):
    day = _date(args.get("day"), "day") or local_today()
    jobs = (db.query(Job).filter(Job.curated_on == day, Job.curated_rank.isnot(None))
            .order_by(Job.curated_rank).limit(_limit(args, MAX_ROWS)).all())
    rows = []
    for j in jobs:
        row = _job_row(j)
        row["rank"] = j.curated_rank
        row["why"] = (j.curation or {}).get("reason") if isinstance(j.curation, dict) else None
        rows.append(row)
    people = db.query(Contact).filter(Contact.found_on == day).count()
    from backend.curator import followups
    sched = followups.schedule(db)         # read-only: the state is computed from the dates, nothing is written
    due = [c for c in db.query(Contact).filter(Contact.status.in_(followups.ACTIVE)).all()
           if (followups.info(c, sched=sched) or {}).get("due")]
    return {"day": day.isoformat(), "jobs": rows, "people_found": people, "invites": _invites(db),
            "follow_ups_due": [{"id": str(c.id), "name": c.name, "company": c.company,
                                "follow_up": followups.info(c, sched=sched)["label"]} for c in due]}


def list_resumes(db, args):
    q = db.query(Resume)
    if args.get("job_id"):
        q = q.filter(Resume.job_id == _job(db, args["job_id"]).id)
    elif not args.get("tailored"):
        q = q.filter(Resume.is_base.is_(True))
    after = _moment(args.get("created_after"), "created_after")
    if after is not None:
        q = q.filter(Resume.created_at >= after)
    try:
        limit = max(1, min(500, int(args.get("limit") or MAX_ROWS)))
    except (TypeError, ValueError):
        limit = MAX_ROWS
    shown = q.order_by(Resume.is_base.desc(), Resume.updated_at.desc()).limit(limit).all()
    job_ids = {r.job_id for r in shown if r.job_id}
    jobs = {j.id: j for j in db.query(Job).filter(Job.id.in_(job_ids)).all()} if job_ids else {}
    base = db.query(Resume).filter(Resume.is_base.is_(True)).count()
    return {"base": base, "tailored": db.query(Resume).count() - base,
            "resumes": [{"id": str(r.id), "name": r.name, "kind": "base" if r.is_base else "tailored",
                         "job_id": str(r.job_id) if r.job_id else None,
                         "for": (f"{jobs[r.job_id].company}: {jobs[r.job_id].title}" if r.job_id in jobs else None),
                         "template": r.template, "updated": _day(r.updated_at)} for r in shown]}



def get_resume(db, args):
    ref = str(args.get("resume") or "").strip()
    if not ref:
        raise ToolError("resume is required: an id or a name from list_resumes")
    resume = None
    try:
        resume = db.query(Resume).filter(Resume.id == uuid.UUID(ref)).first()
    except ValueError:
        named = (db.query(Resume).filter(func.lower(Resume.name) == ref.lower())
                 .order_by(Resume.is_base.desc(), Resume.updated_at.desc()).all())
        resume = named[0] if named else None
    if resume is None:
        raise ToolError(f"No résumé {ref!r}")
    out = {"id": str(resume.id), "name": resume.name, "kind": "base" if resume.is_base else "tailored",
           "job_id": str(resume.job_id) if resume.job_id else None, "template": resume.template,
           "page_format": resume.page_format, "updated": _day(resume.updated_at)}
    if args.get("format") == "json":
        out["data"] = resume.json_data or {}
    else:
        from backend.analyzer.cv_scorer import _flatten_resume
        out["text"] = _flatten_resume(resume.json_data or {})
    return out


PROFILE_SECTIONS = ("contact", "work_auth", "preferences", "compensation", "networking", "projects", "writing",
                    "experience", "answers")
_NETWORKING_KEYS = ("pitch", "asks", "affinities", "visa_note", "target_roles", "target_domains")
_PROJECT_KEYS = ("name", "one_liner", "who_cares", "stack", "highlights", "url", "homepage")


def _drafts_enabled() -> bool:
    from backend.curator.people import drafts_enabled
    return drafts_enabled()


def get_profile(db, args):
    wanted = args.get("sections") or ["contact", "work_auth", "preferences", "networking"]
    if isinstance(wanted, str):
        wanted = [s.strip() for s in wanted.split(",")]
    unknown = [s for s in wanted if s not in PROFILE_SECTIONS]
    if unknown:
        raise ToolError(f"sections may be: {', '.join(PROFILE_SECTIONS)}")
    persona = db.query(Persona).first()
    if persona is None:
        raise ToolError("No profile yet: fill in Persona in the dashboard")
    net = persona.networking if isinstance(persona.networking, dict) else {}
    source = {"contact": persona.contact, "work_auth": persona.work_auth, "preferences": persona.preferences,
              "compensation": persona.compensation,
              "networking": {**{k: net.get(k) for k in _NETWORKING_KEYS},
                             "projects": [p.get("name") for p in net.get("projects") or []
                                          if isinstance(p, dict) and not p.get("hidden")],
                             # False: JobNavigator drafts no notes for this profile; a connected agent may write them
                             "outreach_drafts_enabled": _drafts_enabled()},
              "projects": [{k: p.get(k) for k in _PROJECT_KEYS} for p in net.get("projects") or []
                           if isinstance(p, dict) and not p.get("hidden")],
              "writing": net.get("writing"),
              "experience": persona.resume_content, "answers": persona.qa_bank}
    return {name: source[name] for name in wanted}


def _short(text, chars: int = 140):
    return text if not text or len(text) <= chars else text[:chars - 1].rstrip() + "…"


def _lead_row(c: Contact) -> dict:
    from sqlalchemy.orm import object_session
    from backend.curator import everify, followups
    sess = object_session(c)
    fu = followups.info(c, sched=followups.schedule(sess) if sess is not None else None)
    step = sequence.stage_of(c)
    return {"id": str(c.id), "name": c.name, "title": _short(c.title, 80), "company": c.company,
            "audience": c.audience, "stage": c.message_stage, **({"step": step["label"]} if step else {}),
            **({"follow_up": fu["label"]} if fu else {}),
            "everify": everify.flag(sess, c.company) if sess is not None else "unknown",
            "kind": c.lead_kind or c.purpose or "job", "status": c.status, "score": c.score, "degree": c.degree,
            "why": _short(c.why), "due": _day(c.next_action_at), "invited_on": _day(c.invited_on),
            **({"needs_manual_note": True} if c.note_manual else {})}


from backend.curator import audience as audience_mod  # noqa: E402
from backend.curator import history as history_log  # noqa: E402
from backend.curator import invites  # noqa: E402
from backend.curator import sequence  # noqa: E402


def _invites(db) -> dict:
    """Today's connection requests against the daily cap, as the tools report them."""
    from backend.curator import invites
    plan = invites.plan(db)
    out = {k: plan[k] for k in ("sent_today", "cap", "remaining", "over_cap_by")}
    out["carried_to_tomorrow"] = len(plan["carried"])
    out["note"] = ("over the cap by %d: recorded anyway, but stop for today" % plan["over_cap_by"]
                   if plan["over_cap_by"] else
                   "%d more invite%s to send today" % (plan["remaining"], "" if plan["remaining"] == 1 else "s"))
    return out


def list_leads(db, args):
    from backend.curator import followups
    plan = invites.plan(db)
    send, carried = set(plan["send"]), set(plan["carried"])
    q = db.query(Contact)
    if args.get("audience"):
        q = q.filter(Contact.audience.in_([s.strip() for s in str(args["audience"]).split(",")]))
    if args.get("status"):
        q = q.filter(Contact.status.in_([s.strip() for s in str(args["status"]).split(",")]))
    if args.get("kind"):
        kinds = [s.strip() for s in str(args["kind"]).split(",")]
        q = q.filter(or_(Contact.lead_kind.in_(kinds), Contact.purpose.in_(kinds)))
    if args.get("query"):
        q = q.filter(or_(_like(Contact.company, args["query"]), _like(Contact.name, args["query"])))
    if args.get("min_score") is not None:
        q = q.filter(Contact.score >= int(args["min_score"]))
    if args.get("due"):
        # read-only: follow-up state comes from the dates, nothing is written; follow-ups are never cut by the
        # invite cap (it only carries new leads); carried leads wait for tomorrow
        ids = {c.id for c in q.all()}
        due = [c for c in followups.due_leads(db) if c.id in ids and c.id not in carried]
        return {"total": len(due), "invites": _invites(db),
                "leads": [{**_lead_row(c), **({"send_today": True} if c.id in send else {})}
                          for c in due[:_limit(args, 10)]]}
    order = (audience_mod.order_expr(Contact.audience).asc(), Contact.score.desc().nullslast(), Contact.created_at.desc(),
             Contact.id.asc())
    total = q.count()
    rows = q.order_by(*order).limit(_limit(args, 10)).all()
    return {"total": total, "invites": _invites(db),
            "leads": [{**_lead_row(c), **({"send_today": True} if c.id in send else {})} for c in rows]}


def _lead(db, ref) -> Contact:
    c = db.query(Contact).filter(Contact.id == _uuid(ref, "lead_id")).first()
    if c is None:
        raise ToolError("No such lead")
    return c


def _lead_full(db, c: Contact) -> dict:
    out = _lead_row(c)
    job = db.query(Job).filter(Job.id == c.job_id).first() if c.job_id else None
    out.update({"title": c.title, "why": c.why, "linkedin": c.linkedin_url, "email": c.email, "location": c.location, "role": c.kind, "source": c.source,
                "talking_points": c.talking_points, "show_project": c.project_ref, "evidence": c.evidence,
                "linkedin_note": c.note, "email_draft": c.email_draft,
                "needs_manual_note": bool(c.note_manual), "note_issue": c.note_issue,
                "message_draft": c.message_draft, "follow_ups_sent": c.follow_ups_sent or 0,
                "last_step": _day(c.last_action_at), "found": _day(c.found_on),
                "job": {"id": str(job.id), "title": job.title, "company": job.company,
                        "url": job.apply_url or job.url} if job else None})
    step = sequence.stage_of(c)
    if step:
        out["next_step"] = sequence.STAGES.get(step["stage"]) if step["due"] else step["label"]
        if step["stage"] != "hook":     # stages 2-3 (and the DM after a comment) cite the point bank
            out["proof_points"] = sequence.proof_points(db.query(Persona).first(), job)
        if step["stage"] == "comment_dm":
            out["commented"] = c.last_sent_text
            out["dm_draft"] = c.message_draft or sequence.dm_draft(c, db.query(Persona).first(), job, out["proof_points"])
    return out


def get_lead(db, args):
    return _lead_full(db, _lead(db, args.get("lead_id")))


# ── Write tools ──────────────────────────────────────────────────────────────

def update_lead(db, args):
    from backend.curator import followups, invites
    from backend.curator.routes import CONTACT_STATUSES, _SNOOZE_DAYS
    c = _lead(db, args.get("lead_id"))
    before = history_log.lead_state(c)
    if "message_draft" in args:         # before the status: moving to messaged remembers it as the text sent
        c.message_draft = args["message_draft"] or None
    status = args.get("status")
    if status is not None:
        status = "requested" if status == "contacted" else status
        if status not in CONTACT_STATUSES:
            raise ToolError("status must be one of " + ", ".join(CONTACT_STATUSES))
        if status != c.status:
            c.status = status
            c.last_action_at = utcnow()
            invites.mark_invited(c, status)
            followups.on_status_change(c, status, sched=followups.schedule(db))
            if "next_action_at" not in args:
                c.next_action_at = (local_today() + timedelta(days=_SNOOZE_DAYS) if status == "snoozed"
                                    else c.next_action_at if status in followups.ACTIVE else None)
    if args.get("follow_up_sent"):      # a follow-up went out: counts toward followup_max, not toward the invite cap
        try:
            followups.record_sent(c, followups.schedule(db))
        except ValueError as exc:
            raise ToolError(str(exc))
    if "next_action_at" in args:
        c.next_action_at = _date(args["next_action_at"], "next_action_at")
    if args.get("commented"):           # hiring-post play: the comment is up, the DM comes due in 24 hours
        if not sequence.comment_play_on(db):
            raise ToolError("the comment-then-DM play is turned off (setting hiring_post_comment_dm)")
        try:
            sequence.mark_commented(c, args.get("comment_text"))
        except ValueError as exc:
            raise ToolError(str(exc))
    if args.get("referral_asked"):      # stage 3 went out: the referral ask, waiting for their answer
        if c.status != "replied":
            raise ToolError("referral_asked is for a lead who answered (status replied)")
        c.message_stage = sequence.REFERRAL_ASKED
        c.last_action_at = utcnow()
    for arg, column in (("linkedin_note", "note"), ("email_draft", "email_draft"), ("email", "email")):
        if arg in args:
            setattr(c, column, args[arg] or None)
    if args.get("linkedin_note"):       # a note written by hand answers the flag
        c.note_manual, c.note_issue = False, None
    if "talking_points" in args:
        points = args["talking_points"]
        if not isinstance(points, list) or not all(isinstance(p, str) for p in points):
            raise ToolError("talking_points must be a list of strings")
        c.talking_points = points
    history_log.log_lead_change(db, c, before, args.get("agent"))
    db.commit()
    return {**_lead_full(db, c), "invites": _invites(db)}


def set_everify(db, args):
    from backend.accounts.settings import is_owner_caller
    from backend.curator import everify
    if not is_owner_caller(db):         # the table is install-wide: only the install owner writes it
        raise ToolError("Only the install owner can set E-Verify status")
    try:
        out = everify.set_status(db, args.get("company"), args.get("status"), args.get("source"))
    except ValueError as exc:
        raise ToolError(str(exc))
    db.commit()
    return out


def add_lead(db, args):
    from backend.curator import leads
    data = dict(args)
    if data.get("job_id"):
        data["job"] = _job(db, data["job_id"])
    try:
        lead, created = leads.log_lead(db, data, default_source="connector")
    except leads.LeadError as exc:
        raise ToolError(str(exc))
    db.commit()
    from backend.curator import quarantine as qn
    doubt = qn.suspicion(db, lead.linkedin_url)
    return {**({} if created else {"already_a_lead": True}), **({"verify_first": doubt} if doubt else {}),
            **_lead_full(db, lead), "invites": _invites(db)}


def update_application(db, args):
    from backend.api.routes_applications import VALID_STATUSES
    from backend.models.db import record_transition
    if not any(k in args for k in ("status", "append_note", "notes", "next", "next_date")):
        raise ToolError("Give at least one of status, append_note, notes, next, next_date")
    a = db.query(Application).filter(Application.id == _uuid(args.get("application_id"), "application_id")).first()
    if a is None:
        raise ToolError("No such application")
    status = args.get("status")
    became_interview = False
    if status is not None:
        if status not in VALID_STATUSES:
            raise ToolError(f"status must be one of {sorted(VALID_STATUSES)}")
        if status != a.status:
            record_transition(a, status, "connector")
            a.status = status
            became_interview = status == "interview"
    if "notes" in args:
        a.notes = args["notes"] or None
    if "append_note" in args and args["append_note"]:
        stamp = local_today().isoformat()
        a.notes = f"{a.notes.rstrip()}\n\n[{stamp}] {args['append_note']}" if a.notes else f"[{stamp}] {args['append_note']}"
    if "next" in args:
        a.next_action = args["next"] or None
    if "next_date" in args:
        a.next_action_date = _date(args["next_date"], "next_date")
    a.updated_at = utcnow()
    db.commit()
    if became_interview:
        from backend.curator import interviews
        interviews.raise_docs_now(db, a.id)        # the prep prompt for Claude desktop, at once
    return get_application(db, {"application_id": str(a.id)})


# ── Ask Varad and Muse's queue (curator/actions.py) ─────────────────────────

def _action(db, ref, what="ask_id"):
    from backend.curator import actions
    try:
        return actions.get_item(db, ref)
    except actions.ActionError as exc:
        raise ToolError(f"{what}: {exc}")


def ask_varad(db, args):
    from backend.curator import actions
    data = {**args, "from_agent": True}
    if data.get("job_id"):
        data["job"] = _job(db, data["job_id"])
    try:
        item = actions.create_ask(db, data)
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    db.commit()
    pushed = not item.tg_message_id and actions.push_ask_sync(db, item)      # a reused apply ask is not sent twice
    return {**actions.row(db, item), "sent_to_telegram": pushed}


def list_asks(db, args):
    from backend.curator import actions
    from backend.models.db import ActionItem
    status = args.get("status") or "open"
    if status == "open":
        items = actions.open_items(db, actions.VARAD)
    else:
        q = db.query(ActionItem).filter(ActionItem.owner == actions.VARAD)
        if status != "all":
            q = q.filter(ActionItem.status == status)
        items = q.order_by(ActionItem.created_at.desc()).limit(_limit(args, 20)).all()
    items = items[:_limit(args, 20)]
    return {"total": len(items), "asks": [actions.row(db, i) for i in items]}


def resolve_ask(db, args):
    from backend.curator import actions
    item = _action(db, args.get("ask_id"))
    if item.owner != actions.VARAD:
        raise ToolError("ask_id is not an ask (use complete_task for an agent's tasks)")
    try:
        actions.resolve(db, item, args.get("action"), args.get("days", 1), args.get("note"), agent=args.get("agent"))
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    db.commit()
    return actions.row(db, item)


def muse_queue(db, args):
    from backend.connector import queues
    return queues.muse_queue(db, _limit(args, queues.DEFAULT_TASKS), bool(args.get("guide")))


def complete_outreach(db, args):
    from backend.curator import actions
    item = _action(db, args.get("task_id"), "task_id")
    try:
        actions.complete_outreach(db, item, args.get("lead_ids"), args.get("note"), bool(args.get("skip")))
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    db.commit()
    return actions.row(db, item)


# ── Hiring posts (the Emails screen) ─────────────────────────────────────────

def _post_row(p) -> dict:
    from backend import hiring_posts as hp
    c = hp.checks(p)
    return {"id": str(p.id), "company": p.company, "author": p.author_name, "email": p.email,
            "summary": _short(p.summary, 200), "url": p.post_url, "status": p.status, "likes": p.likes,
            "posted": p.posted_at.isoformat() if p.posted_at else None, "age_hours": c["age_hours"]}


def list_hiring_posts(db, args):
    from backend import hiring_posts as hp
    try:
        q = hp.query(db, status=args.get("status"), text=args.get("query"),
                     since_hours=args.get("since_hours"), fresh=bool(args.get("fresh")))
    except hp.PostError as exc:
        raise ToolError(str(exc))
    from backend.models.db import HiringPost
    counts = dict(db.query(HiringPost.status, func.count(HiringPost.id)).group_by(HiringPost.status).all())
    return {"total": q.count(), "counts": {s: counts.get(s, 0) for s in hp.STATUSES},
            "posts": [_post_row(p) for p in q.offset(_offset(args)).limit(_limit(args, 20)).all()]}


def add_hiring_post(db, args):
    from backend import hiring_posts as hp
    try:
        post, created = hp.save_post(db, dict(args))
    except hp.PostError as exc:
        raise ToolError(str(exc))
    db.commit()
    return {**({} if created else {"already_stored": True}), **hp.to_dict(post)}


def update_hiring_post(db, args):
    from backend import hiring_posts as hp
    from backend.models.db import HiringPost
    data = dict(args)
    post = db.query(HiringPost).filter(HiringPost.id == _uuid(data.pop("post_id", None), "post_id")).first()
    if post is None:
        raise ToolError("No such post")
    try:
        hp.update_post(db, post, data)
    except hp.PostError as exc:
        raise ToolError(str(exc))
    db.commit()
    return hp.to_dict(post)


# ── STAR story bank (curator/stories.py) ─────────────────────────────────────

def _story_persona(db):
    persona = db.query(Persona).first()
    if persona is None:
        raise ToolError("No profile yet: fill in Persona in the dashboard")
    return persona


def list_stories(db, args):
    from backend.curator import stories as st
    persona = _story_persona(db)
    rows = st.stories_of(persona)
    if args.get("theme"):
        rows = [s for s in rows if args["theme"] in (s.get("themes") or [])]
    if args.get("point_id"):
        rows = [s for s in rows if args["point_id"] in (s.get("point_ids") or [])]
    rows.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
    g = st.gaps(persona)
    return {"total": len(rows), "stories": [st.row(s) for s in rows],
            "themes_without_story": g["themes_without_story"],
            "points_without_story": len(g["points_without_story"])}


def get_story(db, args):
    from backend.curator import stories as st
    sid = str(args.get("story_id") or "").strip()
    hit = next((s for s in st.stories_of(_story_persona(db)) if s["id"] == sid), None)
    if hit is None:
        raise ToolError(f"No story {sid}")
    return {**hit, "complete": st.complete(hit)}


def upsert_story(db, args):
    from backend.curator import stories as st
    data = {k: v for k, v in args.items() if k != "story_id"}
    if args.get("story_id"):
        data["id"] = args["story_id"]
    try:
        story, created = st.upsert(db, data)
    except st.StoryError as e:
        raise ToolError(str(e))
    return {"created": created, "story": {**story, "complete": st.complete(story)}}


def story_gaps(db, args):
    from backend.curator import stories as st
    return st.gaps(_story_persona(db))


# ── The agents' working ops (Muse: LinkedIn and outreach; Duet: email and scheduling) ────────────

def duet_queue(db, args):
    from backend.connector import queues
    return queues.duet_queue(db, _limit(args, 10))


def _found(db, model, ref, what: str):
    """The row `ref` names, or None when it was left out."""
    if ref in (None, ""):
        return None
    row = db.query(model).filter(model.id == _uuid(ref, what)).first()
    if row is None:
        raise ToolError(f"No such {what.removesuffix('_id')}")
    return row


def _found_job(db, args):
    return _job(db, args["job_id"]) if args.get("job_id") else None


def draft_email(db, args):
    from backend.curator import actions, email_drafts
    try:
        item = email_drafts.create(
            db, args["body"], to=args.get("to"), cc=args.get("cc"), subject=args.get("subject"),
            lead=_lead(db, args["lead_id"]) if args.get("lead_id") else None, job=_found_job(db, args),
            post=_found(db, HiringPost, args.get("post_id"), "post_id"),
            thread=_found(db, EmailThread, args.get("thread_id"), "thread_id"),
            earlier=_action(db, args["reply_to_ask"], "reply_to_ask") if args.get("reply_to_ask") else None,
            resume=args.get("resume"), attach_resume=bool(args.get("attach_resume")), why=args.get("why"),
            agent=args.get("agent"))
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    pushed = actions.push_ask_sync(db, item)
    return {**_draft_row(db, item), "sent_to_telegram": pushed}


def _draft_row(db, item) -> dict:
    from backend.curator import actions, email_drafts
    return {**actions.row(db, item), "resume": email_drafts.resume_info(db, item)}


def update_draft(db, args):
    from backend.curator import actions
    item = _action(db, args.get("ask_id"))
    fields = {k: args[k] for k in ("to", "cc", "subject", "body") if k in args}
    if not fields:
        raise ToolError("Give at least one of to, cc, subject, body")
    try:
        actions.edit_draft(db, item, fields)
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    if not item.draft["to"]:
        db.rollback()
        raise ToolError("the draft needs a recipient (to)")
    actions.retire_message(db, item)        # Varad must not send, from an old message, a text he has not seen
    db.commit()
    pushed = actions.push_ask_sync(db, item)
    return {**_draft_row(db, item), "sent_to_telegram": pushed}


def tailor_resume(db, args):
    from backend import public_links
    from backend.curator import post_resume
    if sum(bool(args.get(k)) for k in ("job_id", "post_id", "text")) != 1:
        raise ToolError("give one of job_id, post_id, or text with label")
    try:
        base = public_links.find_resume(db, args["resume"]) if args.get("resume") else None
        if base is not None and not base.is_base:
            raise ToolError(f"{base.name} is a tailored copy; resume must be a base résumé")
        rewrite = args.get("mode") == "rewrite"
        if args.get("notes") and not rewrite:
            raise ToolError("notes are only for mode rewrite")
        start = post_resume.start_rewrite if rewrite else post_resume.start
        return start(db, job=_found_job(db, args), post=_found(db, HiringPost, args.get("post_id"), "post_id"),
                     text=args.get("text"), label=args.get("label"), base=base,
                     **({"notes": args.get("notes")} if rewrite else {}))
    except (public_links.LinkError, post_resume.ResumeError) as exc:
        raise ToolError(str(exc))


def log_email(db, args):
    from backend.curator import email_threads
    data = {k: v for k, v in args.items() if k not in ("application_id", "lead_id", "job_id")}
    data["application"] = _found(db, Application, args.get("application_id"), "application_id")
    data["lead"] = _lead(db, args["lead_id"]) if args.get("lead_id") else None
    data["job"] = _found_job(db, args)
    if "due_on" in args:
        data["due_on"] = _date(args["due_on"], "due_on")
    data["last_at"] = _moment(args.get("last_at"), "last_at")
    try:
        thread, created = email_threads.upsert(db, data)
    except email_threads.ThreadError as exc:
        raise ToolError(str(exc))
    db.commit()
    return {**({} if created else {"already_logged": True}), **email_threads.row(db, thread)}


def list_emails(db, args):
    from backend.curator import email_threads
    try:
        q = email_threads.query(db, state=args.get("state"), text=args.get("query"), since=_since(args))
    except email_threads.ThreadError as exc:
        raise ToolError(str(exc))
    return {"total": q.count(), "threads": [email_threads.row(db, t) for t in q.limit(_limit(args, 20)).all()]}


HISTORY_EVENTS = 40      # events of one day the history tool lists; its counts cover them all


def history(db, args):
    from backend.curator import history as hist
    try:
        n = int(args.get("days") or 7)
    except (TypeError, ValueError):
        raise ToolError("days must be a whole number")
    if args.get("lane") not in (None, *hist.LANES):
        raise ToolError("lane must be people or email")
    return {"days": [{"date": d["date"], "counts": d["counts"],
                      "events": [{k: e[k] for k in ("what", "text", "agent", "lead_id", "ask_id")}
                                 for e in d["events"][:HISTORY_EVENTS]]} for d in hist.days(db, n, args.get("lane"))]}


def quarantine(db, args):
    from backend.curator import quarantine as qn
    try:
        profile = qn.set_profile(db, args)
    except qn.QuarantineError as exc:
        raise ToolError(str(exc))
    db.commit()
    return qn.row(profile)


def list_quarantine(db, args):
    from backend.curator import quarantine as qn
    try:
        q = qn.profiles(db, state=args.get("state"), slug=args.get("slug"))
    except qn.QuarantineError as exc:
        raise ToolError(str(exc))
    return {"total": q.count(), "profiles": [qn.row(p) for p in q.limit(_limit(args, 20)).all()]}


def handoff(db, args):
    from backend.curator import actions
    try:
        item = actions.create_handoff(db, args["to_agent"], args["text"], lead_id=args.get("lead_id"),
                                      job=_found_job(db, args), link=args.get("link"), agent=args.get("agent"))
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    db.commit()
    return actions.row(db, item)


def complete_task(db, args):
    from backend.curator import actions
    item = _action(db, args.get("task_id"), "task_id")
    try:
        actions.complete_task(db, item, args.get("lead_ids"), args.get("note"), bool(args.get("skip")), args.get("agent"))
    except actions.ActionError as exc:
        raise ToolError(str(exc))
    db.commit()
    return actions.row(db, item)


# ── Registry ─────────────────────────────────────────────────────────────────

def resume_link(db, args):
    """Get or create the public link of a résumé (by id or name), or of the résumé a job should get."""
    from backend import public_links
    try:
        if args.get("job_id"):
            job = _job(db, args["job_id"])
            if args.get("resume"):
                link, created = public_links.for_resume(db, public_links.find_resume(db, args["resume"]), job=job,
                                                        purpose=args.get("purpose"))
            else:
                link, created = public_links.for_job(db, job, purpose=args.get("purpose"))
        elif args.get("resume"):
            link, created = public_links.for_resume(db, public_links.find_resume(db, args["resume"]),
                                                    purpose=args.get("purpose"))
        else:
            raise ToolError("give resume (id or name) or job_id")
    except public_links.LinkError as e:
        raise ToolError(str(e))
    return public_links.describe(db, link, created)


def patterns(db, args):
    from backend.curator import patterns as pt
    days = args.get("days") or 60
    if not isinstance(days, int) or not 1 <= days <= 730:
        raise ToolError("days must be a whole number from 1 to 730")
    return pt.patterns(db, days)


def _schema(props: dict, required=()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "description": "Rows to return"}
_SINCE = {"type": "integer", "minimum": 1, "description": "Only the last N days"}
_OFFSET = {"type": "integer", "minimum": 0, "description": "Rows to skip, for the next page"}
_AGENT = {"type": "string", "description": "Your name, e.g. muse or duet"}
_LEAD_STATUS = "new, requested (connection sent), connected, messaged, replied, referral, snoozed, skip"

def _post_schema(required=()) -> dict:
    from backend import hiring_posts as hp
    types = {"roles": {"type": "array", "items": {"type": "string"}}, "posted_hours_ago": {"type": "number", "minimum": 0},
             "likes": {"type": "integer", "minimum": 0}, "comments": {"type": "integer", "minimum": 0},
             "status": {"type": "string", "enum": list(hp.STATUSES)},
             "text": {"type": "string", "maxLength": hp.MAX_TEXT}, "summary": {"type": "string", "maxLength": hp.MAX_SUMMARY}}
    return _schema({k: {"type": "string", **types.get(k, {}), "description": d} for k, d in hp.FIELDS.items()}, required)


_POST_SCHEMA = _post_schema(("post_url", "text"))
_POST_UPDATE_SCHEMA = _schema({"post_id": {"type": "string", "description": "An id from list_hiring_posts"},
                               **_post_schema()["properties"]}, ["post_id"])

from backend.curator.stories import THEMES as _STORY_THEMES  # noqa: E402

TOOLS: tuple[Tool, ...] = (
    Tool("overview", "The job search at a glance: feed size, applications by status with reply and interview "
         "rates, upcoming interviews, leads by status and how many are due. Start here for any question about "
         "progress or numbers.", _schema({}), overview, title="Search overview"),
    Tool("insights", "What the search's own data says works: applications, rejections, interviews and reply rate "
         "grouped by job source, role lane, résumé used, posting age, sponsor record, apply link and week; how many "
         "applications had a contacted person at the company; outreach by the kind of person; and the last curator "
         "and lead-scout runs with their errors. Use it for any why-is-this-not-working question. since_days limits "
         "the window.", _schema({"since_days": _SINCE}), insights, title="Search insights"),
    Tool("patterns", "Rejection and reply patterns for the weekly review: applications from the last N days "
         "(default 60) grouped by résumé used, lane, job source, posting age when applied (<24h, 1-3d, 3-7d, older) "
         "and the company's sponsor record, each group with applied, acknowledged, replies, interviews, rejections "
         "and their rates, plus the best and worst groups. Read-only.",
         _schema({"days": {"type": "integer", "minimum": 1, "maximum": 730}}), patterns, title="Reply patterns"),
    Tool("journal", "The search journal: dated notes on what was changed, decided or found (settings changed, "
         "résumé edits, experiments and their results), newest first. Read it before repeating an analysis or "
         "changing a setting. Filter by text or to the last N days.",
         _schema({"query": {"type": "string"}, "since_days": _SINCE, "limit": _LIMIT}), journal, title="Search journal"),
    Tool("list_applications", "Applications, most recently updated first, as short rows. Filter by status "
         "(applied, interview, offer, rejected; comma-separated), by company or title text, or to the last N days. "
         "total counts every match; offset pages through them.",
         _schema({"status": {"type": "string"}, "query": {"type": "string", "description": "Company or title text"},
                  "since_days": _SINCE, "limit": _LIMIT, "offset": _OFFSET}), list_applications,
         title="List applications"),
    Tool("get_application", "One application in full: notes, status history, interviews with prep notes, the last "
         "email heard, and its job; at interview also interview_prep_prompt, the prompt that builds the interview "
         "docs.", _schema({"application_id": {"type": "string"}}, ["application_id"]),
         get_application, title="Application details"),
    Tool("search_jobs", "Jobs in the feed as short rows, best résumé fit first (sort: newest for most recent); kw is "
         "the keyword coverage, the percent of the posting's tech terms the point bank covers. "
         "Filter by company or title text, location text, minimum fit score (0-100), status (new, saved, applied, "
         "skip) or the last N days.",
         _schema({"query": {"type": "string"}, "location": {"type": "string"},
                  "min_fit": {"type": "number", "minimum": 0, "maximum": 100}, "status": {"type": "string"},
                  "since_days": _SINCE, "sort": {"type": "string", "enum": ["fit", "newest"]}, "limit": _LIMIT}),
         search_jobs, title="Search jobs"),
    Tool("apply_queue", "Jobs not applied to yet (new or saved, not closed, not a duplicate), best résumé fit first, "
         "each with its apply link, applicant system, whether that needs an account, and applied_at_company: the "
         "applications already sent to that company. min_fit is 82 by default. total counts every match; offset "
         "pages through them.",
         _schema({"min_fit": {"type": "number", "minimum": 0, "maximum": 100}, "limit": _LIMIT, "offset": _OFFSET}),
         apply_queue, title="Jobs to apply to"),
    Tool("get_job", "One job in full, by id or by its dashboard number: the posting text, fit summary, visa note, "
         "keywords (bank skills it names, tech terms the bank lacks, and those in its requirements) "
         "and any application to it. Pass description=false to leave the posting text out.",
         _schema({"job_id": {"type": "string", "description": "An id from a list, or the job number"},
                  "description": {"type": "boolean"}}, ["job_id"]), get_job, title="Job details"),
    Tool("today", "The curator's ranked list of jobs to apply to for a day (today by default), each with why it "
         "was picked.", _schema({"day": {"type": "string", "description": "YYYY-MM-DD"}, "limit": _LIMIT}),
         today, title="Today's picks"),
    Tool("list_resumes", "The base résumés (name and id), most recently updated first. Pass tailored=true to "
         "include the copies tailored to a job, job_id for one job's copies only, created_after (an ISO time) "
         "for the newest ones. limit is 50 by default, 500 at most.",
         _schema({"tailored": {"type": "boolean"}, "job_id": {"type": "string", "description": "A job's id or number"},
                  "created_after": {"type": "string", "description": "ISO date or time"},
                  "limit": {"type": "integer", "minimum": 1, "maximum": 500}}), list_resumes, title="List résumés"),
    Tool("get_resume", "A résumé's full content as plain text, by id or name, with its template and job. "
         "format=json returns the structured data (json_data: header, summary, experience, skills) instead: the "
         "paths that update_resume's changes use.", _schema({"resume": {"type": "string", "description": "Id or name"},
                                   "format": {"type": "string", "enum": ["text", "json"]}}, ["resume"]),
         get_resume, title="Read a résumé"),
    Tool("resume_link", "A public link to a résumé's PDF (https://<host>/r/<token>, opens with no sign-in), made "
         "once and then reused. Give resume (id or name) for a résumé's own link, or job_id for the résumé that job "
         "should get (its tailored copy if there is one, else the base résumé of its lane); purpose says who it is "
         "for (a company, 'LinkedIn featured'). Use it in emails and messages instead of attaching a file. Each "
         "open is counted and the user gets a Telegram line the first time a new visitor opens it.",
         _schema({"resume": {"type": "string", "description": "Résumé id or name"},
                  "job_id": {"type": "string", "description": "A job's id or number"},
                  "purpose": {"type": "string", "maxLength": 200}}),
         resume_link, write=True, title="Public résumé link"),
    Tool("get_profile", "Who the user is: contact details, work authorization, preferences and the networking "
         "profile (pitch, asks, schools and past employers, target roles, project names). Read it before writing "
         "anything in the user's voice. sections picks parts; projects (each project in full), writing, experience "
         f"and answers (saved application answers) are larger, ask for them only when needed: "
         f"{', '.join(PROFILE_SECTIONS)}.",
         _schema({"sections": {"type": "array", "items": {"type": "string", "enum": list(PROFILE_SECTIONS)}}}),
         get_profile, title="The user's profile"),
    Tool("list_leads", "People to reach out to for referrals, best first, as short rows. due=true gives those whose "
         f"next step is due. Filter by status ({_LEAD_STATUS}), kind (job, network, hiring_post, project_fit, "
         "alumni, founder), company or name text, or minimum score.",
         _schema({"due": {"type": "boolean"}, "status": {"type": "string"}, "kind": {"type": "string"},
                  "query": {"type": "string"}, "min_score": {"type": "integer", "minimum": 0, "maximum": 100},
                  "audience": {"type": "string", "description": "alum, ex_colleague, engineer, recruiter, hiring_manager, post (comma-separated)"},
                  "limit": _LIMIT}), list_leads, title="List leads"),
    Tool("get_lead", "One lead in full: why this person, talking points, the evidence that surfaced them, the "
         "project to show, drafted LinkedIn note and email, the job they relate to, next_step (what to send at the "
         "lead's stage of the outreach sequence: 1 hook, 2 proof, 3 referral) and, from stage 2 on, proof_points "
         "(quantified achievements from the point bank, best for the job first).",
         _schema({"lead_id": {"type": "string"}}, ["lead_id"]), get_lead, title="Lead details"),
    Tool("update_lead", "Record what happened with a lead: move its status after a step was really taken "
         f"({_LEAD_STATUS}), save a drafted LinkedIn note (stage 1: aim for 200 characters, never over 300), email, or "
         "message_draft (the stage 2 or 3 message; save the text sent before moving the status to messaged), set "
         "talking points, or set the date of the next step. follow_up_sent=true records that a follow-up really went "
         "out; referral_asked=true that the stage-3 referral ask went to a lead who answered; commented=true (with "
         "comment_text) that you commented on the lead's hiring post: the DM comes due 24 hours later in muse_queue.",
         _schema({"lead_id": {"type": "string"}, "status": {"type": "string"}, "follow_up_sent": {"type": "boolean"},
                  "commented": {"type": "boolean"}, "comment_text": {"type": "string"},
                  "referral_asked": {"type": "boolean"}, "message_draft": {"type": "string"},
                  "linkedin_note": {"type": "string", "maxLength": 300}, "email_draft": {"type": "string"},
                  "email": {"type": "string"}, "talking_points": {"type": "array", "items": {"type": "string"}},
                  "next_action_at": {"type": "string", "description": "YYYY-MM-DD, or empty to clear"}, "agent": _AGENT},
                 ["lead_id"]), update_lead, write=True, title="Update a lead"),
    Tool("add_lead", "Record a person: someone worth reaching out to, or someone an agent or the user has "
         "already contacted. Safe to call again for the same person (matched by LinkedIn URL, email, or name and "
         "company): it returns the lead they already are, fills in what was missing and moves the status forward, "
         f"never back. status ({_LEAD_STATUS}) defaults to new; send requested or messaged with contacted_on once "
         "the message really went out, with the text sent as linkedin_note (stage 1 of the sequence: a hook on them "
         "and one small ask, aim for 200 characters) or email_draft. Give why in one line, "
         "job_id when it is about a specific job, and agent (your name) so the user can see who added it.",
         _schema({"name": {"type": "string"}, "company": {"type": "string"}, "title": {"type": "string"},
                  "linkedin_url": {"type": "string"}, "email": {"type": "string"}, "location": {"type": "string"},
                  "role": {"type": "string", "enum": ["founder", "hiring_manager", "recruiter", "engineer"]},
                  "kind": {"type": "string", "enum": ["job", "network", "hiring_post", "project_fit", "alumni",
                                                      "founder"]},
                  "status": {"type": "string"},
                  "contacted_on": {"type": "string", "description": "YYYY-MM-DD the step was taken; today if left out"},
                  "next_action_at": {"type": "string", "description": "YYYY-MM-DD of the follow-up"},
                  "why": {"type": "string"}, "evidence": {"type": "string"},
                  "talking_points": {"type": "array", "items": {"type": "string"}},
                  "linkedin_note": {"type": "string", "maxLength": 300}, "email_draft": {"type": "string"},
                  "show_project": {"type": "string", "description": "The project to show this person"},
                  "score": {"type": "integer", "minimum": 0, "maximum": 100},
                  "job_id": {"type": "string"},
                  "agent": {"type": "string", "description": "Who is reporting this, e.g. muse"},
                  "audience": {"type": "string", "enum": ["alum", "ex_colleague", "engineer", "recruiter",
                                                          "hiring_manager", "post"]}},
                 ["name"]), add_lead, write=True, title="Add or log a lead"),
    Tool("set_everify", "Record whether a company uses E-Verify (yes, no or unknown) with a note saying where that "
         "comes from. Shown next to jobs and leads only; it never changes a score, a filter or an order.",
         _schema({"company": {"type": "string"}, "status": {"type": "string", "enum": ["yes", "no", "unknown"]},
                  "source": {"type": "string", "description": "Where this comes from"}},
                 ["company", "status", "source"]), set_everify, write=True, title="Set E-Verify status"),
    Tool("log_note", "Add a dated note to the search journal: a change made, a decision, a finding, an experiment "
         "and its result. One fact per note, with the numbers. topic is a short label (resume, curator, outreach, "
         "ats); agent is your name.",
         _schema({"note": {"type": "string"}, "topic": {"type": "string"}, "agent": {"type": "string"}}, ["note"]),
         log_note, write=True, title="Add a journal note"),
    Tool("email_candidates", "Likely work email addresses for one person, from this account's own data (no paid "
         "finder, no SMTP check): the company's email domain (given, else learned from emails stored for the "
         "company on leads and hiring posts, else the stored company format, else its own career/job links), the "
         "company's address patterns learned from those stored emails (first.last, flast, ...) with their example "
         "count, whether the domain has MX records, and ranked candidates (learned patterns first, then common "
         "defaults), plus free ways to confirm one. Use it before giving up on emailing someone; a candidate whose "
         "basis is 'common default' is a guess.",
         _schema({"name": {"type": "string", "description": "The person's full name"},
                  "company": {"type": "string"}, "domain": {"type": "string", "description": "e.g. acme.com"},
                  "linkedin_url": {"type": "string", "description": "Their LinkedIn profile URL; a stored lead "
                                   "with it gives the company and any email already stored"}}, ["name"]),
         email_candidates, title="Email candidates"),
    Tool("update_application", "Update an application: move its status (applied, interview, offer, rejected; "
         "written to its status history), append a dated note, replace all its notes (notes; read them first "
         "with get_application), or set the next step and its date.",
         _schema({"application_id": {"type": "string"}, "status": {"type": "string"},
                  "append_note": {"type": "string"}, "notes": {"type": "string", "description": "Replaces all notes"},
                  "next": {"type": "string"},
                  "next_date": {"type": "string", "description": "YYYY-MM-DD, or empty to clear"}},
                 ["application_id"]), update_application, write=True, title="Update an application"),
    Tool("ask_varad", "Ask the user to do something only they can do, and push it to their Telegram at once with Done and "
         "Snooze buttons: kind send_resume (send a résumé to someone on LinkedIn), send_email (an email, with "
         "attachments), reply_decision (a reply needs their decision), apply (apply to this job now: needs job_id; their Applied "
         "or Skip tap updates the job), other. text says exactly what to do and why. "
         "Give lead_id or job_id when it is about one, resume (the résumé's name) and attachments (file names) when "
         "files are involved, link (the LinkedIn thread or profile), and agent (your name). Never send files yourself. "
         "For an email prefer draft_email. send_email needs a ready draft: {to, cc, subject, body (plain text), attachments (résumé ids "
         "from list_resumes: the tailored copy or a base)}; the user reviews it and sends it from the app with one "
         "confirmed tap (the PDF goes out as <Name>_Resume_<Company>.pdf). Nothing is sent without them.",
         _schema({"kind": {"type": "string", "enum": ["send_resume", "send_email", "reply_decision", "apply", "other"]},
                  "text": {"type": "string", "maxLength": 2000}, "lead_id": {"type": "string"},
                  "job_id": {"type": "string", "description": "A job's id or number"},
                  "resume": {"type": "string", "description": "The résumé to send, by name"},
                  "attachments": {"type": "array", "items": {"type": "string"}},
                  "link": {"type": "string", "description": "LinkedIn thread or profile URL"},
                  "agent": {"type": "string"},
                  "draft": {"type": "object", "description": "send_email only: the email ready to send",
                            "properties": {"to": {"type": "array", "items": {"type": "string"}},
                                           "cc": {"type": "array", "items": {"type": "string"}},
                                           "subject": {"type": "string", "maxLength": 2000},
                                           "body": {"type": "string", "maxLength": 10000},
                                           "attachments": {"type": "array", "items": {"type": "string"},
                                                           "description": "Résumé ids to attach as PDF"}},
                            "required": ["subject", "body"], "additionalProperties": False}},
                 ["kind", "text"]),
         ask_varad, write=True, title="Ask the user"),
    Tool("list_asks", "Asks waiting for the user (open by default; status done, snoozed or all for others): email drafts to "
         "send, résumés to send, decisions, and the interview asks the app raises.",
         _schema({"status": {"type": "string", "enum": ["open", "snoozed", "done", "all"]}, "limit": _LIMIT}),
         list_asks, title="List asks"),
    Tool("resolve_ask", "Close an ask (action done) or put it off (action snooze, days 1-30, default 1); note says "
         "what happened. Only when the user really did it or asked you to snooze it. done on an apply ask only closes it: the job is not "
         "marked applied.",
         _schema({"ask_id": {"type": "string"}, "action": {"type": "string", "enum": ["done", "snooze"]},
                  "days": {"type": "integer", "minimum": 1, "maximum": 30}, "note": {"type": "string"}, "agent": _AGENT},
                 ["ask_id", "action"]), resolve_ask, write=True, title="Resolve an ask"),
    Tool("muse_queue", "Muse's work queue (LinkedIn and outreach): the latest check-in note, today's invite budget, three "
         "LinkedIn searches for fresh hiring posts, new leads to contact (hiring-post leads first), follow-ups and DMs "
         "due, referral asks due, outreach tasks (one per application, with the people searches to run), "
         "company_follow_ups (applications with no reply, with the people already known there), suspects to verify, "
         "handoffs and the asks still open with the user; totals count everything. guide=true adds the instruction "
         "texts (the outreach stages, who to look for, the hiring-post play).",
         _schema({"limit": _LIMIT, "guide": {"type": "boolean", "description": "Include the instruction texts"}}),
         muse_queue, title="Muse's queue"),
    Tool("complete_outreach", "Close an outreach task from muse_queue once its people are logged (add_lead with "
         "job_id): lead_ids are the leads you created or used; note says what you did. skip=true when nobody "
         "suitable could be found.",
         _schema({"task_id": {"type": "string"}, "lead_ids": {"type": "array", "items": {"type": "string"}},
                  "note": {"type": "string"}, "skip": {"type": "boolean"}}, ["task_id"]),
         complete_outreach, write=True, title="Complete an outreach task"),
    Tool("list_hiring_posts", "Fresh LinkedIn hiring posts on the Emails screen, newest first, as short rows: "
         "company, poster, email if known, summary, likes and age, plus counts by status over every post. fresh=true "
         "keeps posts under a day old. Filter by status (new, emailed, skipped; comma-separated), text, or the last "
         "N hours; offset pages through them.",
         _schema({"status": {"type": "string"}, "query": {"type": "string"}, "fresh": {"type": "boolean"},
                  "since_hours": {"type": "number", "minimum": 0}, "limit": _LIMIT, "offset": _OFFSET}),
         list_hiring_posts, title="List hiring posts"),
    Tool("add_hiring_post", "Add a LinkedIn \"we're hiring\" post to the Emails screen, where the user emails the "
         "poster directly. Look for posts under a day old with under 100 likes (others are stored too, and "
         "flagged). Send the post's full text as text and your own 2-4 sentence summary as summary; post_url "
         "identifies the post, so sending it again updates it (likes, email) instead of adding a copy. Give "
         "posted_at or posted_hours_ago, likes, the poster and company, the poster's email if you found one, and "
         "agent (your name). Leave status out.",
         _POST_SCHEMA, add_hiring_post, write=True, title="Add a hiring post"),
    Tool("update_hiring_post", "Change a hiring post: status (new, emailed after the user really wrote to the "
         "poster, skipped), summary, email, likes, or any other field. A blank clears a field.",
         _POST_UPDATE_SCHEMA, update_hiring_post, write=True, title="Update a hiring post"),
    Tool("list_stories", "The user's STAR story bank (they write the stories; never write one for them), newest first, as "
         "short rows: title, themes, linked point-bank ids, complete (situation, task, action and result all "
         "filled). Filter by theme or point_id. Also the behavioral themes with no complete story yet and how many "
         "bank points no story links (story_gaps lists them).",
         _schema({"theme": {"type": "string", "enum": list(_STORY_THEMES)},
                  "point_id": {"type": "string", "description": "A resume_bank point id"}}),
         list_stories, title="List STAR stories"),
    Tool("get_story", "One STAR story in full: situation, task, action, result, learning, themes and the point-bank "
         "points it backs.", _schema({"story_id": {"type": "string"}}, ["story_id"]), get_story, title="STAR story"),
    Tool("upsert_story", "Save a STAR story the user wrote or dictated, in their words: leave story_id out to add one "
         "(title required), or give story_id to change only the fields sent (an empty text clears that field; "
         "themes and point_ids replace the lists). Other stories are never touched and nothing is deleted. Never "
         "invent or embellish facts: anything not from the user stays out. themes: "
         + ", ".join(_STORY_THEMES) + "; point_ids: ids from the point bank (story_gaps lists them).",
         _schema({"story_id": {"type": "string"}, "title": {"type": "string", "maxLength": 120},
                  **{k: {"type": "string", "maxLength": 2000} for k in ("situation", "task", "action", "result",
                                                                         "learning")},
                  "themes": {"type": "array", "items": {"type": "string", "enum": list(_STORY_THEMES)}},
                  "point_ids": {"type": "array", "items": {"type": "string"}}}),
         upsert_story, write=True, title="Save a STAR story"),
    Tool("story_gaps", "What the STAR story bank still lacks: the common behavioral themes with no complete story "
         "(and those only a draft covers), and the point-bank points (id, role or project) that no story backs. "
         "Use it to suggest which story the user should write next.", _schema({}), story_gaps,
         title="STAR story gaps"),
    Tool("duet_queue", "Duet's work queue (email and scheduling): the threads that need a reply, waiting threads "
         "past their date, sent emails due a follow-up, interviews in the next 14 days and whether they have prep, "
         "email drafts waiting for the user's Send, handoffs from Muse and Duet's latest check-in note.",
         _schema({"limit": _LIMIT}), duet_queue, title="Duet's queue"),
    Tool("draft_email", "Draft an email for the user to send: it becomes an ask they send with one tap (Today, Emails or "
         "Telegram); nothing is sent by this call. to, subject and body (plain text); why is one line for them. Name "
         "what it is about: lead_id, job_id or post_id (a hiring post). thread_id (from list_emails) or reply_to_ask "
         "(an email already sent from the app) makes it a reply in that thread: to and subject may then be left out. "
         "Put {resume_link} in the body for a link to the right résumé: the job's tailored copy, or the one made for "
         "the post (started here when the post has none). resume picks another one (id or name) or none; "
         "attach_resume=true attaches the PDF too.",
         _schema({"to": {"type": "array", "items": {"type": "string"}, "description": "Addresses"},
                  "cc": {"type": "array", "items": {"type": "string"}},
                  "subject": {"type": "string", "maxLength": 2000}, "body": {"type": "string", "maxLength": 10000},
                  "lead_id": {"type": "string"},
                  "job_id": {"type": "string", "description": "A job's id or number"},
                  "post_id": {"type": "string", "description": "An id from list_hiring_posts"},
                  "thread_id": {"type": "string", "description": "An id from list_emails"},
                  "reply_to_ask": {"type": "string", "description": "The ask id of an email already sent"},
                  "resume": {"type": "string", "description": "auto (default), none, or a résumé id or name"},
                  "attach_resume": {"type": "boolean"},
                  "why": {"type": "string", "maxLength": 2000}, "agent": _AGENT}, ["body"]),
         draft_email, write=True, title="Draft an email"),
    Tool("update_draft", "Change an email draft that the user has not sent yet: only the fields given (to, cc, subject, "
         "body) are replaced.",
         _schema({"ask_id": {"type": "string"}, "to": {"type": "array", "items": {"type": "string"}},
                  "cc": {"type": "array", "items": {"type": "string"}},
                  "subject": {"type": "string", "maxLength": 2000}, "body": {"type": "string", "maxLength": 10000},
                  "agent": _AGENT}, ["ask_id"]), update_draft, write=True, title="Change a draft"),
    Tool("tailor_resume", "Make a résumé tailored to a job (job_id), a hiring post (post_id) or any job description "
         "(text, with label: the company, or the person's name when no company is known). resume names the base; left "
         "out, the base of the role's lane is used. mode pick (the default) only picks wordings the user approved; it "
         "answers the copy that already exists, or a run_id to poll with get_run. mode rewrite has the model reword "
         "the résumé from the job description, with notes (facts or emphasis from the user, in their words): always a "
         "new copy and a run_id, and the user reviews its changes in the app before it is sent anywhere.",
         _schema({"job_id": {"type": "string", "description": "A job's id or number"}, "post_id": {"type": "string"},
                  "text": {"type": "string", "maxLength": 20000}, "label": {"type": "string", "maxLength": 120},
                  "mode": {"type": "string", "enum": ["pick", "rewrite"], "description": "pick by default"},
                  "notes": {"type": "string", "maxLength": 2000, "description": "Only for mode rewrite"},
                  "resume": {"type": "string", "description": "Base résumé, by id or name"}, "agent": _AGENT}),
         tailor_resume, write=True, title="Tailor a résumé"),
    Tool("log_email", "Record an email thread from the mailbox so it is tracked on the Emails screen, or update it "
         "(matched by gmail_thread_id; only the fields sent change). Give the latest message: gmail_message_id, "
         "message_id (its RFC Message-ID, so replies thread), references, from, subject, last_at, a one or two "
         "sentence summary, category and state (needs_reply, needs_varad, waiting, fyi, done), next_step and due_on. "
         "Link it to application_id, job_id or lead_id when known.",
         _schema({"gmail_thread_id": {"type": "string"}, "gmail_message_id": {"type": "string"},
                  "message_id": {"type": "string"}, "references": {"type": "string"},
                  "subject": {"type": "string"}, "from_name": {"type": "string"}, "from_email": {"type": "string"},
                  "summary": {"type": "string", "maxLength": 2000},
                  "category": {"type": "string", "enum": ["interview", "recruiter", "application", "offer",
                                                          "rejection", "other"]},
                  "state": {"type": "string", "enum": ["needs_reply", "needs_varad", "waiting", "fyi", "done"]},
                  "next_step": {"type": "string", "maxLength": 2000},
                  "due_on": {"type": "string", "description": "YYYY-MM-DD, or empty to clear"},
                  "application_id": {"type": "string"}, "lead_id": {"type": "string"},
                  "job_id": {"type": "string", "description": "A job's id or number"},
                  "last_at": {"type": "string", "description": "ISO time of the latest message"}, "agent": _AGENT},
                 ["gmail_thread_id"]), log_email, write=True, title="Log an email thread"),
    Tool("list_emails", "Tracked email threads, latest first. Filter by state (comma-separated), by text (sender, "
         "subject, summary) or to the last N days.",
         _schema({"state": {"type": "string"}, "query": {"type": "string"}, "since_days": _SINCE, "limit": _LIMIT}),
         list_emails, title="List email threads"),
    Tool("history", "What was done each day in outreach (lane people) and email (lane email): counts and events, "
         "newest day first.",
         _schema({"days": {"type": "integer", "minimum": 1, "maximum": 90},
                  "lane": {"type": "string", "enum": ["people", "email"]}}), history, title="Outreach history"),
    Tool("quarantine", "Flag a LinkedIn profile that looks like a consultancy or a résumé-marketing service. state "
         "suspect (default) puts it on the list to verify; quarantined (needs reason and evidence) blocks it: its "
         "leads and posts are skipped and open asks closed; cleared lifts it. related_to (a flagged person's profile) "
         "with relation says how this one was found.",
         _schema({"linkedin_url": {"type": "string"}, "name": {"type": "string"},
                  "state": {"type": "string", "enum": ["suspect", "quarantined", "cleared"]},
                  "reason": {"type": "string", "maxLength": 2000}, "evidence": {"type": "string", "maxLength": 4000},
                  "related_to": {"type": "string", "description": "Profile URL or slug"},
                  "relation": {"type": "string", "enum": ["liked", "shared", "commented", "coworker"]},
                  "headline": {"type": "string"}, "company": {"type": "string"}, "agent": _AGENT},
                 ["linkedin_url"]), quarantine, write=True, title="Quarantine a profile"),
    Tool("list_quarantine", "Flagged profiles, newest first. Filter by state (suspect, quarantined, cleared) or look "
         "up one by slug (or profile URL).",
         _schema({"state": {"type": "string"}, "slug": {"type": "string"}, "limit": _LIMIT}), list_quarantine,
         title="List flagged profiles"),
    Tool("handoff", "Pass a piece of work to the other agent (to_agent muse or duet); it shows in that agent's queue "
         "until complete_task closes it. text says what to do; lead_id, job_id and link say about what.",
         _schema({"to_agent": {"type": "string", "enum": ["muse", "duet"]}, "text": {"type": "string", "maxLength": 2000},
                  "lead_id": {"type": "string"}, "job_id": {"type": "string", "description": "A job's id or number"},
                  "link": {"type": "string"}, "agent": _AGENT}, ["to_agent", "text"]),
         handoff, write=True, title="Hand work over"),
    Tool("complete_task", "Close a task from an agent's queue (outreach, company follow-up or handoff): lead_ids are "
         "the people logged or contacted, note says what was done. skip=true when nobody suitable could be found.",
         _schema({"task_id": {"type": "string"}, "lead_ids": {"type": "array", "items": {"type": "string"}},
                  "note": {"type": "string"}, "skip": {"type": "boolean"}, "agent": _AGENT}, ["task_id"]),
         complete_task, write=True, title="Complete a task"),
)

BY_NAME = {t.name: t for t in TOOLS}

INSTRUCTIONS = (
    "JobNavigator holds one person's job search: the jobs found for them, their applications, résumés, "
    "profile, the people they are reaching out to for referrals, and fresh LinkedIn hiring posts to email "
    "(add_hiring_post). List tools return short rows with ids; "
    "call a get tool with an id for the full item. Call overview first for questions about progress. Before "
    "drafting outreach in the user's voice, read get_profile and the lead (get_lead). Change a lead's status "
    "only after the step was really taken. An outreach agent works from muse_queue, logs every person with "
    "add_lead and every step with update_lead; an email agent works from duet_queue and logs threads with log_email. "
    "Emails go out only when the user sends the draft made with draft_email; other steps only the user can take "
    "(files, decisions) are raised with ask_varad."
)


def annotations(t: Tool) -> dict:
    """The MCP tool annotations of a tool: read-only or not, and whether a repeat call adds a row."""
    return {"title": t.title or t.name, "readOnlyHint": not t.write, "destructiveHint": False,
            "idempotentHint": not t.write or t.name not in ("add_lead", "log_note", "add_hiring_post", "ask_varad",
                                                                     "upsert_story", "draft_email", "handoff"),
            "openWorldHint": False}


def listing(can_write: bool) -> list:
    """The tools a connection with or without the write scope may call, as MCP tool entries."""
    return [{"name": t.name, "title": t.title or t.name, "description": t.description, "inputSchema": t.schema,
             "annotations": annotations(t)} for t in TOOLS if can_write or not t.write]


def call(db, name: str, args, can_write: bool) -> str:
    """Run a tool and return its result as compact JSON text. Raises ToolError."""
    tool = BY_NAME.get(name)
    if tool is None or (tool.write and not can_write):
        raise ToolError(f"Unknown tool {name!r}" if tool is None
                        else f"{name} changes data and this connection is read-only")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object")
    unknown = [k for k in args if k not in tool.schema["properties"]]
    if unknown:
        raise ToolError(f"Unknown argument(s) {', '.join(unknown)}; {name} takes: "
                        f"{', '.join(tool.schema['properties']) or 'none'}")
    missing = [k for k in tool.schema["required"] if args.get(k) in (None, "")]
    if missing:
        raise ToolError(f"Missing required argument(s): {', '.join(missing)}")
    return json.dumps(_lean(tool.fn(db, args)), ensure_ascii=False, separators=(",", ":"), default=str)
