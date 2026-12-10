"""Nightly open check: before the morning plan (digest_cron), the apply list's next jobs whose open state is
older than a day are checked again (scraper/_shared/still_open.ensure_checked), so a closed posting drops off the
list Varad gets (plan.apply_list_rows leaves out open_state 'closed').

Cost: no LLM, and no LinkedIn session. A job with an employer link is checked on that link (Greenhouse/Lever APIs or
the page itself); a LinkedIn-only job is checked on LinkedIn's public job page, which uses neither the mock nor the
main session, so it takes nothing from li_budget. Those LinkedIn page checks go last, spaced out and capped
(LinkedIn throttles the server's address), and stop for the run after LINKEDIN_MISS_STOP pages in a row get no answer.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("jobnavigator.curator.open_check")

LIMIT = 30                  # the apply list's next ~30 jobs
LINKEDIN_MAX = 15           # LinkedIn public-page checks per run
LINKEDIN_GAP = 3.0          # seconds between them
LINKEDIN_MISS_STOP = 2      # LinkedIn did not answer this many times in a row: leave the rest for the next run


def _aware(d):
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def on_linkedin(job) -> bool:
    """True when the check would go to LinkedIn (no employer link known)."""
    from backend.scraper._shared.link_kinds import job_link
    from backend.scraper._shared.postings import posting_key
    return (posting_key(job_link(job)) or "").startswith("linkedin:")


def candidates(db, limit: int = LIMIT, now: Optional[datetime] = None) -> list:
    """The apply list's next `limit` jobs (plan.apply_list_rows) whose open state is missing or over a day old."""
    from backend.curator import plan
    from backend.scraper._shared.still_open import FRESH_FOR
    now = now or datetime.now(timezone.utc)
    return [j for j, _ in plan.apply_list_rows(db, limit=limit, now=now)
            if j.open_checked_at is None or now - _aware(j.open_checked_at) >= FRESH_FOR]


async def run_open_check(db, limit: int = LIMIT, now: Optional[datetime] = None, check=None,
                         gap: float = LINKEDIN_GAP) -> dict:
    """Check the candidates: employer links first, LinkedIn public pages last (capped, spaced). Changes only the
    jobs' open_state / open_reason / open_checked_at (and the apply target), never a status."""
    from backend.scraper._shared.still_open import ensure_checked
    check = check or ensure_checked
    jobs = candidates(db, limit, now)
    jobs.sort(key=on_linkedin)          # stable: apply-list order within each group
    out = {"candidates": len(jobs), "checked": 0, "open": 0, "closed": 0, "unknown": 0, "errors": 0,
           "linkedin_checked": 0, "linkedin_left": 0, "closed_jobs": []}
    misses = 0
    for job in jobs:
        li = on_linkedin(job)
        if li:
            if out["linkedin_checked"] >= LINKEDIN_MAX or misses >= LINKEDIN_MISS_STOP:
                out["linkedin_left"] += 1
                continue
            if out["linkedin_checked"] and gap:
                await asyncio.sleep(gap)
            out["linkedin_checked"] += 1
        label = f"{job.company} — {job.title}"
        try:
            state = (await check(db, job, force=True)).get("open_state") or "unknown"
        except Exception as e:
            logger.warning(f"open check failed for {job.id}: {e}")
            db.rollback()
            out["errors"] += 1
            continue
        out["checked"] += 1
        out[state if state in ("open", "closed") else "unknown"] += 1
        if state == "closed":
            out["closed_jobs"].append(label)
        if li:
            misses = misses + 1 if state == "unknown" and "did not answer" in (job.open_reason or "") else 0
    return out


def summary_text(r: dict) -> str:
    if not r["candidates"]:
        return "Open check: every listed job was checked in the last day"
    text = (f"Open check: {r['checked']} of {r['candidates']} checked, {r['closed']} closed, {r['open']} open, "
            f"{r['unknown']} unknown")
    if r["linkedin_left"]:
        text += f", {r['linkedin_left']} LinkedIn left for later"
    if r["errors"]:
        text += f", {r['errors']} failed"
    if r["closed_jobs"]:
        text += ". Closed: " + "; ".join(r["closed_jobs"][:5])
    return text
