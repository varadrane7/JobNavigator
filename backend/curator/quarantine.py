"""Quarantined profiles: consultancies and résumé-marketing services kept out of the outreach.

A flagged person is one row per LinkedIn slug. "suspect" is a note to verify the profile and blocks nothing;
"quarantined" (needs a reason and evidence) blocks the person in add_lead, add_hiring_post and draft_email
(`block_of`), and setting it skips their leads and posts and closes the open asks about them. "cleared" lifts the
block and restores nothing.
"""
import re
from typing import Optional
from urllib.parse import quote, unquote

from sqlalchemy import func, or_

from backend.models.db import ActionItem, Contact, HiringPost, QuarantinedProfile, utcnow

SUSPECT, QUARANTINED, CLEARED = "suspect", "quarantined", "cleared"
STATES = (SUSPECT, QUARANTINED, CLEARED)
RELATIONS = ("liked", "shared", "commented", "coworker")
MAX_TEXT = 4000
_IN_RE = re.compile(r"/in/([^/?#\s]+)", re.I)
_SLUG_RE = re.compile(r"[^/?#\s:@]+")


class QuarantineError(ValueError):
    """What was wrong with the request, in words for the caller."""


def slug_of(ref) -> Optional[str]:
    """The lowercase /in/<slug> of a profile URL, or of a bare slug; None for anything else."""
    text = str(ref or "").strip()
    m = _IN_RE.search(text)
    if m:
        return unquote(m.group(1)).lower()
    return unquote(text).lower() if _SLUG_RE.fullmatch(text) else None


def find(db, ref) -> Optional[QuarantinedProfile]:
    slug = slug_of(ref)
    return db.query(QuarantinedProfile).filter(QuarantinedProfile.slug == slug).first() if slug else None


def block_of(db, urls=(), emails=()) -> Optional[QuarantinedProfile]:
    """The quarantined profile among these profile URLs, or behind a lead that has one of these emails."""
    slugs = {slug_of(u) for u in urls if u and "/in/" in str(u).lower()}
    wanted = [str(e).strip().lower() for e in emails if e]
    if wanted:
        for (url,) in db.query(Contact.linkedin_url).filter(func.lower(Contact.email).in_(wanted)).all():
            slugs.add(slug_of(url))
    slugs.discard(None)
    if not slugs:
        return None
    return (db.query(QuarantinedProfile).filter(QuarantinedProfile.slug.in_(slugs),
                                                QuarantinedProfile.state == QUARANTINED).first())


def refusal(q: QuarantinedProfile) -> str:
    return f"{q.name or q.slug} is quarantined: {q.reason or 'no reason stored'}"


def suspicion(db, url) -> Optional[str]:
    """Why this profile should be verified first, when it is a suspect."""
    q = find(db, url) if url else None
    return (q.reason or "flagged as a suspect") if q is not None and q.state == SUSPECT else None


def _clean(value, what: str, limit: int = 500) -> Optional[str]:
    text = str(value).strip() if value is not None else ""
    if len(text) > limit:
        raise QuarantineError(f"{what} is longer than {limit} characters")
    return text or None


def _by_slug(db, model, column, slug: str) -> list:
    """Rows of `model` whose profile URL has this slug, however it was percent-encoded."""
    rows = db.query(model).filter(or_(func.lower(column).contains(slug, autoescape=True),
                                      func.lower(column).contains(quote(slug).lower(), autoescape=True))).all()
    return [r for r in rows if slug_of(getattr(r, column.key)) == slug]


def _block(db, q: QuarantinedProfile) -> None:
    """The effects of quarantining: leads and posts skipped, every open ask about them closed."""
    from backend.curator import actions, followups
    leads = _by_slug(db, Contact, Contact.linkedin_url, q.slug)
    posts = _by_slug(db, HiringPost, HiringPost.author_url, q.slug)
    for c in leads:
        if c.status != "skip":
            c.status = "skip"
            c.last_action_at = utcnow()
            followups.on_status_change(c, "skip", sched=followups.schedule(db))
        c.next_action_at = None
    for p in posts:
        p.status = "skipped"
    about = [ActionItem.lead_id.in_([c.id for c in leads])] if leads else []
    about += [ActionItem.hiring_post_id.in_([p.id for p in posts])] if posts else []
    if not about:
        return
    open_asks = db.query(ActionItem).filter(ActionItem.status != "done")
    asks = {item.id: item for item in open_asks.filter(or_(*about)).all()}
    # an email draft to them counts too when it names neither the lead nor the post
    emails = {e.lower() for e in [c.email for c in leads] + [p.email for p in posts] if e}
    for item in open_asks.filter(ActionItem.kind == "send_email").all() if emails else ():
        if emails & {a.lower() for a in (item.draft or {}).get("to") or []}:
            asks[item.id] = item
    for item in asks.values():
        item.status, item.done_at, item.snoozed_until = "done", utcnow(), None
        item.result = f"quarantined: {q.reason}"[:actions.MAX_TEXT]
        actions.note_resolved(db, item)


def set_profile(db, data: dict) -> QuarantinedProfile:
    """Flag, quarantine or clear the profile in `data` (linkedin_url required; name, company, headline, state,
    reason, evidence, related_to, relation, agent). Without a state a new profile is a suspect and a known one
    keeps its state; "suspect" does not lift a quarantine, only "cleared" does. Does not commit."""
    from backend.curator import history
    url = str(data.get("linkedin_url") or "").strip()
    slug = slug_of(url)
    if not slug:
        raise QuarantineError("linkedin_url must be a profile link like https://www.linkedin.com/in/<name>")
    q = db.query(QuarantinedProfile).filter(QuarantinedProfile.slug == slug).first()
    state = str(data.get("state") or "").strip() or (q.state if q is not None else SUSPECT)
    if state not in STATES:
        raise QuarantineError("state must be one of " + ", ".join(STATES))
    relation = _clean(data.get("relation"), "relation")
    if relation is not None and relation not in RELATIONS:
        raise QuarantineError("relation must be one of " + ", ".join(RELATIONS))
    fields = {"name": _clean(data.get("name"), "name"), "company": _clean(data.get("company"), "company"),
              "headline": _clean(data.get("headline"), "headline"),
              "reason": _clean(data.get("reason"), "reason", MAX_TEXT),
              "evidence": _clean(data.get("evidence"), "evidence", MAX_TEXT),
              "related_to": slug_of(data.get("related_to")), "relation": relation}
    before = q.state if q is not None else None
    if state == SUSPECT and before == QUARANTINED:
        state = QUARANTINED
    if state == QUARANTINED and not all(fields[k] or (getattr(q, k) if q is not None else None)
                                        for k in ("reason", "evidence")):
        raise QuarantineError("quarantined needs a reason and evidence; without both, only suspect is allowed")
    if q is None:
        q = QuarantinedProfile(slug=slug, linkedin_url=url if "/in/" in url.lower()
                               else f"https://www.linkedin.com/in/{quote(slug)}")
        db.add(q)
    for key, value in fields.items():
        if value is not None:
            setattr(q, key, value)
    agent = (_clean(data.get("agent"), "agent") or "")[:40] or None
    q.agent = agent or q.agent
    q.state = state
    if state != before:
        if state != SUSPECT:
            q.checked_at = utcnow()
        history.log_event(db, state, f"{q.name or q.slug}: {state}" + (f", {q.reason}" if q.reason else ""),
                          history.PEOPLE, agent=agent, company=q.company, link=q.linkedin_url)
    if state == QUARANTINED:
        _block(db, q)
    db.flush()
    return q


def decide(db, q: QuarantinedProfile, state: str, reason: Optional[str] = None) -> QuarantinedProfile:
    """The user's own decision on a flagged profile (the dashboard): his reason stands in for evidence when the
    row has none. Does not commit."""
    if state not in (QUARANTINED, CLEARED):
        raise QuarantineError("state must be cleared or quarantined")
    data = {"linkedin_url": q.slug, "state": state, "reason": reason}
    if state == QUARANTINED and not q.evidence:
        data["evidence"] = reason
    return set_profile(db, data)


def profiles(db, state: Optional[str] = None, slug: Optional[str] = None):
    """The query of flagged profiles, newest first."""
    query = db.query(QuarantinedProfile)
    if state:
        wanted = [s.strip() for s in str(state).split(",") if s.strip()]
        if [s for s in wanted if s not in STATES]:
            raise QuarantineError("state must be one of " + ", ".join(STATES))
        query = query.filter(QuarantinedProfile.state.in_(wanted))
    if slug:
        query = query.filter(QuarantinedProfile.slug == (slug_of(slug) or ""))
    return query.order_by(QuarantinedProfile.created_at.desc(), QuarantinedProfile.id)


def row(q: QuarantinedProfile) -> dict:
    iso = lambda d: d.isoformat() if d else None
    return {"id": str(q.id), "slug": q.slug, "linkedin_url": q.linkedin_url, "name": q.name, "company": q.company,
            "headline": q.headline, "state": q.state, "reason": q.reason, "evidence": q.evidence,
            "related_to": q.related_to, "relation": q.relation, "agent": q.agent, "created_at": iso(q.created_at),
            "checked_at": iso(q.checked_at)}
