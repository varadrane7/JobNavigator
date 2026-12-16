"""The day's two Telegram messages (they replace the old digest and nag texts; the plumbing is the same:
`digest_cron` sends the morning plan through telegram.send_digest, `nag_cron` sends the scorecard through
nag.send_nag).

Morning plan (09:00): today's apply list (status new, posted in the last 48 hours, then up to 7 days when too
few, in the US, fit at or above `fit_score_threshold`, keyword coverage at or above `ats_min_coverage`; within
each freshness band, companies with an H-1B record (likely/possible) first, then unknown, then unlikely; inside
that, LinkedIn Easy Apply links after the other link kinds; then the best fit and coverage blend, then freshest;
at most 3 per company; staffing agencies (AGENCY_RE) and companies in `company_exclude_global` are left out;
`nag_apply_target` of them), each with its sponsor
record and the base résumé of its lane; follow-ups due (Muse's leads, Varad's application emails); open
asks; outreach tasks waiting for Muse. On Sundays, a line asking for the weekly review with Claude.

Scorecard (22:00): applied today against the target, connection requests and messages logged today
(Muse's share), replies, open asks, overdue follow-ups.
"""
import html
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import case, func, or_

from backend.models.db import Application, Contact, Job, Resume
from backend.tz import day_start, local_today

FRESH_HOURS = 48
OLDER_DAYS = 7          # the fill when too few fresh jobs are left
MAX_PER_COMPANY = 3    # skip a company with this many applications, or this many jobs already listed today
# Staffing agencies and resellers of other companies' postings: their LinkedIn Easy Apply posts score high on fit
# and crowded out direct employers with a sponsor record, so the apply list leaves them out.
AGENCY_RE = re.compile(r"\b(staffing|recruit(ing|ment|ers)?|talent (acquisition|solutions|partners|group)|"
                       r"search (group|partners)|jobgether|dice)\b", re.I)
LANES = ("Full-stack/AI", "Fintech/Banks", "Backend")
_FINTECH = re.compile(r"\b(bank\w*|fintech|financ\w*|payments?|trading|capital|securities|brokerage|wealth|"
                      r"asset management|invest\w*|lending|credit|insurance|jpmorgan|goldman|citi\w*|morgan stanley|"
                      r"barclays|hsbc|blackrock|fidelity|vanguard|schwab|stripe|plaid|visa|mastercard|amex|"
                      r"american express|capital one|bloomberg|nasdaq|nyse)\b", re.I)
_FULLSTACK_AI = re.compile(r"\b(full[\s-]?stack|front[\s-]?end|react|ai|a\.i\.|ml|machine learning|llm|gen\s?ai|"
                           r"applied scientist|data scien\w*|agent\w*)\b", re.I)
_RESUME_LANE = (("Fintech/Banks", re.compile(r"fin|bank", re.I)),
                ("Backend", re.compile(r"back", re.I)),
                ("Full-stack/AI", re.compile(r"full|\bai\b|\bml\b|stack", re.I)))


def _int_setting(db, key: str, default: int) -> int:
    from backend.accounts.settings import get_setting
    try:
        return int(str(get_setting(db, key) or default).strip())
    except ValueError:
        return default


def lane(job: Job) -> str:
    """Full-stack/AI, Fintech/Banks or Backend, from the company, the title and the posting. Pure."""
    head = f"{job.company or ''} {job.title or ''}"
    if _FINTECH.search(head) or len(_FINTECH.findall((job.description or "")[:4000])) >= 3:
        return "Fintech/Banks"
    if _FULLSTACK_AI.search(job.title or ""):
        return "Full-stack/AI"
    return "Backend"


def base_resumes_by_lane(db) -> dict:
    """{lane: base résumé name} for the base résumés whose names say their lane (first match wins)."""
    out = {}
    for (name,) in db.query(Resume.name).filter(Resume.is_base.is_(True)).order_by(Resume.created_at).all():
        for ln, rx in _RESUME_LANE:
            if rx.search(name or "") and ln not in out:
                out[ln] = name
                break
    return out


def sponsor_flag(job: Job) -> str:
    v = (job.h1b_verdict or "unknown").lower()
    mark = {"likely": "H-1B ✓", "possible": "H-1B ~", "unlikely": "H-1B ✗"}.get(v, "H-1B ?")
    if job.h1b_company_lca_count:
        mark += f" {job.h1b_company_lca_count} LCA"
    return mark


def _posted(job: Job) -> Optional[datetime]:
    ts = job.posted_at or job.discovered_at
    if ts is not None and ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def apply_list(db, limit: Optional[int] = None, now: Optional[datetime] = None) -> list:
    """Today's apply list as jobs (see apply_list_rows)."""
    return [j for j, _ in apply_list_rows(db, limit, now)]


def _company_counts(db) -> dict:
    """{company key: applications to it} over every application the account has."""
    from backend.curator.names import company_key
    out: dict = {}
    for (name,) in db.query(Job.company).join(Application, Application.job_id == Job.id).all():
        k = company_key(name)
        if k:
            out[k] = out.get(k, 0) + 1
    return out


def _excluded_company_keys(db) -> set:
    """company_key of every name in the account's `company_exclude_global` setting (a JSON list)."""
    import json
    from backend.accounts.settings import get_setting
    from backend.curator.names import company_key
    try:
        names = json.loads(get_setting(db, "company_exclude_global") or "[]")
    except (ValueError, TypeError):
        return set()
    return {company_key(n) for n in names if isinstance(n, str) and company_key(n)} if isinstance(names, list) else set()


def pick_score():
    """SQL: the apply list's rank, half fit and half keyword coverage (analyzer/ats_check.py). A job with no
    coverage (no description, or not checked yet) gets the check's prior (ats_check.PRIOR_P, 60%) in its place, so
    it neither jumps ahead of checked jobs on fit alone nor is dropped."""
    from backend.analyzer.ats_check import PRIOR_P
    return case((Job.ats_coverage.is_(None), 0.5 * Job.best_cv_score + 0.5 * (100 * PRIOR_P)),
                else_=0.5 * Job.best_cv_score + 0.5 * Job.ats_coverage)


def apply_list_rows(db, limit: Optional[int] = None, now: Optional[datetime] = None) -> list:
    """Today's apply list as (job, older) pairs: new, US, fit at or above the threshold, keyword coverage at or
    above `ats_min_coverage` (a job with no coverage passes); best pick_score (fit and coverage), then freshest.
    Jobs posted in the last FRESH_HOURS come first; when fewer than `limit` remain, the rest is filled with jobs
    posted up to OLDER_DAYS ago (same filters and order, `older` True), after the fresh ones.
    A posting found closed (open_state, checked before the plan by curator/open_check.py) is left out.
    Postings a visa holder cannot take (no sponsorship, citizenship or clearance required) are left out (course
    rule: skip "no sponsorship" postings). Inside each freshness band the order is: companies with a sponsor record
    (h1b_verdict likely or possible) first, then unknown (or not looked up), then unlikely (course rule: target
    sponsors); inside each of those, LinkedIn Easy Apply links (link_kind 'easy_apply') after every other link
    kind; then best pick_score, then freshest. Staffing agencies (company name matches AGENCY_RE) and companies in
    the account's `company_exclude_global` list (compared by names.company_key) are left out. At most
    MAX_PER_COMPANY roles per company: a company with that many applications already is skipped, and so is a
    company's next job once that many of its jobs are on today's list."""
    from backend.curator.names import company_key
    from backend.curator.scoring import jd_blocker
    now = now or datetime.now(timezone.utc)
    threshold = _int_setting(db, "fit_score_threshold", 60)
    min_cov = _int_setting(db, "ats_min_coverage", 35)
    limit = limit or _int_setting(db, "nag_apply_target", 15)
    posted = func.coalesce(Job.posted_at, Job.discovered_at)
    applied = _company_counts(db)
    excluded = _excluded_company_keys(db)
    listed: dict = {}
    out: list = []
    fresh_since = now - timedelta(hours=FRESH_HOURS)
    for older, (lo, hi) in ((False, (fresh_since, None)), (True, (now - timedelta(days=OLDER_DAYS), fresh_since))):
        if len(out) >= limit:
            break
        q = db.query(Job).filter(Job.status == "new", Job.loc_country == "US", posted >= lo,
                                 Job.best_cv_score >= threshold,
                                 or_(Job.ats_coverage.is_(None), Job.ats_coverage >= min_cov),
                                 or_(Job.open_state.is_(None), Job.open_state != "closed"))
        if hi is not None:
            q = q.filter(posted < hi)
        sponsor_rank = case((Job.h1b_verdict.in_(("likely", "possible")), 0), (Job.h1b_verdict == "unlikely", 2),
                            else_=1)
        easy_last = case((Job.link_kind == "easy_apply", 1), else_=0)
        rows = (q.order_by(sponsor_rank, easy_last, pick_score().desc(), posted.desc())
                .limit(limit * 6).all())
        for j in rows:
            if len(out) >= limit:
                break
            k = company_key(j.company)
            if k and (applied.get(k, 0) >= MAX_PER_COMPANY or listed.get(k, 0) >= MAX_PER_COMPANY):
                continue
            if jd_blocker(j.description or "") or (k and k in excluded) or AGENCY_RE.search(j.company or ""):
                continue
            listed[k] = listed.get(k, 0) + 1
            out.append((j, older))
    return out


def applied_today(db, today: Optional[date] = None) -> int:
    """Applications marked Applied since local midnight."""
    return db.query(Application).filter(Application.applied_at >= day_start(today)).count()


def remaining_today(db, today: Optional[date] = None, more: int = 0) -> tuple[int, int, int]:
    """(target, applied today, jobs still to list). The list shrinks as jobs are marked Applied and stops at the
    day's target, instead of refilling from the pool; `more` lists that many extra on request."""
    target = _int_setting(db, "nag_apply_target", 15)
    done = applied_today(db, today)
    return target, done, max(0, target - done) + max(0, more)


def _age(job: Job, now: datetime) -> str:
    ts = _posted(job)
    if ts is None:
        return "?"
    hours = max(0, int((now - ts).total_seconds() // 3600))
    return f"{hours}h" if hours < 48 else f"{hours // 24}d"


def job_line(job: Job, resumes: dict, now: datetime, older: bool = False) -> str:
    ln = lane(job)
    base = resumes.get(ln)
    score = f"fit {round(job.best_cv_score)}" if job.best_cv_score is not None else "fit ?"
    if job.ats_coverage is not None:
        score += f" · kw {job.ats_coverage}%"
    blockers = (job.ats_report.get("blockers") or [])[:3] if isinstance(job.ats_report, dict) else []
    e = lambda s: html.escape(str(s or ""), quote=False)
    url = job.apply_url or job.url
    head = f"<b>{e(job.company)}</b> · {e(job.title)}"
    if url:
        head = f'<a href="{html.escape(url, quote=True)}">{e(job.company)} · {e(job.title)}</a>'
    return (f"{head}\n    {score} · {_age(job, now)}{' <i>older</i>' if older else ''} · {sponsor_flag(job)} · {ln} → "
            f"{e(base) if base else '<i>no ' + e(ln) + ' base yet</i>'}"
            + (f"\n    ⚠ needs {e(', '.join(blockers))}" if blockers else ""))


def _counts(db, today: date) -> dict:
    from backend.curator import actions, followups
    muse_due = len(followups.due_leads(db, today))
    asks = actions.open_items(db, actions.VARAD, today)
    outreach = actions.open_items(db, actions.MUSE, today, kinds=(actions.OUTREACH,))
    return {"muse_due": muse_due, "asks": asks, "outreach": outreach,
            "app_fu": [a for a in asks if a.kind == actions.APP_FOLLOW_UP]}


MAX_ASK_BUTTONS = 8


def _story_line(db) -> str:
    """The Sunday nudge for the STAR story bank (one STAR story a week)."""
    from backend.curator import stories
    try:
        missing = stories.missing_theme_count(db)
    except Exception:
        return "📖 STAR stories: write this week's story (story_gaps shows what is missing)."
    if not missing:
        return "📖 STAR stories: every common behavioral theme has a story; rehearse one this week."
    return (f"📖 STAR stories: {missing} of {len(stories.THEMES)} behavioral themes have no story yet; "
            "write one this week (story_gaps shows which).")


def morning_plan(db, today: Optional[date] = None, now: Optional[datetime] = None) -> tuple[str, Optional[dict]]:
    """(HTML text, inline keyboard or None)."""
    from backend.curator import actions
    today = today or local_today()
    now = now or datetime.now(timezone.utc)
    target, done, left = remaining_today(db, today)
    rows = apply_list_rows(db, left, now) if left else []
    jobs = [j for j, _ in rows]
    n_older = sum(1 for _, o in rows if o)
    resumes = base_resumes_by_lane(db)
    c = _counts(db, today)
    lines = [f"☀️ <b>Plan · {today.strftime('%a %b %d')}</b>"]
    count = f"{len(jobs) - n_older} fresh" + (f" + {n_older} older" if n_older else "")
    lines.append(f"\n<b>Apply today</b> ({count}, target {target}): new, under {FRESH_HOURS}h (then up to "
                 f"{OLDER_DAYS}d), US, fit ≥ {_int_setting(db, 'fit_score_threshold', 60)}, "
                 f"kw ≥ {_int_setting(db, 'ats_min_coverage', 35)}%")
    if jobs:
        lines += [f"{i}. {job_line(j, resumes, now, o)}" for i, (j, o) in enumerate(rows, 1)]
    else:
        lines.append(f"Target done ({done}/{target})." if not left else
                     "Nothing fresh above the threshold. Search the boards yourself (past 24h).")
    lines.append(f"\n<b>Follow-ups due</b>: Muse {c['muse_due']} lead{'s' if c['muse_due'] != 1 else ''} · "
                 f"you {len(c['app_fu'])} application email{'s' if len(c['app_fu']) != 1 else ''}")
    # agent asks first (each in full), then the application follow-up emails (one short line each)
    asks = sorted(c["asks"], key=lambda a: a.kind == actions.APP_FOLLOW_UP)
    kb_rows = []
    if asks:
        lines.append(f"\n<b>Open asks</b> ({len(asks)})")
        for i, a in enumerate(asks, 1):
            r = actions.row(db, a)
            if a.kind == actions.APP_FOLLOW_UP:
                rnd = "2nd" if (a.dedupe_key or "").endswith(":2") else "1st"
                lines.append(f"{i}. ✉️ {rnd} follow-up email: {html.escape(r.get('company') or '?')} · "
                             f"{html.escape((r.get('title') or '')[:60])}")
            else:
                label = actions.KIND_LABEL.get(a.kind, a.kind)
                lines.append(f"{i}. <i>{html.escape(label)}</i>: {actions.ask_line(r)}")
            if i <= MAX_ASK_BUTTONS:
                kb_rows.append([{"text": f"✅ {i}", "callback_data": actions.CB_DONE + r["id"]},
                                {"text": f"💤 {i}", "callback_data": actions.CB_SNOOZE + r["id"]}])
        if len(asks) > MAX_ASK_BUTTONS:
            lines.append(f"<i>Buttons for 1-{MAX_ASK_BUTTONS}; the rest on Today.</i>")
    else:
        lines.append("\n<b>Open asks</b>: none")
    if c["outreach"]:
        names = ", ".join(sorted({actions.row(db, o).get("company") or "?" for o in c["outreach"]})[:6])
        lines.append(f"<b>Muse outreach waiting</b>: {len(c['outreach'])} job{'s' if len(c['outreach']) != 1 else ''} "
                     f"({html.escape(names)})")
    else:
        lines.append("<b>Muse outreach waiting</b>: none")
    if today.weekday() == 6:
        lines.append("\n🗓 <b>Sunday</b>: run the weekly review with Claude (reply and interview rates by lane, "
                     "résumé and source; adjust searches and targets).")
        lines.append(_story_line(db))
    return "\n".join(lines), ({"inline_keyboard": kb_rows} if kb_rows else None)


def scorecard_numbers(db, today: Optional[date] = None) -> dict:
    from backend.curator import actions, followups
    today = today or local_today()
    start = day_start(today)
    applied = db.query(Application).filter(Application.applied_at >= start).count()
    req_q = db.query(Contact).filter(Contact.invited_on == today)
    requests = req_q.count()
    muse = Contact.source.like("agent:muse%")
    requests_muse = req_q.filter(muse).count()
    msg_q = db.query(Contact).filter(Contact.contacted_on == today, Contact.status == "messaged")
    messages = msg_q.count()
    messages_muse = msg_q.filter(muse).count()
    follow_ups = db.query(Contact).filter(Contact.follow_up_sent_on == today).count()
    replies = (db.query(Contact).filter(Contact.status.in_(("replied", "referral")),
                                        Contact.last_action_at >= start).count())
    emails = db.query(Application).filter(Application.last_email_received >= start).count()
    asks = actions.open_items(db, actions.VARAD, today)
    overdue_apps = [a for a in asks if a.kind == actions.APP_FOLLOW_UP and a.created_at is not None
                    and followups.local_date(a.created_at) < today]
    overdue_leads = len([c for c in followups.due_leads(db, today)
                         if c.status in followups.ACTIVE and c.next_action_at is not None and c.next_action_at < today])
    return {"applied": applied, "requests": requests, "requests_muse": requests_muse, "messages": messages,
            "messages_muse": messages_muse, "follow_ups": follow_ups, "replies": replies, "emails": emails,
            "open_asks": len(asks), "overdue_app_follow_ups": len(overdue_apps), "overdue_lead_follow_ups": overdue_leads,
            "outreach_waiting": len(actions.open_items(db, actions.MUSE, today, kinds=(actions.OUTREACH,)))}


def scorecard(db, today: Optional[date] = None) -> str:
    today = today or local_today()
    n = scorecard_numbers(db, today)
    apply_t = _int_setting(db, "nag_apply_target", 15)
    req_t = _int_setting(db, "nag_request_target", 20)
    mark = lambda have, want: "✅" if have >= want else "❌"
    lines = [f"🌙 <b>Scorecard · {today.strftime('%a %b %d')}</b>",
             f"{mark(n['applied'], apply_t)} Applied {n['applied']}/{apply_t}",
             f"{mark(n['requests'], req_t)} Connection requests {n['requests']}/{req_t} (Muse {n['requests_muse']})",
             f"✉️ Messages {n['messages']} (Muse {n['messages_muse']}) · follow-ups {n['follow_ups']}",
             f"💬 Replies {n['replies']} · application emails {n['emails']}",
             f"🙋 Open asks {n['open_asks']} · Muse outreach waiting {n['outreach_waiting']}",
             f"⏰ Overdue follow-ups: {n['overdue_lead_follow_ups']} leads, {n['overdue_app_follow_ups']} application emails"]
    if n["applied"] < apply_t:
        lines.append(f"{apply_t - n['applied']} applications short. The list is on Today.")
    return "\n".join(lines)


def daily_upkeep(db, today: Optional[date] = None) -> dict:
    """What the lead scout used to do each morning plus the application follow-ups: close leads that ran out of
    follow-ups, put due ones on today's list, raise application follow-up asks. Commits."""
    from backend.curator import actions, followups
    today = today or local_today()
    due = followups.mark_due(db, today, commit=False)
    new = actions.raise_app_follow_ups(db, today)
    db.commit()
    return {"lead_follow_ups_due": due, "app_follow_ups_raised": len(new)}
