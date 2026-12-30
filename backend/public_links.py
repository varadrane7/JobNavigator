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
    """The job's tailored copy (newest) if it has one, else the base résumé of its lane. An AI rewrite
    counts only once its review was applied in the editor: nobody has read it before that."""
    from backend.curator import plan
    copies = (db.query(Resume).filter(Resume.job_id == job.id, Resume.is_base.isnot(True))
              .order_by(Resume.created_at.desc()))
    for copy in copies:
        data = copy.json_data or {}
        if data.get("_tailor_mode") != "rewrite" or data.get("_tailor_reviewed"):
            return copy
    return base_for_lane(db, plan.lane(job))


def base_for_lane(db, lane: str) -> Resume:
    """The base résumé whose name says the lane (curator/plan.py), else the oldest base."""
    from backend.curator import plan
    name = plan.base_resumes_by_lane(db).get(lane)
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
    out["sent_to"] = [{**s, "sent_at": s["sent_at"].isoformat() if s.get("sent_at") else None}
                      for s in sent_to(db, link)]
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


# ── The open notice ──────────────────────────────────────────────────────────
# Who opened can't be known, so the notice carries what can be inferred: the link's job and résumé, the
# visitor's device, Cloudflare's location headers and the network (reverse DNS + RDAP org) of the IP. The raw
# IP is never stored: it is passed in from the request (`visitor_info`) and only used for the lookups.

CF_HEADERS = ("cf-ipcity", "cf-region", "cf-ipcountry", "cf-timezone")
DNS_TIMEOUT = 2.0
RDAP_TIMEOUT = 3.0
RDAP_URL = "https://rdap.org/ip/"

# Cloud, hosting and VPN networks: an open from one is likely a bot, a scanner or a recruiter tool.
CLOUD_NET = re.compile(
    r"amazon|\baws\b|google cloud|googleusercontent|\bgcp\b|microsoft|azure|digitalocean|\bovh|hetzner"
    r"|cloudflare|\bm247\b|datacamp|linode|akamai|vultr|choopa|contabo|leaseweb|scaleway|oracle cloud"
    r"|alibaba|tencent|hostinger|hostwinds|colocrossing|psychz|quadranet|packethub|tzulo|cdn77"
    r"|nordvpn|expressvpn|mullvad|surfshark|proton ?vpn|private internet access|\bvpn\b|hosting|datacenter"
    r"|data center|\bvps\b|server", re.I)

_DEVICE = {"desktop": "desktop", "mobile": "mobile", "tablet": "tablet"}
_BROWSER = {"chrome": "Chrome", "firefox": "Firefox", "safari": "Safari", "edge": "Edge"}
_OS = {"windows": "Windows", "macos": "macOS", "ios": "iOS", "android": "Android", "linux": "Linux"}


def visitor_info(request) -> dict:
    """What the notice may use from the request: the IP and Cloudflare's location headers (not stored)."""
    info = {"ip": client_ip(request)}
    for h in CF_HEADERS:
        v = (request.headers.get(h) or "").strip()
        if v:
            info[h] = v
    return info


def _lookup_ip(ip) -> Optional[str]:
    """The IP when it is a public address worth looking up; None otherwise."""
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return None
    return str(addr) if addr.is_global else None


async def reverse_dns(ip) -> Optional[str]:
    """The IP's PTR host name, or None (DNS_TIMEOUT). Never raises."""
    import asyncio
    import socket
    ip = _lookup_ip(ip)
    if not ip:
        return None
    try:
        host = (await asyncio.wait_for(asyncio.to_thread(socket.gethostbyaddr, ip), DNS_TIMEOUT))[0]
        return host.rstrip(".") or None
    except Exception:
        return None


def _vcard_fn(entity) -> Optional[str]:
    try:
        for item in (entity.get("vcardArray") or [None, []])[1]:
            if item and item[0] == "fn" and str(item[3]).strip():
                return str(item[3]).strip()
    except Exception:
        pass
    return None


def rdap_org(data) -> Optional[str]:
    """The organization holding an IP network from an RDAP answer: the registrant's name (or the first named
    entity that is not an abuse/tech/noc contact), else the network's name."""
    if not isinstance(data, dict):
        return None
    contacts = {"abuse", "technical", "noc", "administrative"}
    entities, stack = [], list(data.get("entities") or [])
    while stack:
        e = stack.pop(0)
        if isinstance(e, dict):
            entities.append(e)
            stack.extend(e.get("entities") or [])
    for role in ("registrant", None):
        for e in entities:
            roles = set(e.get("roles") or [])
            if (role in roles) if role else not (roles & contacts):
                name = _vcard_fn(e)
                if name:
                    return name
    name = str(data.get("name") or "").strip()
    return name or None


async def rdap_lookup(ip) -> Optional[str]:
    """The org name of the IP's network from rdap.org (RDAP_TIMEOUT), or None. Never raises."""
    ip = _lookup_ip(ip)
    if not ip:
        return None
    try:
        import httpx
        async with httpx.AsyncClient(timeout=RDAP_TIMEOUT, follow_redirects=True) as client:
            r = await client.get(RDAP_URL + ip, headers={"Accept": "application/rdap+json, application/json"})
        if r.status_code != 200:
            return None
        return rdap_org(r.json())
    except Exception:
        return None


async def network_of(ip) -> dict:
    """{"org", "host", "cloud"} for the IP (both lookups at once, each best-effort)."""
    import asyncio
    host, org = await asyncio.gather(reverse_dns(ip), rdap_lookup(ip))
    cloud = bool(CLOUD_NET.search(" ".join(x for x in (org, host) if x)))
    return {"org": org, "host": host, "cloud": cloud}


def _place(info: dict) -> Optional[str]:
    country = (info.get("cf-ipcountry") or "").strip()
    country = {"XX": "", "T1": "Tor"}.get(country.upper(), country)
    parts = [p for p in (info.get("cf-ipcity"), info.get("cf-region"), country) if p]
    seen = []
    for p in parts:                                  # "Singapore, Singapore, SG" reads as "Singapore, SG"
        if p not in seen:
            seen.append(p)
    place = ", ".join(seen)
    tz = (info.get("cf-timezone") or "").strip()
    if place and tz:
        return f"{place} ({tz})"
    return place or (tz or None)


def _counts(db, link: TracerLink) -> tuple:
    """(distinct human visitors, human opens) of the link."""
    from sqlalchemy import func
    visitors, opens = (db.query(func.count(func.distinct(TracerClickEvent.ip_hash)), func.count(TracerClickEvent.id))
                       .filter(TracerClickEvent.tracer_link_id == link.id, human()).one())
    return visitors or 0, opens or 0


ET = "America/New_York"
SENT_LIMIT = 20


def _et(dt):
    from zoneinfo import ZoneInfo
    return _utc(dt).astimezone(ZoneInfo(ET))


def _clock(dt) -> str:
    return _et(dt).strftime("%I:%M %p").lstrip("0")


def _day_clock(dt) -> str:
    d = _et(dt)
    return f"{d.strftime('%b')} {d.day}, {_clock(dt)}"


def sent_to(db, link: TracerLink, before: Optional[datetime] = None) -> list:
    """Who the app emailed this link to: done send_email asks ("Sent: ..." result) whose draft holds /r/<token>,
    sent before `before` (default now), newest first, one entry per recipient address (its latest send):
    [{to, name, company, subject, sent_at (datetime)}]. name/company come from the lead the address belongs to
    (the ask's own lead first), else None. Account-scoped like every query. Never raises."""
    try:
        from sqlalchemy import String, cast, func
        from backend.models.db import ActionItem, Contact
        if not link.token:
            return []
        before = _utc(before) or datetime.now(timezone.utc)
        needle = (PATH + link.token).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        items = (db.query(ActionItem)
                 .filter(ActionItem.kind == "send_email", ActionItem.status == "done",
                         ActionItem.result.like("Sent:%"), ActionItem.done_at.isnot(None),
                         ActionItem.done_at <= before,
                         cast(ActionItem.draft, String).like(f"%{needle}%", escape="\\"))
                 .order_by(ActionItem.done_at.desc()).limit(SENT_LIMIT).all())
        out, seen = [], set()
        for item in items:
            draft = item.draft if isinstance(item.draft, dict) else {}
            if link.token not in _TOKEN_IN_TEXT.findall(f"{draft.get('subject') or ''} {draft.get('body') or ''}"):
                continue                                 # the LIKE matched a longer token or another field
            to = draft.get("to") or []
            to = [to] if isinstance(to, str) else list(to)
            own = db.get(Contact, item.lead_id) if item.lead_id else None
            for addr in to:
                addr = str(addr).strip()
                key = addr.lower()
                if not addr or key in seen:
                    continue
                seen.add(key)
                lead = own if own is not None and (own.email or "").strip().lower() == key else None
                if lead is None:
                    lead = (db.query(Contact).filter(func.lower(Contact.email) == key)
                            .order_by(Contact.last_action_at.desc().nullslast()).first())
                if lead is None and own is not None and len(to) == 1 and not (own.email or "").strip():
                    lead = own                           # the ask's lead, its address only known on the draft
                out.append({"to": addr, "name": lead.name if lead is not None else None,
                            "company": lead.company if lead is not None else None,
                            "subject": draft.get("subject"), "sent_at": _utc(item.done_at)})
        return out
    except Exception as e:
        logger.warning(f"resume-link sent-to lookup failed: {type(e).__name__}: {e}")
        return []


def sent_line(sent: list, now: Optional[datetime] = None) -> Optional[str]:
    """The notice's "📨 Sent to ..." line (HTML, escaped) for sent_to's list, or None when nobody was sent it."""
    import html
    esc = lambda v: html.escape(str(v))
    if not sent:
        return None

    def who(s):
        if s.get("name"):
            return esc(s["name"]) + (f" ({esc(s['company'])})" if s.get("company") else "")
        return esc(s["to"])

    def when(s):
        same_day = now is not None and _et(s["sent_at"]).date() == _et(now).date()
        return _clock(s["sent_at"]) if same_day else _day_clock(s["sent_at"])

    first = sent[0]
    subject = f' — "{esc(first["subject"])}"' if first.get("subject") else ""
    if len(sent) == 1:
        return f"📨 Sent to {who(first)} at {when(first)}{subject}"
    rows = [f"   • {who(s)} · {_day_clock(s['sent_at'])}" for s in sent[:3]]
    return f"📨 Sent to {len(sent)} people; most recent: {who(first)} at {when(first)}{subject}\n" + "\n".join(rows)


def open_line(db, link: TracerLink, event: Optional[TracerClickEvent] = None, info: Optional[dict] = None,
              network: Optional[dict] = None) -> str:
    """The notice: the headline, then one line each for the job, network, place, device and visitor count
    (lines without data are left out). HTML; everything escaped."""
    import html
    esc = lambda v: html.escape(str(v))
    resume = db.get(Resume, link.resume_id) if link.resume_id else None
    lane = lane_of(resume) if resume else "résumé"
    what = link.source_label or "general"
    lines = [f"📄 Your {esc(lane)} resume was opened (link for {esc(what)})"]
    try:
        job = db.get(Job, link.job_id) if link.job_id else None
        if job is not None and (job.title or job.company):
            lines.append("💼 " + " @ ".join(esc(x) for x in (job.title, job.company) if x))
        if resume is not None and resume.name and resume.name != lane:
            lines.append(f"📝 Résumé: {esc(resume.name)}")
        net = network or {}
        if net.get("org") or net.get("host"):
            text = esc(net["org"]) if net.get("org") else ""
            if net.get("host"):
                text += (" " if text else "") + f"(host: {esc(net['host'])})"
            if net.get("cloud"):
                text += " (cloud/VPN — maybe a bot or recruiter tool)"
            lines.append(f"🌐 Network: {text}")
        place = _place(info or {})
        if place:
            lines.append(f"📍 {esc(place)}")
        if event is not None:
            device = [_DEVICE.get(event.device_type or ""), _BROWSER.get(event.ua_family or ""),
                      _OS.get(event.os_family or "")]
            device = [esc(d) for d in device if d]
            if event.referrer_host:
                device.append(f"via {esc(event.referrer_host)}")
            if device:
                icon = "📱" if event.device_type in ("mobile", "tablet") else "💻"
                lines.append(f"{icon} " + " · ".join(device))
        opened = event.clicked_at if event is not None and event.clicked_at else datetime.now(timezone.utc)
        line = sent_line(sent_to(db, link, before=opened), now=opened)
        if line:
            lines.append(line)
        visitors, opens = _counts(db, link)
        if opens:
            lines.append(f"👥 Visitor #{max(visitors, 1)} · {opens} open{'s' if opens != 1 else ''} total")
    except Exception as e:
        logger.warning(f"resume-open notice details failed: {e}")
    return "\n".join(lines)


def mark_notified(db, link: TracerLink) -> None:
    """Stamp notified_at now (in the request, so a second open right after is debounced). Commits."""
    link.notified_at = datetime.now(timezone.utc)
    db.commit()


async def notify_open(db, link: TracerLink, event: Optional[TracerClickEvent] = None,
                      info: Optional[dict] = None, stamp: bool = True) -> bool:
    """The Telegram notice for a first open (open_line, with the network looked up from info["ip"]); stamps
    notified_at unless `stamp` is False (already stamped). Never raises."""
    try:
        from backend.notifier import telegram as tg
        if stamp:
            mark_notified(db, link)
        chat_id, token = tg.resolve_target()
        if not chat_id:
            return False
        network = await network_of((info or {}).get("ip"))
        text = open_line(db, link, event, info, network)
        return bool(await tg._send_message(chat_id, text, **tg._bot(token)))
    except Exception as e:
        logger.warning(f"resume-open notice failed: {e}")
        return False


async def notify_open_later(link_id, account_id, event_id, info: Optional[dict] = None) -> bool:
    """notify_open as a background task after the PDF went out: its own session, as the link's account.
    notified_at was stamped by the request (mark_notified). Never raises."""
    from backend.accounts.context import use_account
    from backend.models.db import SessionLocal
    try:
        db = SessionLocal()
    except Exception as e:
        logger.warning(f"resume-open notice failed: {e}")
        return False
    try:
        with use_account(account_id):
            link = db.get(TracerLink, link_id)
            if link is None:
                return False
            event = db.get(TracerClickEvent, event_id) if event_id is not None else None
            return await notify_open(db, link, event, info, stamp=False)
    except Exception as e:
        logger.warning(f"resume-open notice failed: {e}")
        return False
    finally:
        db.close()
