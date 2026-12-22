"""The outreach history: one ActivityLog row (type "outreach") per thing done, for the day-by-day view.

`log_event` is the only writer. Each write path calls it once per event: leads through `log_lead_change`
(add_lead / POST /api/contacts, update_lead, PATCH /api/contacts/{id}, the follow-up pass), the rest where the
thing happens. Events (`what`, which the screens read):

  people   added, invited, connected, messaged, commented, followed_up, replied, referral_asked, referral,
           skipped, post_added, suspect, quarantined, cleared, ask_done
  email    email_drafted, email_sent, email_received, email_answered (an incoming email from someone the app
           emailed), ask_done
"""
from datetime import timedelta, timezone
from typing import NamedTuple, Optional

from backend.models.db import ActivityLog, Contact
from backend.tz import APP_TZ, day_start, local_today

TYPE = "outreach"
PEOPLE, EMAIL = "people", "email"
LANES = (PEOPLE, EMAIL)
MAX_DAYS = 90

# the event of a lead's move to a status (a snooze is not outreach, so it is not an event)
STATUS_EVENT = {"requested": "invited", "connected": "connected", "messaged": "messaged", "replied": "replied",
                "referral": "referral", "skip": "skipped"}
_WORDS = {"added": "Added", "invited": "Invited", "connected": "Connected with", "messaged": "Messaged",
          "commented": "Commented on the post of", "followed_up": "Followed up with", "replied": "Reply from",
          "referral_asked": "Asked for a referral:", "referral": "Referral from", "skipped": "Skipped"}


def log_event(db, what: str, text: str, lane: str, agent: Optional[str] = None, company: Optional[str] = None,
              **ids) -> ActivityLog:
    """Add the event; `ids` are lead_id, ask_id, post_id, thread_id and link (None is left out). Does not commit."""
    details = {"what": what, "lane": lane, "agent": agent, **{k: str(v) for k, v in ids.items() if v}}
    row = ActivityLog(type=TYPE, message=(text or what)[:500], company=company,
                      details={k: v for k, v in details.items() if v})
    db.add(row)
    return row


class LeadState(NamedTuple):
    status: Optional[str]
    follow_ups: int
    stage: Optional[str]


def lead_state(c: Contact) -> LeadState:
    """What `log_lead_change` compares with; take it before changing the lead."""
    return LeadState(c.status, c.follow_ups_sent or 0, c.message_stage)


def log_lead_change(db, c: Contact, before: Optional[LeadState], agent: Optional[str] = None) -> list:
    """The events of a lead's change since `before` (None: the lead is new). Returns their names."""
    whats = []
    if before is None:
        db.flush()          # the new lead's id
        whats.append("added")
    if (before.status if before else "new") != c.status and c.status in STATUS_EVENT:
        whats.append(STATUS_EVENT[c.status])
    if before is not None:
        if before.status == c.status and (c.follow_ups_sent or 0) > before.follow_ups:
            whats.append("followed_up")
        if c.message_stage != before.stage and c.message_stage in ("commented", "referral_asked"):
            whats.append(c.message_stage)
    who = f"{c.name} ({c.company})" if c.company else c.name
    for what in whats:
        log_event(db, what, f"{_WORDS[what]} {who}", PEOPLE, agent=agent, company=c.company, lead_id=c.id,
                  link=c.linkedin_url)
    return whats


def days(db, n: int = 14, lane: Optional[str] = None) -> list:
    """[{date, counts: {what: n}, events: [...]}] for the last `n` local days that have events, newest first."""
    since = day_start(local_today() - timedelta(days=max(1, min(n, MAX_DAYS)) - 1))
    rows = (db.query(ActivityLog).filter(ActivityLog.type == TYPE, ActivityLog.created_at >= since)
            .order_by(ActivityLog.created_at.desc()).all())
    out: dict = {}
    for r in rows:
        d = r.details or {}
        if lane and d.get("lane") != lane:
            continue
        at = r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=timezone.utc)
        day = at.astimezone(APP_TZ).date().isoformat()
        entry = out.setdefault(day, {"date": day, "counts": {}, "events": []})
        what = d.get("what") or "other"
        entry["counts"][what] = entry["counts"].get(what, 0) + 1
        entry["events"].append({"at": at.isoformat(), "what": what, "text": r.message, "lane": d.get("lane"),
                                **{k: d.get(k) for k in ("agent", "lead_id", "ask_id", "post_id", "thread_id", "link")}})
    return list(out.values())
