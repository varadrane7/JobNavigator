"""Reply and rejection patterns for the Sunday review (read-only).

Applications from the last N days, grouped five ways: the résumé used (its base name), the lane of the job
(curator/plan.py), the job source, the posting's age when Varad applied, and the company's sponsor record.
Each group reports applied, acknowledged (an "application received" email), replies (any email back or a
move past applied), interviews (interview or offer), rejections, and those as a share of applied.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.models.db import Application, Job

AGE_BUCKETS = ("<24h", "1-3d", "3-7d", "older", "unknown")
MIN_GROUP = 10          # below this a rate says little; flagged as small


def _aware(d):
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def posting_age(app: Application, job: Job) -> str:
    """How old the posting was when Varad applied: <24h, 1-3d, 3-7d, older or unknown."""
    snap = app.jd_snapshot or {}
    posted = job.posted_at or job.discovered_at
    if posted is None and snap.get("posted_at"):
        try:
            posted = datetime.fromisoformat(snap["posted_at"])
        except (TypeError, ValueError):
            posted = None
    if posted is None or app.applied_at is None:
        return "unknown"
    hours = (_aware(app.applied_at) - _aware(posted)).total_seconds() / 3600
    if hours < 24:
        return "<24h"
    if hours < 72:
        return "1-3d"
    if hours < 168:
        return "3-7d"
    return "older"


def resume_used(app: Application) -> str:
    name = (app.cv_version_used or "").split(" → ")[0].strip()
    return name or "(not recorded)"


def sponsor_record(job: Job) -> str:
    return (job.h1b_verdict or "unknown").lower()


def _auto_rejected(app: Application) -> bool:
    """Closed by the stale-application sweep (no answer), not by the company."""
    last = (app.status_transitions or [])[-1:] or [{}]
    return app.status == "rejected" and last[0].get("source") == "scheduler"


def _replied(app: Application) -> bool:
    if app.last_email_received is not None or app.status in ("interview", "offer"):
        return True
    return app.status == "rejected" and not _auto_rejected(app)


def _pct(n: int, d: int) -> Optional[int]:
    return round(100 * n / d) if d else None


def _group(rows: list, key, order=None) -> list:
    groups: dict = {}
    for app, job in rows:
        g = groups.setdefault(key(app, job) or "(none)", {"applied": 0, "acknowledged": 0, "replies": 0,
                                                          "interviews": 0, "rejections": 0})
        g["applied"] += 1
        g["acknowledged"] += app.acknowledged_at is not None
        g["replies"] += _replied(app)
        g["interviews"] += app.status in ("interview", "offer")
        g["rejections"] += app.status == "rejected" and not _auto_rejected(app)
    out = []
    for name, g in groups.items():
        n = g["applied"]
        out.append({"group": name, **g, "ack_pct": _pct(g["acknowledged"], n), "reply_pct": _pct(g["replies"], n),
                    "interview_pct": _pct(g["interviews"], n), "rejection_pct": _pct(g["rejections"], n),
                    **({"small": True} if n < MIN_GROUP else {})})
    if order:
        rank = {k: i for i, k in enumerate(order)}
        out.sort(key=lambda r: rank.get(r["group"], len(rank)))
    else:
        out.sort(key=lambda r: -r["applied"])
    return out


def patterns(db, days: int = 60, now: Optional[datetime] = None) -> dict:
    from backend.curator import plan
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = (db.query(Application, Job).join(Job, Job.id == Application.job_id)
            .filter(Application.applied_at >= since).all())
    total = _group(rows, lambda a, j: "all")
    groups = {
        "by_resume": _group(rows, lambda a, j: resume_used(a)),
        "by_lane": _group(rows, lambda a, j: plan.lane(j)),
        "by_source": _group(rows, lambda a, j: (j.source or "unknown")),
        "by_posting_age": _group(rows, posting_age, order=AGE_BUCKETS),
        "by_sponsor_record": _group(rows, lambda a, j: sponsor_record(j),
                                    order=("likely", "possible", "unlikely", "unknown")),
    }
    # the best and worst sizeable groups by reply rate, across every grouping
    sizeable = [{"by": by[3:], **r} for by, rs in groups.items() for r in rs if r["applied"] >= MIN_GROUP]
    sizeable.sort(key=lambda r: (r["reply_pct"] or 0, r["interview_pct"] or 0), reverse=True)
    return {"window_days": days, "since": since.date().isoformat(), "totals": total[0] if total else
            {"applied": 0}, **groups,
            "best": [{k: r[k] for k in ("by", "group", "applied", "reply_pct", "interview_pct")} for r in sizeable[:3]],
            "worst": [{k: r[k] for k in ("by", "group", "applied", "reply_pct", "interview_pct")}
                      for r in sizeable[-3:][::-1]] if len(sizeable) > 3 else [],
            "note": (f"Groups under {MIN_GROUP} applications are marked small: read their rates loosely. A reply is "
                     "any email back or a move past applied; acknowledged is an automatic 'application received'; "
                     "rejections leave out applications the stale sweep closed with no answer.")}
