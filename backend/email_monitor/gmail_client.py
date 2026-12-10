"""Gmail API OAuth2 client — polls for recruiter responses.

MT-19: runs per account (scheduler: `gmail_account_ids()`), each with its own refresh token
(`gmail_auth.resolve_token`) and its own processed-id state (`gmail_processed_ids`, an
own_always setting). The three GMAIL_* names below are the install's .env values; the
client id/secret are the OAuth app every account consents through, the refresh token is
the owner's pre-MT-19 fallback."""
import asyncio
import base64
import json
import logging
import re
from datetime import datetime, timezone

import httpx

from backend.config import GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, GMAIL_REFRESH_TOKEN
from backend.models.db import SessionLocal, Application
from backend.accounts.settings import get_setting, set_setting
from backend.email_monitor.response_parser import classify_email

logger = logging.getLogger("jobnavigator.gmail")

GMAIL_API_BASE = "https://www.googleapis.com/gmail/v1"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DEFAULT_LOOKBACK_DAYS = 3
MAX_LOOKBACK_DAYS = 60
MAX_MESSAGES_PER_RUN = 500
LLM_RETRY_LIMIT = 20    # ~10 hours of 30-minute checks before an email the model can't read is given up on


class GmailTokenRefused(RuntimeError):
    """The account has a Gmail token that no longer works: a failed run, not a quiet one."""


def _is_invalid_grant(resp) -> bool:
    try:
        body = resp.json()
    except Exception:
        return "invalid_grant" in (getattr(resp, "text", "") or "")
    return isinstance(body, dict) and body.get("error") == "invalid_grant"


async def _get_access_token() -> str:
    """Exchange the current account's refresh token for an access token (MT-19).

    The token is the account's own (connected in Settings); the owner falls back to
    GMAIL_REFRESH_TOKEN from .env. No token, or a token Google already refused with
    `invalid_grant` → "" without calling Google. A new `invalid_grant` marks the account
    expired (Settings shows Reconnect) and returns ""."""
    from backend.email_monitor import gmail_auth
    db = SessionLocal()
    try:
        token, source = gmail_auth.resolve_token(db)
        if not token:
            logger.warning("No Gmail token for this account, skipping email check")
            return ""
        if gmail_auth.is_expired(db, token):
            logger.info("Gmail token for this account is expired (invalid_grant), reconnect in Settings")
            await _session_down(db, "Google refused the token (invalid_grant)")      # re-alerts at most every 12 h
            return ""
        client_id, client_secret = gmail_auth.client_config()

        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(TOKEN_URL, data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": token,
                "grant_type": "refresh_token",
            })

            if resp.status_code != 200:
                logger.error(f"Gmail token refresh failed: {resp.text}")
                if _is_invalid_grant(resp):
                    gmail_auth.mark_expired(db, token)
                if _is_invalid_grant(resp) or resp.status_code in (400, 401):   # not a Google outage (5xx)
                    await _session_down(db, f"token refresh failed: HTTP {resp.status_code} {resp.text[:120]}")
                return ""

            gmail_auth.clear_status(db, gmail_auth._target(db))
            from backend.notifier import session_alerts
            await session_alerts.report_up(*_session_key(db))
            return resp.json().get("access_token", "")
    finally:
        db.close()



def _session_key(db) -> tuple:
    """(alert service, label): the owner's mailbox is "gmail", a member's "gmail@<account id>"."""
    from backend.accounts.settings import member_account
    member = member_account(db)
    if member is None:
        return "gmail", ""
    from backend.models.db import Account
    acc = db.query(Account).filter(Account.id == member).first()
    return f"gmail@{member}", (acc.name if acc else "")


async def _session_down(db, reason: str) -> None:
    from backend.notifier import session_alerts
    service, label = _session_key(db)
    await session_alerts.report_down(service, reason, label)


def _extract_email_domain(from_header: str) -> str:
    """Extract domain from email From header."""
    if "<" in from_header and ">" in from_header:
        email = from_header.split("<")[1].split(">")[0]
    else:
        email = from_header
    parts = email.split("@")
    return parts[1].lower() if len(parts) > 1 else ""


def _load_processed_ids(db) -> set:
    """Load previously processed Gmail message IDs from settings."""
    raw = get_setting(db, "gmail_processed_ids")
    if raw:
        try:
            return set(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            pass
    return set()


def _save_processed_ids(db, processed_ids: set):
    """Save processed Gmail message IDs to settings (keep last 5000: a catch-up reads many)."""
    id_list = list(processed_ids)[-5000:]
    set_setting(db, "gmail_processed_ids", json.dumps(id_list),
                description="Processed Gmail message IDs for dedup (auto-managed)")
    db.commit()


def _load_check_state(db) -> dict:
    """{"last": ISO time of the last check that reached Gmail, "retries": {message id: count}}."""
    try:
        state = json.loads(get_setting(db, "gmail_check_state") or "{}")
    except (json.JSONDecodeError, TypeError):
        state = {}
    return state if isinstance(state, dict) else {}


def _lookback_days(state: dict, now: datetime | None = None) -> int:
    """Far enough back to reach the last check that worked, so an outage loses no mail."""
    try:
        last = datetime.fromisoformat(state["last"])
    except (KeyError, TypeError, ValueError):
        return DEFAULT_LOOKBACK_DAYS
    days = ((now or datetime.now(timezone.utc)) - last).days + 2
    return min(max(DEFAULT_LOOKBACK_DAYS, days), MAX_LOOKBACK_DAYS)


def _raise_if_token_refused() -> None:
    """No access token: quiet when the account never connected Gmail, a failed run when it did."""
    from backend.email_monitor import gmail_auth
    db = SessionLocal()
    try:
        token, _source = gmail_auth.resolve_token(db)
    finally:
        db.close()
    if token:
        raise GmailTokenRefused("Gmail token expired or refused: reconnect Gmail in Settings")


def _build_gmail_query(db, days: int = DEFAULT_LOOKBACK_DAYS) -> str:
    """Build Gmail search query from settings — sender patterns + subject keywords + exclusions."""
    import json as _json

    senders_raw = get_setting(db, "email_gmail_query_senders")
    sender_patterns = []
    if senders_raw:
        try:
            sender_patterns = _json.loads(senders_raw)
        except _json.JSONDecodeError:
            pass
    sender_parts = []
    for s in sender_patterns:
        if s.startswith('@') or '.' in s and '@' not in s:
            sender_parts.append(f'from:{s}' if s.startswith('@') else f'from:@{s}')
        else:
            sender_parts.append(f'from:"{s}"')

    subjects_raw = get_setting(db, "email_gmail_query_subjects")
    subject_terms = []
    if subjects_raw:
        try:
            subject_terms = _json.loads(subjects_raw)
        except _json.JSONDecodeError:
            pass
    subject_parts = [f'subject:"{s}"' for s in subject_terms]

    exclusions_raw = get_setting(db, "email_gmail_query_exclusions")
    exclusion_terms = []
    if exclusions_raw:
        try:
            exclusion_terms = _json.loads(exclusions_raw)
        except _json.JSONDecodeError:
            pass
    exclusion_parts = [f'-subject:"{e}"' for e in exclusion_terms]

    # Combine: newer_than:3d ((from:senders) OR (subject:keywords)) -exclusions
    from_block = " OR ".join(sender_parts)
    subject_block = " OR ".join(subject_parts)

    # `in:anywhere` forces Gmail to search all mail incl. Trash/Spam — the list endpoint's
    # includeSpamTrash flag alone isn't enough to surface auto-archived rejection emails.
    parts = ["in:anywhere", f"newer_than:{days}d"]
    if from_block and subject_block:
        parts.append(f"(({from_block}) OR ({subject_block}))")
    elif from_block:
        parts.append(f"({from_block})")
    elif subject_block:
        parts.append(f"({subject_block})")

    if exclusion_parts:
        parts.append(" ".join(exclusion_parts))

    return " ".join(parts)


def _get_active_apps_for_llm(db) -> list:
    """Build numbered list of active applications for LLM prompt."""
    active_statuses = ["applied", "interview"]
    apps = db.query(Application).filter(Application.status.in_(active_statuses)).all()
    result = []
    for i, app in enumerate(apps, 1):
        job = app.job
        if not job:
            continue
        applied_at = app.applied_at.strftime("%Y-%m-%d") if app.applied_at else "unknown"
        result.append({
            "index": i,
            "id": app.id,
            "company": job.company or "Unknown",
            "title": job.title or "Unknown",
            "status": app.status,
            "applied_at": applied_at,
        })
    return result


def _message_time(msg_data: dict):
    """When Gmail received the message (internalDate, ms), else now."""
    try:
        return datetime.fromtimestamp(int(msg_data.get("internalDate")) / 1000, tz=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _mark_acknowledged(db, matched_app, at=None):
    """The first "application received" email for an application sets acknowledged_at; later ones change nothing."""
    if matched_app.acknowledged_at is None:
        from sqlalchemy import update
        at = at or datetime.now(timezone.utc)
        # a Core UPDATE that names updated_at keeps it as it was: an automatic receipt is not an update
        db.execute(update(Application.__table__).where(Application.__table__.c.id == matched_app.id)
                   .values(acknowledged_at=at, updated_at=Application.__table__.c.updated_at))
        db.commit()
        db.refresh(matched_app)
        logger.info(f"Email: application {matched_app.id} acknowledged")


def _apply_email_to_app(db, matched_app, class_type: str, body: str, subject: str):
    """Apply phrase-classified email result to an application (existing logic extracted)."""
    snippet = body[:200] if body else subject[:200]
    matched_app.last_email_received = datetime.now(timezone.utc)
    matched_app.last_email_snippet = snippet

    from backend.models.db import record_transition, utcnow
    if class_type == "positive":
        # Positive recruiter response on an applied row -> interview.
        if matched_app.status == "applied":
            record_transition(matched_app, "interview", "email")
    elif class_type == "rejection":
        record_transition(matched_app, "rejected", "email")

    matched_app.updated_at = utcnow()
    db.commit()

    logger.info(f"Email classified as '{class_type}' for application {matched_app.id}")


def _apply_llm_result_to_app(db, matched_app, llm_result: dict, body: str, subject: str):
    """Apply LLM classification result to an application."""
    snippet = body[:200] if body else subject[:200]
    matched_app.last_email_received = datetime.now(timezone.utc)
    matched_app.last_email_snippet = snippet

    from backend.models.db import record_transition, utcnow
    new_status = llm_result["status"]

    # Only transition forward, never backward
    status_order = {"applied": 0, "interview": 1, "offer": 2, "rejected": 99}
    current_rank = status_order.get(matched_app.status, -1)
    new_rank = status_order.get(new_status, -1)

    if new_rank > current_rank:
        record_transition(matched_app, new_status, "email")

    matched_app.updated_at = utcnow()
    db.commit()

    logger.info(
        f"Email LLM: '{new_status}' (confidence {llm_result['confidence']}) "
        f"for application {matched_app.id}"
    )


async def check_emails(lookback_days: int | None = None, max_llm_calls: int = 5):
    """Poll Gmail for recruiter responses and update application statuses.

    Reads back to the last check that worked; `lookback_days` overrides that for a catch-up."""
    access_token = await _get_access_token()
    if not access_token:
        _raise_if_token_refused()
        return

    db = SessionLocal()
    try:
        processed_ids = _load_processed_ids(db)
        state = _load_check_state(db)
        retries = state.get("retries") if isinstance(state.get("retries"), dict) else {}
        query = _build_gmail_query(db, lookback_days or _lookback_days(state))

        headers = {"Authorization": f"Bearer {access_token}"}

        async with httpx.AsyncClient(timeout=30) as client:
            messages, page_token = [], None
            while len(messages) < MAX_MESSAGES_PER_RUN:
                params = {"q": query, "maxResults": 100, "includeSpamTrash": True}
                if page_token:
                    params["pageToken"] = page_token
                resp = await client.get(f"{GMAIL_API_BASE}/users/me/messages", params=params, headers=headers)

                if resp.status_code != 200:
                    logger.error(f"Gmail list messages failed: {resp.text}")
                    raise RuntimeError(f"Gmail list messages failed: HTTP {resp.status_code}")

                page = resp.json()
                messages.extend(page.get("messages", []))
                page_token = page.get("nextPageToken")
                if not page_token:
                    break
            logger.info(f"Gmail: found {len(messages)} messages from known domains")

            llm_calls_this_run = 0
            for msg_ref in messages:
                msg_id = msg_ref["id"]

                if msg_id in processed_ids:
                    continue

                msg_resp = await client.get(
                    f"{GMAIL_API_BASE}/users/me/messages/{msg_id}",
                    params={"format": "full"},
                    headers=headers,
                )

                if msg_resp.status_code != 200:
                    continue

                msg_data = msg_resp.json()
                headers_list = msg_data.get("payload", {}).get("headers", [])

                from_header = ""
                subject = ""
                for h in headers_list:
                    if h["name"].lower() == "from":
                        from_header = h["value"]
                    elif h["name"].lower() == "subject":
                        subject = h["value"]

                body = _extract_body(msg_data.get("payload", {}))

                sender_domain = _extract_email_domain(from_header)

                classification = classify_email(subject, body)
                class_type = classification["classification"]

                if class_type == "auto_reply":
                    processed_ids.add(msg_id)
                    continue

                if class_type == "acknowledgement":
                    # "Application received": stamp the application, but it is not a reply (follow-ups stay due)
                    matched_app = _match_email_to_application(db, from_header, subject, body, sender_domain)
                    if matched_app:
                        _mark_acknowledged(db, matched_app, _message_time(msg_data))
                    processed_ids.add(msg_id)
                    continue

                if classification["confidence"] >= 0.8 and class_type in ("positive", "rejection"):
                    matched_app = _match_email_to_application(db, from_header, subject, body, sender_domain)
                    if matched_app:
                        _apply_email_to_app(db, matched_app, class_type, body, subject)
                    processed_ids.add(msg_id)
                    continue

                # Low confidence or ambiguous — try LLM pass 2 (max 5 per run)
                from backend.email_monitor.response_parser import classify_email_llm
                if llm_calls_this_run >= max_llm_calls:
                    logger.info(f"LLM call limit reached ({max_llm_calls}), deferring remaining ambiguous emails to next run")
                    continue
                active_apps = _get_active_apps_for_llm(db)
                llm_result = await classify_email_llm(from_header, subject, body, active_apps)
                llm_calls_this_run += 1
                await asyncio.sleep(2)  # Rate limit between LLM calls

                if llm_result:
                    threshold = int(get_setting(db, "email_llm_confidence_threshold") or 70)

                    if llm_result["confidence"] >= threshold and llm_result["status"] != "no_change":
                        match_idx = llm_result.get("match_index")
                        matched_app = None
                        matched_company = ""
                        if match_idx and 1 <= match_idx <= len(active_apps):
                            app_info = active_apps[match_idx - 1]
                            matched_company = app_info.get("company", "")
                            # A filtered query, not Query.get(): an identity-map hit skips
                            # the account criteria (MT-6).
                            matched_app = db.query(Application).filter(
                                Application.id == app_info["id"]).first()

                        # Guards against the LLM force-matching an email onto the wrong company's
                        # application (e.g. an Amazon email onto a Kpler application).
                        if matched_app and not _email_matches_company(
                            matched_company, from_header, subject, body, sender_domain
                        ):
                            logger.warning(
                                f"Email LLM matched app {matched_app.id} ({matched_company!r}) but "
                                f"sender {sender_domain!r} doesn't correspond — skipping status change"
                            )
                            matched_app = None

                        if matched_app:
                            _apply_llm_result_to_app(db, matched_app, llm_result, body, subject)

                        # Status + confidence only — a summary paraphrasing the recruiter's email
                        # body is not something we want persisted in activity_log.
                        from backend.activity import log_activity
                        log_activity(
                            "email",
                            f"LLM classified email → {llm_result.get('status', '?')} "
                            f"(confidence: {llm_result['confidence']})",
                            db=db,
                        )
                    else:
                        from backend.activity import log_activity
                        log_activity(
                            "email",
                            f"LLM low confidence ({llm_result['confidence']}): status={llm_result.get('status', '?')}",
                            db=db,
                        )

                elif get_setting(db, "email_llm_enabled") == "true":
                    # The model gave no answer (not loaded, rate limited, bad reply): the email
                    # is still unread as far as the tracker goes, so try it again next run.
                    retries[msg_id] = int(retries.get(msg_id) or 0) + 1
                    if retries[msg_id] < LLM_RETRY_LIMIT:
                        continue
                    from backend.activity import log_activity
                    log_activity("email", f"Gave up classifying an email after {LLM_RETRY_LIMIT} tries", db=db)

                retries.pop(msg_id, None)
                processed_ids.add(msg_id)

        _save_processed_ids(db, processed_ids)
        set_setting(db, "gmail_check_state",
                    json.dumps({"last": datetime.now(timezone.utc).isoformat(), "retries": retries}),
                    description="Last Gmail check that worked and emails awaiting the model (auto-managed)")
        db.commit()

        from backend.activity import log_activity
        log_activity("email", f"Email check: {len(messages)} messages found from known domains", db=db)
        db.commit()

    except Exception as e:
        logger.error(f"Email check failed: {e}")
        from backend.activity import log_activity
        log_activity("email", f"Email check failed: {e}")
        raise  # Let tracked_run / caller mark the JobRun as failed
    finally:
        db.close()


def _extract_body(payload: dict) -> str:
    """Extract body from Gmail message payload. Prefers text/plain, falls back to text/html → stripped text."""
    plain = _extract_mime(payload, "text/plain")
    if plain:
        return plain
    html = _extract_mime(payload, "text/html")
    if html:
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "head"]):
                tag.decompose()
            return soup.get_text(separator="\n", strip=True)
        except Exception:
            import re
            return re.sub(r'<[^>]+>', '', html).strip()
    return ""


def _extract_mime(payload: dict, mime_type: str) -> str:
    """Recursively extract content of a specific MIME type from Gmail payload."""
    if payload.get("mimeType") == mime_type:
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")

    for part in payload.get("parts", []):
        if part.get("mimeType") == mime_type:
            data = part.get("body", {}).get("data", "")
            if data:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
        result = _extract_mime(part, mime_type)
        if result:
            return result

    return ""


# Legal/entity suffixes and filler dropped from a company name before matching, so
# "Kpler Technologies Inc." matches on "kpler".
_COMPANY_SUFFIXES = {
    "inc", "llc", "ltd", "limited", "gmbh", "ag", "sa", "plc", "co", "corp", "com",
    "corporation", "company", "technologies", "technology", "group", "holdings",
    "international", "the", "na", "lp", "llp",
}

# Domain labels and mailbox names that say nothing about the employer (ATS hosts,
# mail subdomains, role mailboxes): never matched against a company.
_GENERIC_LABELS = {
    "mail", "email", "e", "careers", "career", "jobs", "job", "hire", "hiring", "recruiting",
    "recruitment", "recruiter", "talent", "apply", "applicant", "notifications", "notification",
    "notify", "noreply", "donotreply", "reply", "no", "us", "eu", "www", "candidates", "candidate",
    "ats", "hr", "people", "team", "info", "hello", "updates", "update", "system", "systems",
    "myworkday", "workday", "workdaymail", "ashbyhq", "greenhouse", "greenhousemail", "lever", "smartrecruiters",
    "icims", "workablemail", "workable", "pinpoint", "gem", "appreview", "services", "global",
    "connectedcareers", "oraclerecruitingcloud", "brassring", "trm", "dayforce", "indeed",
    "com", "io", "co", "ai", "net", "org", "de", "uk", "cloud", "send", "service",
}


def _company_core(company: str) -> list:
    """The words that name the company: the part before any '|', ',' or '(' (so
    "Halian | Managed Services, ..." is "halian"), with entity suffixes dropped."""
    name = re.split(r"[|,(]", (company or "").lower())[0]
    words = re.findall(r"[a-z0-9]+", name)
    core = [w for w in words if w not in _COMPANY_SUFFIXES]
    return core or words


def _company_tokens(company: str) -> list:
    """Identifying tokens for a company name (kept for callers; the matcher uses the whole core)."""
    return [t for t in _company_core(company) if len(t) >= 3] or _company_core(company)


def _sender_labels(from_header: str, sender_domain: str) -> set:
    """Employer-bearing names of the sender: domain labels and the mailbox name
    ("crowdstrike@myworkday.com", "garmin+autoreply@talent.icims.com"), generic ones dropped."""
    m = re.search(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+)", from_header or "")
    local = m.group(1).lower().split("+")[0] if m else ""
    domain = (sender_domain or (m.group(2) if m else "")).lower()
    labels = set(domain.split("."))
    labels.add(local)
    out = set()
    for label in labels:
        slug = re.sub(r"[^a-z0-9]", "", label)
        if len(slug) >= 3 and slug not in _GENERIC_LABELS and label not in _GENERIC_LABELS:
            out.add(slug)
    return out


def _display_text(from_header: str, subject: str) -> str:
    """The From display name (the address itself excluded) plus the subject, as written."""
    display = re.sub(r"<[^>]*>", " ", from_header or "")
    if "@" in display:          # a bare address: no display name
        display = ""
    return f"{display} \n {subject or ''}"


# Capitalised words that may follow a company's name without making it a longer, different
# name ("Zip Hiring Team", "Veeva Systems"); any other one does ("Flow Traders" is not "Flow").
_NAME_TAIL_OK = _GENERIC_LABELS | _COMPANY_SUFFIXES | {
    "acquisition", "application", "applications", "thank", "thanks", "important", "regarding",
    "your", "you", "labs", "software", "health", "media", "sciences", "financial", "data",
    "careers", "hr", "staffing", "inc.", "llc.", "corp.", "ltd.", "i", "a", "we",
}


# Trailing industry words a company is often written without ("Virtu" for "Virtu Financial").
_DROPPABLE_TAIL = {"financial", "ai", "labs", "hq", "software", "systems", "media", "sciences",
                   "capital", "partners", "solutions", "services", "global", "health"}


def _core_variants(company: str) -> list:
    """The core name, and the core without trailing industry words when 4+ letters remain
    and the dropped words are not the whole distinctive part ("Tiny Health" stays whole)."""
    core = _company_core(company)
    out = [core]
    short = list(core)
    while len(short) > 1 and short[-1] in _DROPPABLE_TAIL:
        short.pop()
    if short != core and len("".join(short)) >= 5:
        out.append(short)
    return out


def _names_in_text(core: list, text: str, flags=re.I) -> bool:
    """The core words as consecutive whole words in `text`, not the start of a longer name."""
    phrase = r"(?<![A-Za-z0-9])" + r"[\s\-&.']*".join(re.escape(w) for w in core) + r"(?![A-Za-z0-9])"
    for m in re.finditer(phrase, text, flags):
        nxt = re.match(r"[ \t]+([A-Za-z][\w.&-]*)", text[m.end():])
        if not nxt or not nxt.group(1)[0].isupper() or nxt.group(1).lower() in _NAME_TAIL_OK:
            return True
    return False


def _sender_names_company(company: str, from_header: str, subject: str, sender_domain: str) -> bool:
    """Strong signal: the company's whole core name, as consecutive words, in the From display
    name or subject, or as the sender's domain label / mailbox name. A single shared word
    ("Software", "Health", "Recruiting") is not enough."""
    if not _company_core(company):
        return False
    display = _display_text(from_header, subject)
    labels = _sender_labels(from_header, sender_domain)
    core, *shorter = _core_variants(company)
    if _names_in_text(core, display):
        return True
    # A shortened name ("Virtu" for "Virtu Financial") only counts as the sender's domain or
    # mailbox: in a subject "New York" may be a city, not "New York Technology Partners".
    return any(_label_names(c, labels) for c in [core, *shorter])


def _label_names(core: list, labels: set) -> bool:
    slug = "".join(core)
    if len(slug) < 4:
        return False
    for label in labels:
        if label == slug:
            return True
        if label.startswith(slug) and len(label) - len(slug) <= 3:        # datadoghq / datadog
            return True
        if slug.startswith(label) and len(label) >= 5 and len(label) >= 0.7 * len(slug):
            return True                                                   # abnormal / Abnormal AI
    return False


def _body_names_company(company: str, body: str) -> bool:
    """Weak signal: the company name as written (case-sensitive, whole words) in the body.
    Case keeps "CEI" out of "received" and "eNGINE" out of "Software Engineer"."""
    name = re.split(r"[|,(]", company or "")[0].strip()
    name = re.sub(r"\s+(Inc|LLC|Ltd|Corp|Co)\.?$", "", name).strip()
    if len(name) < 4 or not body:
        return False
    return _names_in_text(name.split(), body, flags=0)


def _email_matches_company(company: str, from_header: str, subject: str,
                           body: str, sender_domain: str) -> bool:
    """True iff an email plausibly belongs to `company`: its name in the sender/subject/domain
    (authoritative) or, as written, in the body (weak fallback); the job title is never used."""
    if not company or not company.strip():
        return False
    return (_sender_names_company(company, from_header, subject, sender_domain)
            or _body_names_company(company, body))


def _pick_application(apps: list, subject: str, body: str):
    """Among applications to one company, the one whose job title the email names, else the
    most recently applied one."""
    if len(apps) == 1:
        return apps[0]
    text = f"{subject or ''} {body or ''}".lower()
    titled = [a for a in apps if (a.job.title or "").strip() and (a.job.title or "").lower() in text]
    pool = titled or apps
    epoch = datetime.min.replace(tzinfo=timezone.utc)

    def applied(a):
        at = a.applied_at if isinstance(a.applied_at, datetime) else None
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return at or epoch
    return max(pool, key=applied)


def _match_email_to_application(db, from_header: str, subject: str, body: str, sender_domain: str,
                                active_statuses=("applied", "interview")):
    """Match an email to an active application anchored on the sender. The body is a fallback
    only when exactly one company is named there; several applications to the matched company
    are told apart by the job title, then recency."""
    active_statuses = list(active_statuses)
    apps = [a for a in db.query(Application).filter(Application.status.in_(active_statuses)).all()
            if a.job and (a.job.company or "").strip()]

    strong = [a for a in apps if _sender_names_company(a.job.company, from_header, subject, sender_domain)]
    if strong:
        # The longest name wins when two match ("Amazon Web Services" over "Amazon").
        best = max(len(_slug(a)) for a in strong)
        strong = [a for a in strong if len(_slug(a)) == best]
        if len({_slug(a) for a in strong}) != 1:
            return None         # two different companies fit equally: not ours to guess
        # "Amazon" and "Amazon.com" are one company; an amazon.jobs email may also be about an
        # "Amazon Web Services" application, which it names only by job title.
        head = _company_core(strong[0].job.company)
        family = [a for a in apps if _company_core(a.job.company)[:len(head)] == head]
        text = f"{subject or ''} {body or ''}".lower()
        titled = [a for a in family if (a.job.title or "").strip() and a.job.title.lower() in text]
        return _pick_application(titled or strong, subject, body)

    weak = [a for a in apps if _body_names_company(a.job.company, body)]
    if weak and len({_slug(a) for a in weak}) == 1:
        return _pick_application(weak, subject, body)
    return None


def _slug(app) -> str:
    return "".join(_company_core(app.job.company))


async def backfill_acknowledgements(lookback_days: int = 90) -> dict:
    """One-off catch-up for Application.acknowledged_at: reads the last `lookback_days` of matching Gmail
    (processed or not), classifies each with the phrase rules only (no model call) and stamps the first
    "application received" email on its application (any status) when it came on or after the day applied.
    Reads Gmail only; changes nothing else. Returns counts."""
    from datetime import timedelta
    from backend.email_monitor.response_parser import classify_email
    access_token = await _get_access_token()
    if not access_token:
        return {"error": "Gmail is not connected"}
    db = SessionLocal()
    seen = acks = marked = 0
    try:
        query = _build_gmail_query(db, lookback_days)
        headers = {"Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient(timeout=30) as client:
            messages, page_token = [], None
            while len(messages) < 2000:
                params = {"q": query, "maxResults": 100, "includeSpamTrash": True}
                if page_token:
                    params["pageToken"] = page_token
                resp = await client.get(f"{GMAIL_API_BASE}/users/me/messages", params=params, headers=headers)
                if resp.status_code != 200:
                    raise RuntimeError(f"Gmail list messages failed: HTTP {resp.status_code}")
                page = resp.json()
                messages.extend(page.get("messages", []))
                page_token = page.get("nextPageToken")
                if not page_token:
                    break
            for ref in messages:
                r = await client.get(f"{GMAIL_API_BASE}/users/me/messages/{ref['id']}",
                                     params={"format": "full"}, headers=headers)
                if r.status_code != 200:
                    continue
                seen += 1
                msg = r.json()
                hs = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
                subject, from_header = hs.get("subject", ""), hs.get("from", "")
                body = _extract_body(msg.get("payload", {}))
                if classify_email(subject, body)["classification"] != "acknowledgement":
                    continue
                acks += 1
                app = _match_email_to_application(db, from_header, subject, body, _extract_email_domain(from_header),
                                                  active_statuses=("applied", "interview", "offer", "rejected"))
                at = _message_time(msg)
                applied = app.applied_at if app is not None else None
                if applied is not None and applied.tzinfo is None:
                    applied = applied.replace(tzinfo=timezone.utc)
                if app is None or app.acknowledged_at is not None or (applied and at < applied - timedelta(days=1)):
                    continue
                _mark_acknowledged(db, app, at)
                marked += 1
    finally:
        db.close()
    return {"messages": seen, "acknowledgements": acks, "applications_marked": marked}
