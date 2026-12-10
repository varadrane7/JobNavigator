"""Reply and rejection patterns for the Sunday review (read-only).

Applications from the last N days, grouped by: the résumé used (its base name), the lane of the job
(curator/plan.py), the job source, the posting's age when Varad applied, the company's sponsor record, the
job's keyword coverage band, its fit band and the tailored résumé's coverage band. Lane, source, age, fit and
coverage come from what was stored when the job became Applied (Application.apply_signals), else from the job.
Each group reports applied, acknowledged (an "application received" email), replies (any email back or a
move past applied), interviews (reached interview or offer, per status_transitions), rejections, and those as a
share of applied. `tailored_resume_coverage` compares tailored résumés made after the 2026-12-09 point-bank
expansion with the 47% baseline (read-only).
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.models.db import Application, Job

AGE_BUCKETS = ("<24h", "1-3d", "3-7d", "older", "unknown")
COVERAGE_BANDS = ("<50", "50-69", "70-84", "85+", "unknown")
FIT_BANDS = ("<60", "60-69", "70-79", "80+", "unknown")
MIN_GROUP = 10          # below this a rate says little; flagged as small


def _aware(d):
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def _signal(app: Application, key: str, fallback=None):
    """A value stored at apply time (Application.apply_signals), else `fallback`."""
    v = (app.apply_signals or {}).get(key) if isinstance(app.apply_signals, dict) else None
    return fallback if v is None else v


def coverage_band(pct) -> str:
    if pct is None:
        return "unknown"
    return "<50" if pct < 50 else "50-69" if pct < 70 else "70-84" if pct < 85 else "85+"


def fit_band(score) -> str:
    if score is None:
        return "unknown"
    return "<60" if score < 60 else "60-69" if score < 70 else "70-79" if score < 80 else "80+"


def job_coverage(app: Application, job: Job) -> str:
    return coverage_band(_signal(app, "coverage", job.ats_coverage))


def job_fit(app: Application, job: Job) -> str:
    return fit_band(_signal(app, "fit", job.best_cv_score))


def tailored_coverage(app: Application, job: Job) -> str:
    pct = _signal(app, "tailored_coverage")
    return "not tailored" if pct is None else coverage_band(pct)


def lane_at_apply(app: Application, job: Job) -> str:
    from backend.curator import plan
    return _signal(app, "lane") or plan.lane(job)


def source_at_apply(app: Application, job: Job) -> str:
    return _signal(app, "source") or job.source or "unknown"


def _age_from_hours(hours) -> str:
    if hours < 24:
        return "<24h"
    if hours < 72:
        return "1-3d"
    if hours < 168:
        return "3-7d"
    return "older"


def posting_age(app: Application, job: Job) -> str:
    """How old the posting was when Varad applied: <24h, 1-3d, 3-7d, older or unknown."""
    hours = _signal(app, "posting_age_hours")
    if isinstance(hours, (int, float)):
        return _age_from_hours(hours)
    snap = app.jd_snapshot or {}
    posted = job.posted_at or job.discovered_at
    if posted is None and snap.get("posted_at"):
        try:
            posted = datetime.fromisoformat(snap["posted_at"])
        except (TypeError, ValueError):
            posted = None
    if posted is None or app.applied_at is None:
        return "unknown"
    return _age_from_hours((_aware(app.applied_at) - _aware(posted)).total_seconds() / 3600)


def resume_used(app: Application) -> str:
    name = (app.cv_version_used or "").split(" → ")[0].strip()
    return name or "(not recorded)"


def sponsor_record(job: Job) -> str:
    return (job.h1b_verdict or "unknown").lower()


def _auto_rejected(app: Application) -> bool:
    """Closed by the stale-application sweep (no answer), not by the company."""
    last = (app.status_transitions or [])[-1:] or [{}]
    return app.status == "rejected" and last[0].get("source") == "scheduler"


def interviewed(app: Application) -> bool:
    """Reached interview or offer, now or at any point (a rejection after an interview still counts)."""
    if app.status in ("interview", "offer"):
        return True
    return any(t.get("to") in ("interview", "offer") for t in (app.status_transitions or []) if isinstance(t, dict))


def _replied(app: Application) -> bool:
    if app.last_email_received is not None or interviewed(app):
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
        g["interviews"] += interviewed(app)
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


# Step 4 (point-bank expansion, 2026-12-09): tailored copies made after this are measured against the 47% average
# coverage of the 55 copies made before it.
STEP4_SINCE = datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc)      # 2026-12-09 23:00 ET
STEP4_BASELINE_PCT = 47


def tailored_coverage_report(db, since: datetime = STEP4_SINCE, baseline: int = STEP4_BASELINE_PCT) -> dict:
    """Read-only: keyword coverage of tailored résumés (json_data['_tailor_report']['coverage'], pick_tailor) made
    since `since`, against `baseline` and against the copies made before. Runs no tailoring."""
    from backend.models.db import Resume
    before, after = [], []
    rows = (db.query(Resume.name, Resume.created_at, Resume.json_data)
            .filter(Resume.is_base.is_(False)).order_by(Resume.created_at).all())
    for name, created, data in rows:
        rep = (data or {}).get("_tailor_report") or {}
        cov = rep.get("coverage") if isinstance(rep.get("coverage"), dict) else rep
        pct = cov.get("coverage_pct") if isinstance(cov, dict) else None
        if not isinstance(pct, (int, float)) or created is None:
            continue
        (after if _aware(created) >= since else before).append((name, _aware(created), round(pct)))

    def stats(xs):
        vals = sorted(p for _, _, p in xs)
        if not vals:
            return {"copies": 0, "avg_pct": None, "median_pct": None}
        mid = len(vals) // 2
        med = vals[mid] if len(vals) % 2 else round((vals[mid - 1] + vals[mid]) / 2)
        return {"copies": len(vals), "avg_pct": round(sum(vals) / len(vals)), "median_pct": med,
                "at_or_above_70": sum(v >= 70 for v in vals)}
    a = stats(after)
    return {"since": since.isoformat(), "baseline_pct": baseline, "after": a, "before": stats(before),
            "change_vs_baseline": (a["avg_pct"] - baseline) if a["avg_pct"] is not None else None,
            "recent": [{"resume": n, "made": c.isoformat(timespec="minutes"), "coverage_pct": p}
                       for n, c, p in after[-10:]],
            "note": ("No tailored copy since the point-bank expansion yet: nothing to compare." if not after else
                     f"{len(after)} copies since the expansion" + (" (fewer than 10: read loosely)." if len(after) < 10
                                                                    else "."))}


def patterns(db, days: int = 60, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = (db.query(Application, Job).join(Job, Job.id == Application.job_id)
            .filter(Application.applied_at >= since).all())
    total = _group(rows, lambda a, j: "all")
    groups = {
        "by_resume": _group(rows, lambda a, j: resume_used(a)),
        "by_lane": _group(rows, lane_at_apply),
        "by_source": _group(rows, source_at_apply),
        "by_posting_age": _group(rows, posting_age, order=AGE_BUCKETS),
        "by_keyword_coverage": _group(rows, job_coverage, order=COVERAGE_BANDS),
        "by_fit": _group(rows, job_fit, order=FIT_BANDS),
        "by_tailored_coverage": _group(rows, tailored_coverage, order=("not tailored",) + COVERAGE_BANDS),
        "by_sponsor_record": _group(rows, lambda a, j: sponsor_record(j),
                                    order=("likely", "possible", "unlikely", "unknown")),
    }
    # the best and worst sizeable groups by reply rate, across every grouping
    sizeable = [{"by": by[3:], **r} for by, rs in groups.items() for r in rs if r["applied"] >= MIN_GROUP]
    sizeable.sort(key=lambda r: (r["reply_pct"] or 0, r["interview_pct"] or 0), reverse=True)
    return {"window_days": days, "since": since.date().isoformat(), "totals": total[0] if total else
            {"applied": 0}, **groups,
            "tailored_resume_coverage": tailored_coverage_report(db),
            "best": [{k: r[k] for k in ("by", "group", "applied", "reply_pct", "interview_pct")} for r in sizeable[:3]],
            "worst": [{k: r[k] for k in ("by", "group", "applied", "reply_pct", "interview_pct")}
                      for r in sizeable[-3:][::-1]] if len(sizeable) > 3 else [],
            "note": (f"Groups under {MIN_GROUP} applications are marked small: read their rates loosely. A reply is "
                     "any email back or a move past applied; acknowledged is an automatic 'application received'; "
                     "rejections leave out applications the stale sweep closed with no answer. Coverage bands: <50, 50-69, "
                     "70-84, 85+; for applications before 2026-12-09 the coverage was computed afterwards on the stored "
                     "posting with the current point bank, and fit is the job's score now.")}
