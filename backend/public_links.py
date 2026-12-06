"""Public résumé links: https://<host>/r/<token> serves a résumé's PDF with no sign-in.

A link is a TracerLink row with kind "public_pdf" (the table the /cv/{token} contact redirects use), so the
token namespace, the click log (TracerClickEvent) and the per-résumé tracer stats are shared. The token is
10 random URL-safe characters (secrets, 56 bits); revoking sets is_active false and the URL answers 404.

One link per (résumé, job): `for_resume` makes or returns the link of a résumé, optionally for a job or a
purpose ("LinkedIn featured", a company); `for_job` picks the job's tailored copy if there is one, else the
base résumé of the job's lane (curator/plan.py). The first open by a new visitor (an IP /24 not seen on this
link before, not a bot, not the owner) sends one Telegram line, at most one per link per NOTIFY_DEBOUNCE.

Who opened (`classify`): a bot is a crawler or link-preview user agent (BOT_UA), no user agent, a HEAD request,
or any open within PREVIEW_WINDOW of the link being made or of its URL going out in a Telegram message or an
email the app sent (`note_sent`). The owner is the signed-in browser or a request from one of Varad's networks:
`tracer_owner_ips` (manual) plus `tracer_owner_ips_learned` (every network the owner signs in from, refreshed
at most once per network per day, dropped after LEARN_TTL). IPv4 matches exactly, IPv6 by its /64. Bot and
owner opens are logged but never notify and never count as opens (`human()`).
"""
import ipaddress
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_

from backend.models.db import Job, Resume, TracerClickEvent, TracerLink

logger = logging.getLogger("jobnavigator.public_links")

KIND = "public_pdf"
PATH = "/r/"
TOKEN_BYTES = 7                      # 10 characters: the width of tracer_links.token
NOTIFY_DEBOUNCE = timedelta(minutes=30)
DEFAULT_BASE = "https://jobs.varadrane.com"
PREVIEW_WINDOW = timedelta(seconds=90)
OWNER_IPS_KEY = "tracer_owner_ips"
LEARNED_KEY = "tracer_owner_ips_learned"
LEARN_TTL = timedelta(days=30)

# Crawlers, link unfurlers (chat apps, social sites), AI fetchers and HTTP libraries.
BOT_UA = re.compile(
    r"\b(bot|crawler|spider|preview|scanner|headless|curl|wget|"
    r"slackbot|discordbot|facebookexternalhit|whatsapp|"
    r"skypeuripreview|linkedinbot|googleimageproxy|telegrambot)\b"
    r"|twitterbot|applebot|iframely|embedly|vkshare|redditbot|pinterest|google-pagerenderer"
    r"|chatgpt|gptbot|oai-searchbot|claudebot|claude-user|anthropic|perplexity"
    r"|python-requests|httpx|aiohttp|go-http-client|node-fetch|axios|okhttp|java/|libwww"
    r"|bingpreview|mediapartners", re.I)


class LinkError(ValueError):
    """What was wrong with the request, in words for the caller."""


def base_url(db) -> str:
    from backend.accounts.settings import get_setting
    base = (get_setting(db, "tracer_links_base_url", "") or "").strip()
    if not base:
        base = (os.environ.get("OIDC_PUBLIC_URL") or os.environ.get("GMAIL_PUBLIC_URL") or DEFAULT_BASE).strip()
    return base.rstrip("/")


def url_of(db, link: TracerLink) -> str:
    return f"{base_url(db)}{PATH}{link.token}"


def lane_of(resume: Resume) -> str:
    """The base résumé's name: "Full-stack & AI" for a base and for "Full-stack & AI → Stripe"."""
    return (resume.name or "résumé").split(" → ")[0].strip() or "résumé"


def _any_account(db):
    return db.query(TracerLink).execution_options(jn_unscoped=True)


def _new_token(db) -> str:
    for _ in range(50):
        token = secrets.token_urlsafe(TOKEN_BYTES)
        if _any_account(db).filter(TracerLink.token == token).first() is None:
            return token
    raise LinkError("could not find a free token")


def find_resume(db, ref) -> Resume:
    """A résumé of the current account by id or exact name (case-insensitive)."""
    import uuid
    ref = str(ref or "").strip()
    if not ref:
        raise LinkError("give a résumé id or name")
    try:
        rid = uuid.UUID(ref)
    except ValueError:
        rid = None
    q = db.query(Resume)
    r = q.filter(Resume.id == rid).first() if rid else None
    if r is None:
        from sqlalchemy import func
        r = q.filter(func.lower(Resume.name) == ref.lower()).order_by(Resume.is_base.desc()).first()
    if r is None:
        raise LinkError(f"no such résumé: {ref}")
    return r


def resume_for_job(db, job: Job) -> Resume:
    """The job's tailored copy (newest) if it has one, else the base résumé of its lane."""
    from backend.curator import plan
    copy = (db.query(Resume).filter(Resume.job_id == job.id, Resume.is_base.isnot(True))
            .order_by(Resume.created_at.desc()).first())
    if copy is not None:
        return copy
    name = plan.base_resumes_by_lane(db).get(plan.lane(job))
    base = db.query(Resume).filter(Resume.is_base.is_(True), Resume.name == name).first() if name else None
    if base is None:
        base = db.query(Resume).filter(Resume.is_base.is_(True)).order_by(Resume.created_at).first()
    if base is None:
        raise LinkError("there is no base résumé to link")
    return base


def for_resume(db, resume: Resume, job: Optional[Job] = None, purpose: Optional[str] = None) -> tuple:
    """(link, created): the active public link of `resume` for `job` (None: the résumé's own link), made when
    missing. Commits a new link."""
    q = db.query(TracerLink).filter(TracerLink.kind == KIND, TracerLink.resume_id == resume.id,
                                    TracerLink.is_active.is_(True))
    q = q.filter(TracerLink.job_id == job.id) if job is not None else q.filter(TracerLink.job_id.is_(None))
    link = q.order_by(TracerLink.created_at).first()
    if link is not None:
        return link, False
    label = (purpose or (job.company if job is not None else None) or "general").strip()[:200]
    link = TracerLink(token=_new_token(db), resume_id=resume.id, kind=KIND, job_id=job.id if job else None,
                      source_label=label, destination_url="")
    link.destination_url = url_of(db, link)          # /cv/{token} for this token lands on the PDF too
    db.add(link)
    db.commit()
    return link, True


def for_job(db, job: Job, purpose: Optional[str] = None) -> tuple:
    """(link, created) for the résumé a job should get (resume_for_job)."""
    resume = resume_for_job(db, job)
    return for_resume(db, resume, job=job, purpose=purpose)


def describe(db, link: TracerLink, created: Optional[bool] = None) -> dict:
    from sqlalchemy import func
    resume = db.get(Resume, link.resume_id) if link.resume_id else None
    opens = (db.query(func.count(TracerClickEvent.id))
             .filter(TracerClickEvent.tracer_link_id == link.id, human()).scalar())
    last = (db.query(func.max(TracerClickEvent.clicked_at))
            .filter(TracerClickEvent.tracer_link_id == link.id, human()).scalar())
    out = {"url": url_of(db, link), "token": link.token, "active": bool(link.is_active),
           "resume_id": str(link.resume_id) if link.resume_id else None,
           "resume": resume.name if resume else None, "kind": ("tailored" if resume is not None and not resume.is_base
                                                               else "base"),
           "for": link.source_label, "job_id": str(link.job_id) if link.job_id else None,
           "opens": opens or 0, "last_opened": last.isoformat() if last else None,
           "created": link.created_at.isoformat() if link.created_at else None}
    if created is not None:
        out["created_now"] = created
    return out


def list_links(db, active_only: bool = True) -> list:
    q = db.query(TracerLink).filter(TracerLink.kind == KIND)
    if active_only:
        q = q.filter(TracerLink.is_active.is_(True))
    return [describe(db, l) for l in q.order_by(TracerLink.created_at.desc()).all()]


def revoke(db, token: str) -> TracerLink:
    link = db.query(TracerLink).filter(TracerLink.kind == KIND, TracerLink.token == str(token or "")).first()
    if link is None:
        raise LinkError("no such link")
    link.is_active = False
    db.commit()
    return link


# ── Who opened ───────────────────────────────────────────────────────────────

def human():
    """The filter for opens that count: not a bot or preview, not the owner."""
    return and_(TracerClickEvent.is_likely_bot.is_(False), TracerClickEvent.is_owner.isnot(True))


def client_ip(request) -> Optional[str]:
    """The visitor's address: Cloudflare's header, else the first forwarded address, else the peer."""
    ip = (request.headers.get("cf-connecting-ip") or "").strip() or \
         (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or \
         (request.client.host if request.client else None)
    return ip or None


def is_bot_request(request) -> bool:
    """A crawler or preview user agent, no user agent at all, or a HEAD request."""
    if (request.method or "").upper() == "HEAD":
        return True
    ua = (request.headers.get("user-agent") or "").strip()
    return not ua or bool(BOT_UA.search(ua))


def _network(value):
    """An ip_network for an IP or CIDR (an IPv6 address or longer prefix widens to its /64); None if invalid."""
    try:
        net = ipaddress.ip_network(str(value).strip(), strict=False)
    except ValueError:
        return None
    if net.version == 6 and net.prefixlen > 64:
        net = net.supernet(new_prefix=64)
    return net


def learn_key(ip) -> Optional[str]:
    """How a learned network is stored: the IPv4 address, or the IPv6 /64; None for a private or invalid one."""
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return None
    if not addr.is_global:
        return None
    return str(addr) if addr.version == 4 else str(_network(addr))


def _json(raw, default):
    try:
        value = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def manual_owner_ips(db) -> list:
    from backend.accounts.settings import get_install_setting
    raw = get_install_setting(db, OWNER_IPS_KEY, "[]")
    value = _json(raw, [])
    if not value and (raw or "").strip() not in ("", "[]"):     # a hand-typed "1.2.3.4, 5.6.7.8" works too
        value = [v for v in re.split(r"[\s,\[\]\"']+", raw or "") if v]
    return [str(v).strip() for v in value if str(v).strip()]


def learned_owner_ips(db) -> dict:
    from backend.accounts.settings import get_install_setting
    return _json(get_install_setting(db, LEARNED_KEY, "{}"), {})


def owner_networks(db) -> list:
    nets = [_network(v) for v in manual_owner_ips(db) + list(learned_owner_ips(db))]
    return [n for n in nets if n is not None]


def is_owner_ip(db, ip) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return False
    return any(addr.version == n.version and addr in n for n in owner_networks(db))


_learned_on: dict = {}               # learn key → the day it was last written (in memory: one write a day)


def should_learn(ip, now: Optional[datetime] = None) -> Optional[str]:
    """The learn key when this owner request's network has not been written today; None otherwise. Cheap."""
    key = learn_key(ip)
    if key is None:
        return None
    today = (now or datetime.now(timezone.utc)).date()
    return None if _learned_on.get(key) == today else key


def learn_owner_ip(db, ip, now: Optional[datetime] = None) -> bool:
    """Record the owner's network (last seen now) and drop ones not seen for LEARN_TTL. Commits; never raises."""
    from backend.accounts.settings import put_setting
    now = now or datetime.now(timezone.utc)
    key = should_learn(ip, now)
    if key is None:
        return False
    try:
        learned = learned_owner_ips(db)
        learned[key] = now.isoformat()
        cutoff = now - LEARN_TTL
        kept = {}
        for k, seen in learned.items():
            try:
                when = datetime.fromisoformat(seen)
            except (TypeError, ValueError):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when >= cutoff:
                kept[k] = seen
        put_setting(db, LEARNED_KEY, json.dumps(kept), account_id=None)
        db.commit()
        _learned_on[key] = now.date()
        return True
    except Exception as e:
        logger.warning(f"could not learn the owner's network: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return False


_sent_at: dict = {}                  # link token → when the app last sent its URL (Telegram, email)
_TOKEN_IN_TEXT = re.compile(re.escape(PATH) + r"([A-Za-z0-9_-]{10})(?![A-Za-z0-9_-])")


def note_sent(text, now: Optional[datetime] = None) -> None:
    """Remember that the app just sent these public link URLs: an open in the next PREVIEW_WINDOW is a preview."""
    try:
        now = now or datetime.now(timezone.utc)
        for token in _TOKEN_IN_TEXT.findall(str(text or "")):
            _sent_at[token] = now
        if len(_sent_at) > 500:
            for token, when in list(_sent_at.items()):
                if now - when > PREVIEW_WINDOW:
                    _sent_at.pop(token, None)
    except Exception:
        pass


def _utc(dt):
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def is_preview_time(link: TracerLink, now: Optional[datetime] = None) -> bool:
    """Within PREVIEW_WINDOW of the link being made or its URL being sent by the app."""
    now = now or datetime.now(timezone.utc)
    for when in (_utc(link.created_at), _sent_at.get(link.token)):
        if when is not None and timedelta(0) <= now - when <= PREVIEW_WINDOW:
            return True
    return False


def classify(db, link: TracerLink, request, now: Optional[datetime] = None) -> tuple:
    """(is_bot, is_owner) for an open of `link`."""
    is_bot = is_bot_request(request) or is_preview_time(link, now)
    is_owner = bool(request.cookies.get("jn_session"))          # Varad's own browser
    if not is_owner and db is not None:
        try:
            is_owner = is_owner_ip(db, client_ip(request))
        except Exception as e:
            logger.warning(f"owner network check failed: {e}")
    return is_bot, is_owner


# ── Opens ────────────────────────────────────────────────────────────────────

def is_new_visitor(db, link: TracerLink, event: TracerClickEvent) -> bool:
    """No earlier human open of this link from the same network (IP /24 hash)."""
    if event.is_likely_bot or event.is_owner:
        return False
    q = db.query(TracerClickEvent.id).filter(TracerClickEvent.tracer_link_id == link.id,
                                             TracerClickEvent.id != event.id, human())
    q = q.filter(TracerClickEvent.ip_hash == event.ip_hash) if event.ip_hash else q.filter(
        TracerClickEvent.ip_hash.is_(None))
    return q.first() is None


def should_notify(link: TracerLink, now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    last = link.notified_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return last is None or now - last >= NOTIFY_DEBOUNCE


def open_line(db, link: TracerLink) -> str:
    import html
    resume = db.get(Resume, link.resume_id) if link.resume_id else None
    lane = lane_of(resume) if resume else "résumé"
    what = link.source_label or "general"
    return f"📄 Your {html.escape(lane)} resume was opened (link for {html.escape(what)})"


async def notify_open(db, link: TracerLink) -> bool:
    """The Telegram line for a first open; stamps notified_at. Never raises."""
    try:
        from backend.notifier import telegram as tg
        link.notified_at = datetime.now(timezone.utc)
        db.commit()
        chat_id, token = tg.resolve_target()
        if not chat_id:
            return False
        return bool(await tg._send_message(chat_id, open_line(db, link), **tg._bot(token)))
    except Exception as e:
        logger.warning(f"resume-open notice failed: {e}")
        return False
