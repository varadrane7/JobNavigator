"""Telegram alerts when a sign-in the app depends on is lost, so it can be fixed fast.

Watched where the failure already shows, no polling:
  gmail          the Gmail token refresh (email_monitor/gmail_client._get_access_token): invalid_grant, or a
                 400/401 from Google's token endpoint; recovered on the next refresh that works.
  linkedin_main  the LinkedIn Personal scraper's session (scraper/sources/linkedin_personal.run): the sign-in
                 check and the credential login fail, or a collection lands on the login wall.
  linkedin_mock  the mock session the employer-link lookup uses (scraper/_shared/linkedin_lookup): the feed
                 check finds it signed out.
  antigravity    an antigravity_cli call (analyzer/llm_client) answers "not logged in".

One alert per outage: the first failure sends it, the same outage sends it again at most every 12 hours,
and the first success after it sends one "back" message. State is kept in the install setting
`session_alert_state` (JSON {service: {"since", "last_alert", "reason"}}) so a restart neither repeats
nor forgets an alert. Alerts go to the owner's chat (`send_system_alert`), switched by
`telegram_session_alerts` (unset = on) under the master Telegram switch.
"""
import asyncio
import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger("jobnavigator.session_alerts")

STATE_KEY = "session_alert_state"
FEATURE = "telegram_session_alerts"
REALERT = timedelta(hours=12)

# service -> (what is signed out, how to fix it). Commands in <code>.
SERVICES = {
    "gmail": ("Gmail (the email check)",
              "Settings › Email classification › Gmail › <b>Reconnect</b>. If the mailbox comes from .env, run "
              "<code>python backend/gmail_oauth_setup.py</code>, put the new GMAIL_REFRESH_TOKEN in .env and "
              "<code>docker compose up -d backend</code>."),
    "linkedin_main": ("LinkedIn main session (the LinkedIn Personal scraper)",
                      "Settings › LinkedIn › Main session › <b>Refresh session</b>, then enter the PIN LinkedIn emails "
                      "you. Or: <code>docker compose exec -it backend python -m backend.refresh_linkedin_session "
                      "--session main</code>"),
    "linkedin_mock": ("LinkedIn mock session (the employer-link lookup and the extension import)",
                      "Settings › LinkedIn › Mock session › <b>Refresh session</b>, then enter the PIN LinkedIn emails. "
                      "Or: <code>docker compose exec -it backend python -m backend.refresh_linkedin_session "
                      "--session mock</code>"),
    "antigravity": ("Antigravity (antigravity_cli, the default LLM)",
                    "<code>docker compose run --rm -it antigravity-runner agy</code> and sign in (it prints a URL; "
                    "open it and paste back the code)."),
}

_known: dict = {}          # service -> True (down) / False (up), this process's view; None = read the setting
_locks: dict = {}

_AUTH_RE = re.compile(r"not logged in|log ?in|sign(ed)? ?(in|out)|authentication|unauthori[sz]ed|\b401\b|"
                      r"invalid_grant|checkpoint|challenge|authwall|cookies expired|session expired", re.I)


def looks_like_auth(text: str) -> bool:
    """Whether an error message is about being signed out (not a timeout or a network error). Pure."""
    return bool(_AUTH_RE.search(str(text or "")))


def _base(service: str) -> str:
    return service.split("@", 1)[0]


def _lock(service: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per = _locks.setdefault(loop, {})
    if service not in per:
        per[service] = asyncio.Lock()
    return per[service]


def _load(db) -> dict:
    from backend.accounts.settings import get_install_setting
    try:
        state = json.loads(get_install_setting(db, STATE_KEY) or "{}")
    except (TypeError, ValueError):
        state = {}
    return state if isinstance(state, dict) else {}


def _save(db, state: dict) -> None:
    from backend.accounts.settings import put_setting
    put_setting(db, STATE_KEY, json.dumps(state), account_id=None,
                description="Sign-ins reported lost on Telegram and when (auto-managed)")
    db.commit()


def _read_state() -> dict:
    from backend.accounts.context import unscoped
    from backend.models.db import SessionLocal
    with unscoped():
        db = SessionLocal()
        try:
            return _load(db)
        finally:
            db.close()


def _write(update) -> dict:
    """Apply `update(state)` to the stored state and save it; returns the new state."""
    from backend.accounts.context import unscoped
    from backend.models.db import SessionLocal
    with unscoped():
        db = SessionLocal()
        try:
            state = _load(db)
            update(state)
            _save(db, state)
            return state
        finally:
            db.close()


def down_text(service: str, reason: str = "", label: str = "") -> str:
    what, fix = SERVICES[_base(service)]
    lines = [f"🔒 <b>Signed out: {html.escape(what)}</b>{(' · ' + html.escape(label)) if label else ''}"]
    if reason:
        lines.append(f"<i>{html.escape(str(reason)[:300])}</i>")
    lines.append(f"Fix: {fix}")
    return "\n".join(lines)


def up_text(service: str, label: str = "") -> str:
    what, _ = SERVICES[_base(service)]
    return f"✅ <b>Back: {html.escape(what)}</b>{(' · ' + html.escape(label)) if label else ''} is signed in again."


async def _send(text: str) -> bool:
    from backend.notifier import telegram as tg
    try:
        return bool(await tg.send_system_alert(text, feature=FEATURE))
    except Exception as e:
        logger.warning(f"session alert not sent: {e}")
        return False


async def report_down(service: str, reason: str = "", label: str = "", now: Optional[datetime] = None) -> bool:
    """`service` is signed out. Sends the alert on the first report of an outage and again once 12 h have passed;
    returns whether a message went out. Never raises."""
    try:
        now = now or datetime.now(timezone.utc)
        async with _lock(service):
            entry = _read_state().get(service) or {}
            last = entry.get("last_alert")
            due = not last or now - datetime.fromisoformat(last) >= REALERT
            sent = await _send(down_text(service, reason, label)) if due else False

            def update(state):
                e = state.get(service) or {"since": now.isoformat()}
                e["reason"] = str(reason or "")[:300]
                if sent:
                    e["last_alert"] = now.isoformat()
                state[service] = e
            _write(update)
            _known[service] = True
            if due and not sent:
                logger.info(f"{service} is signed out ({reason}); the alert could not be sent (Telegram off?)")
            return sent
    except Exception as e:
        logger.warning(f"session alert for {service} failed: {e}")
        return False


async def report_up(service: str, label: str = "") -> bool:
    """`service` works. Sends one "back" message when it was reported down; cheap when it was not."""
    if _known.get(service) is False:
        return False
    try:
        async with _lock(service):
            entry = _read_state().get(service)
            if not entry:
                _known[service] = False
                return False
            sent = await _send(up_text(service, label)) if entry.get("last_alert") else False
            _write(lambda state: state.pop(service, None))
            _known[service] = False
            return sent
    except Exception as e:
        logger.warning(f"session recovery note for {service} failed: {e}")
        return False


def reset_cache() -> None:
    """Forget this process's view (tests)."""
    _known.clear()
