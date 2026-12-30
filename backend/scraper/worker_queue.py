"""Scrape workers: LinkedIn keyword searches run by small containers on the owner's other machines.

A worker (worker/, see docs/SCRAPE-WORKER.md) polls JobNavigator, takes one search at a time
and posts the raw rows back. `scrape_boards` (sources/jobspy.py) uses this module as:

    ticket = submit(kwargs)     # None: off, or no worker can take it -> the local path
    df = wait(ticket)           # None: nobody took the task     -> the local path

While every connected worker is resting after a refusal, LinkedIn is searched from this server,
signed out and without a proxy. The server has a cooldown of its own (`resting`, `note_server_run`):
once LinkedIn refuses it too, LinkedIn is skipped until one of them is rested.

Once a worker has taken a task, its outcome is final for that run: a failure, a timeout or a
429 is reported as LinkedIn's board error and the search is not fetched again, here or on
another worker. Only a lease that ran out without a word (the machine slept or crashed) puts
the task back in the queue, once.

Workers and tasks are install-wide, not account-owned: a guest search answers everybody the
same, and all filters run afterwards under each account."""
import hashlib
import hmac
import logging
import math
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.accounts.context import current_account, unscoped
from backend.accounts.settings import get_install_setting, get_setting
from backend.models.db import Job, LinkedinCooldown, ScrapeTask, ScrapeWorker, Search, SessionLocal
from backend.scraper._shared import linkedin_rest

logger = logging.getLogger("jobnavigator.scraper.worker_queue")

SEEN_SECONDS = 150          # a worker that called within this time is "there"
LEASE_SECONDS = 120         # renewed by the worker's heartbeat (every 30 s)
CLAIM_SECONDS = 60          # how long a task waits for a free worker before the local path
POLL_SECONDS = 10           # how often an idle worker asks
WAIT_POLL = 2.0             # how often the waiting search looks at its task
MAX_ATTEMPTS = 2            # a lease that ran out is handed out once more
MAX_BUDGET = 15 * 60        # the longest one search may take on a worker, its retries included
TRIES_ALLOWED = 4           # tries per page the budget leaves time for (a 429 is tried again)
SPARE_SECONDS = 60          # the worker stops this long before the task's deadline
KEEP_DAYS = 3               # finished tasks are deleted after this
MAX_KNOWN_IDS = 2000
MAX_ROWS = 1000             # LinkedIn's guest search ends there (jobspy max_results)
PAGE_ROWS = 10
SERVER = "guest:server"     # this server's row in linkedin_cooldowns

_LINKEDIN_URL = re.compile(r"https://(?:[a-z]{2,3}\.)?linkedin\.com/jobs/view/(?:[^/?#\s]*-)?(\d{5,20})/?(?:\?[^#\s]*)?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_TOKEN = re.compile(r"jnw_([0-9a-f]{32})_[A-Za-z0-9_-]{43}")


# ── What a worker may send ───────────────────────────────────────────────────

class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class WorkerRow(_Strict):
    """One search result card. The URL must be a LinkedIn posting; it is stored in the form
    jobspy writes, so a job has the same dedup key whoever fetched it."""
    job_url: str = Field(max_length=500)
    title: str = Field(min_length=1, max_length=300)
    company: str = Field(max_length=200)
    location: Optional[str] = Field(None, max_length=200)
    date_posted: Optional[date] = None

    @field_validator("job_url")
    @classmethod
    def _linkedin_only(cls, value):
        match = _LINKEDIN_URL.fullmatch(value)
        if not match:
            raise ValueError("not a LinkedIn job URL")
        return f"https://www.linkedin.com/jobs/view/{match[1]}"

    @field_validator("title", "company", "location")
    @classmethod
    def _plain(cls, value):
        return _CONTROL.sub(" ", value).strip() if value else value


class WorkerLease(_Strict):
    task_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    lease_id: str = Field(min_length=10, max_length=64)


class WorkerResult(WorkerLease):
    # rate_limited = 429; blocked = another refusal (403, 999, a sign-in page); error = no answer
    status: Literal["ok", "rate_limited", "blocked", "error"]
    stopped: Literal["", "known_page", "time_limit", "shutdown"] = ""
    error: str = Field("", max_length=300)
    pages: int = Field(ge=0, le=MAX_ROWS)
    rows: list[WorkerRow] = Field(max_length=MAX_ROWS)


# ── Workers and their tokens ─────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(ts):
    return ts.replace(tzinfo=timezone.utc) if ts is not None and ts.tzinfo is None else ts   # SQLite


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_worker(db, name: str) -> tuple:
    """(worker, token). The token is returned here only; the row keeps its hash."""
    worker_id = uuid.uuid4()
    token = f"jnw_{worker_id.hex}_{secrets.token_urlsafe(32)}"
    worker = ScrapeWorker(id=worker_id, name=name, token_hash=_hash(token), strikes=0)
    db.add(worker)
    db.commit()
    return worker, token


def revoke_worker(db, worker_id) -> bool:
    now = _now()
    found = (db.query(ScrapeWorker).filter(ScrapeWorker.id == worker_id, ScrapeWorker.revoked_at.is_(None))
             .update({"revoked_at": now}, synchronize_session=False))
    db.query(ScrapeTask).filter(ScrapeTask.worker_id == worker_id, ScrapeTask.status == "leased").update(
        {"status": "failed", "error": "the scrape worker was revoked", "finished_at": now}, synchronize_session=False)
    db.commit()
    return bool(found)


def authenticate(db, token) -> Optional[uuid.UUID]:
    """The id of the worker this token belongs to, else None. Notes that the worker called."""
    match = _TOKEN.fullmatch(token) if isinstance(token, str) else None
    if not match:
        return None
    worker = db.get(ScrapeWorker, uuid.UUID(match[1]))
    same = hmac.compare_digest(_hash(token), worker.token_hash if worker else "0" * 64)
    if worker is None or not same or worker.revoked_at is not None:
        return None
    worker_id = worker.id
    worker.last_seen_at = _now()
    db.commit()
    return worker_id


def enabled(db) -> bool:
    return str(get_install_setting(db, "scrape_workers_enabled", "false")).strip().lower() == "true"


def _leased_worker_ids(db) -> set:
    return {r[0] for r in db.query(ScrapeTask.worker_id).filter(ScrapeTask.status == "leased")}


def _cooling_until(worker) -> Optional[datetime]:
    """When the worker's rest ends. A rest after a 429 set before those became short (up to 6 h) is
    cut to today's longest."""
    until = _utc(worker.cooling_until)
    if until and worker.last_result_at and (worker.last_result or "").endswith(", then 429"):
        until = min(until, _utc(worker.last_result_at) + timedelta(seconds=linkedin_rest.LIMITED_MAX))
    return until


def _free_workers(db, now) -> list:
    """Workers seen just now that are neither cooling down after a refusal nor busy."""
    busy = _leased_worker_ids(db)
    rows = db.query(ScrapeWorker).filter(ScrapeWorker.revoked_at.is_(None),
                                         ScrapeWorker.last_seen_at >= now - timedelta(seconds=SEEN_SECONDS)).all()
    return [w for w in rows if w.id not in busy and not ((end := _cooling_until(w)) and end > now)]


def _resting_until(db, now) -> Optional[datetime]:
    """When the first connected worker is ready again, if all of them are cooling down; else None."""
    ends = [_cooling_until(w) for w in
            db.query(ScrapeWorker).filter(ScrapeWorker.revoked_at.is_(None),
                                          ScrapeWorker.last_seen_at >= now - timedelta(seconds=SEEN_SECONDS))]
    return min(ends) if ends and all(e and e > now for e in ends) else None


def list_workers(db) -> list:
    now = _now()
    busy = _leased_worker_ids(db)

    def iso(ts):
        return _utc(ts).isoformat() if ts else None
    out = []
    for w in db.query(ScrapeWorker).filter(ScrapeWorker.revoked_at.is_(None)).order_by(ScrapeWorker.created_at):
        seen, cooling = _utc(w.last_seen_at), _cooling_until(w)
        out.append({"id": str(w.id), "name": w.name, "created_at": iso(w.created_at), "last_seen_at": iso(seen),
                    "online": bool(seen and seen >= now - timedelta(seconds=SEEN_SECONDS)), "busy": w.id in busy,
                    "cooling_until": iso(cooling) if cooling and cooling > now else None,
                    "last_result": w.last_result, "last_result_at": iso(w.last_result_at)})
    return out


# ── The worker's side of the queue ───────────────────────────────────────────

def _sweep(db, now) -> None:
    """A lease that ran out: back in the queue once while there is time left, else failed."""
    expired = db.query(ScrapeTask).filter(ScrapeTask.status == "leased", ScrapeTask.lease_expires_at < now)
    expired.filter(ScrapeTask.attempts < MAX_ATTEMPTS,
                   ScrapeTask.expires_at > now + timedelta(seconds=2 * SPARE_SECONDS)).update(
        {"status": "pending", "worker_id": None, "lease_id": None, "lease_expires_at": None,
         "claim_by": now + timedelta(seconds=CLAIM_SECONDS)}, synchronize_session=False)
    expired.update({"status": "failed", "error": "the scrape worker stopped answering", "finished_at": now},
                   synchronize_session=False)
    db.commit()


def claim(db, worker_id) -> tuple:
    """(task for the worker or None, seconds until it should ask again)."""
    if not enabled(db):
        return None, 60
    now = _now()
    _sweep(db, now)
    # The worker row is locked first, so two containers with one token still run one search at a time.
    worker = (db.query(ScrapeWorker).filter(ScrapeWorker.id == worker_id, ScrapeWorker.revoked_at.is_(None))
              .populate_existing().with_for_update().first())
    waits = [_utc(t) for t in (_cooling_until(worker), worker.ready_at) if t] if worker else []
    left = max([(t - now).total_seconds() for t in waits], default=0)
    if worker is None or left > 0 or worker_id in _leased_worker_ids(db):
        db.commit()
        return None, int(min(60, max(5, left)))
    task = (db.query(ScrapeTask)
            .filter(ScrapeTask.status == "pending", ScrapeTask.claim_by > now, ScrapeTask.expires_at > now)
            .order_by(ScrapeTask.created_at).populate_existing().with_for_update(skip_locked=True).first())
    if task is None:
        db.commit()
        return None, POLL_SECONDS
    task.status, task.worker_id, task.lease_id = "leased", worker_id, secrets.token_urlsafe(24)
    task.attempts += 1
    task.claimed_at = now
    task.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
    left = (_utc(task.expires_at) - now).total_seconds() - SPARE_SECONDS
    out = {"id": str(task.id), "lease_id": task.lease_id,
           "params": {**task.params, "max_seconds": int(min(left, task.params["max_seconds"]))}}
    db.commit()
    return out, POLL_SECONDS


def _held(db, worker_id, lease: WorkerLease):
    return db.query(ScrapeTask).filter(
        ScrapeTask.id == uuid.UUID(lease.task_id), ScrapeTask.worker_id == worker_id,
        ScrapeTask.lease_id == lease.lease_id, ScrapeTask.status == "leased")


def heartbeat(db, worker_id, lease: WorkerLease) -> bool:
    """Renew the lease; False tells the worker that nobody waits for this task any more."""
    now = _now()
    held = _held(db, worker_id, lease).filter(ScrapeTask.expires_at > now).update(
        {"lease_expires_at": now + timedelta(seconds=LEASE_SECONDS)}, synchronize_session=False)
    db.commit()
    return bool(held)


def complete(db, worker_id, result: WorkerResult) -> bool:
    """Store the result if the worker still holds the lease (one result per lease), and pace the
    worker: a refusal starts or doubles its cooldown, a clean run clears it."""
    from backend.scraper.orchestrator import linkedin_cooldown_seconds
    now = _now()
    worker = (db.query(ScrapeWorker).filter(ScrapeWorker.id == worker_id)
              .populate_existing().with_for_update().first())
    stored = {"status": result.status, "stopped": result.stopped, "error": result.error, "pages": result.pages,
              "rows": [r.model_dump(mode="json") for r in result.rows]}
    accepted = bool(_held(db, worker_id, result).update(
        {"status": "done", "result": stored, "finished_at": now}, synchronize_session=False))
    refused = result.status in ("rate_limited", "blocked")
    cooling = worker.cooling_until and _cooling_until(worker) > now
    # A late 429 still counts, but the same one sent twice does not count twice.
    if refused and (accepted or not cooling):
        worker.strikes, seconds = linkedin_rest.refusal(worker.strikes, result.status == "rate_limited",
                                                        result.pages or len(result.rows))
        worker.cooling_until = now + timedelta(seconds=seconds) if seconds else None
        logger.warning(f"Scrape worker '{worker.name}': LinkedIn refused it ({result.status}) after "
                       f"{result.pages} pages, " + (f"cooling down for {seconds // 60} min" if seconds else "no cooldown"))
    elif accepted and result.status == "ok" and result.stopped != "shutdown":
        worker.strikes, worker.cooling_until = 0, None
    if accepted:
        worker.ready_at = now + timedelta(seconds=linkedin_cooldown_seconds(db))
        worker.last_result = (f"{len(result.rows)} rows, {result.pages} pages"
                              + {"rate_limited": ", then 429", "blocked": ", then refused",
                                 "error": ", then an error"}.get(result.status, ""))
        worker.last_result_at = now
    db.commit()
    return accepted


# ── The scrape's side of the queue ───────────────────────────────────────────

@dataclass
class Ticket:
    task_id: uuid.UUID
    expires_at: datetime


def known_linkedin_ids(db, hours_old: int) -> list:
    """LinkedIn job ids found lately, newest first, for the worker's page stop. One fetch can feed
    several accounts, so an id counts only when every account with an active LinkedIn keyword
    search (and the current one) has it."""
    cutoff = _now() - timedelta(hours=(hours_old or 24) + 24)
    with unscoped():
        accounts = {a for a, mode, sources in db.query(Search.account_id, Search.search_mode, Search.sources)
                    .filter(Search.active == True)   # noqa: E712
                    if (mode or "keyword") == "keyword" and "linkedin" in (sources or [])}
        if current_account.get() is not None:
            accounts.add(current_account.get())
        rows = (db.query(Job.url, Job.account_id)
                .filter(Job.source == "jobspy_linkedin", Job.discovered_at >= cutoff)
                .order_by(Job.discovered_at.desc()).limit(MAX_KNOWN_IDS * max(1, len(accounts))).all())
    holders: dict = {}
    for url, account in rows:
        match = _LINKEDIN_URL.fullmatch(url or "")
        if match:
            holders.setdefault(match[1], set()).add(account)
    return [i for i, held_by in holders.items() if accounts <= held_by][:MAX_KNOWN_IDS]


def submit(kwargs: dict) -> Optional[Ticket]:
    """Queue the LinkedIn part of one scrape_jobs() call. None = workers are off or none is free."""
    from backend.scraper.sources.jobspy import parse_page_delay
    db = SessionLocal()
    try:
        if not enabled(db):
            return None
        now = _now()
        _sweep(db, now)
        free = _free_workers(db, now)
        if not free:
            logger.info("No scrape worker is free: LinkedIn is left to this server")
            return None
        wanted = min(int(kwargs.get("results_wanted") or 50), MAX_ROWS)
        hours = int(kwargs.get("hours_old") or 24)
        delay = parse_page_delay(get_setting(db, "linkedin_page_delay_seconds", "8,15"))
        try:
            stop_after = max(0, int(get_install_setting(db, "scrape_worker_known_pages", "2")))
        except (TypeError, ValueError):
            stop_after = 2
        budget = int(min(MAX_BUDGET, 60 + math.ceil(wanted / PAGE_ROWS) * (delay[1] + 20) * TRIES_ALLOWED))
        params = {"search_term": str(kwargs.get("search_term") or ""), "location": str(kwargs.get("location") or ""),
                  "results_wanted": wanted, "hours_old": hours, "page_delay": list(delay),
                  "stop_after_known_pages": stop_after,
                  "known_ids": known_linkedin_ids(db, hours) if stop_after else [], "max_seconds": budget}
        # A worker still in its gap between two searches is worth the wait.
        ready = min(max(0, (_utc(w.ready_at) - now).total_seconds()) if w.ready_at else 0 for w in free)
        claim_by = now + timedelta(seconds=ready + CLAIM_SECONDS)
        expires_at = claim_by + timedelta(seconds=budget + SPARE_SECONDS)
        db.query(ScrapeTask).filter(ScrapeTask.created_at < now - timedelta(days=KEEP_DAYS)).delete(
            synchronize_session=False)
        task = ScrapeTask(id=uuid.uuid4(), status="pending", params=params, attempts=0, created_at=now,
                          claim_by=claim_by, expires_at=expires_at)
        ticket = Ticket(task.id, expires_at)
        db.add(task)
        db.commit()
        return ticket
    except Exception as e:   # the queue must never cost a search: fetch here, as without workers
        logger.warning(f"Scrape worker queue unavailable, LinkedIn is searched from this server: {e}")
        return None
    finally:
        db.close()


def cancel(ticket: Ticket) -> bool:
    """Take back a task that no worker ever had. False: one has it, or had it."""
    db = SessionLocal()
    try:
        done = (db.query(ScrapeTask)
                .filter(ScrapeTask.id == ticket.task_id, ScrapeTask.status == "pending", ScrapeTask.attempts == 0)
                .update({"status": "cancelled", "finished_at": _now()}, synchronize_session=False))
        db.commit()
        return bool(done)
    finally:
        db.close()


def _frame(rows=(), error: str = ""):
    """What scrape_jobs() returns for LinkedIn: newest first, the error in attrs."""
    import pandas as pd
    df = pd.DataFrame([{"site": "linkedin", **r, "description": None,
                        "date_posted": date.fromisoformat(r["date_posted"]) if r.get("date_posted") else None}
                       for r in rows])
    if not df.empty:
        df = df.sort_values(by="date_posted", ascending=False, kind="stable",
                            key=lambda c: pd.to_datetime(c)).reset_index(drop=True)
    df.attrs = {"errors": {"linkedin": error} if error else {}, "warnings": {}}
    return df


def _result_frame(task):
    from backend.scraper.sources.jobspy import kept_text, rate_limited_text
    result = task.result or {}
    rows = (result.get("rows") or [])[:task.params.get("results_wanted") or MAX_ROWS]
    kept = kept_text(len(rows), result.get("pages"))
    status, why = result.get("status"), result.get("error") or "no answer from LinkedIn"
    error = ""
    if status == "rate_limited":
        error = rate_limited_text(why, len(rows), result.get("pages"))
    elif status == "blocked":
        error = f"LinkedIn refused the scrape worker {kept} ({why})"
    elif status != "ok":
        error = f"the scrape worker stopped {kept} ({why})"
    elif result.get("stopped") == "shutdown":
        error = f"the scrape worker was stopped {kept}"
    return _frame(rows, error)


# ── This server's own turn ───────────────────────────────────────────────────

# jobspy's words for a 429, and for a refusal: the status, or a page that is no result page.
_LIMITED = re.compile(r"too many 429|status code 429\b")
_REFUSED = re.compile(r"status code (?:403|999)\b|\(blocked\?\)")


def resting() -> tuple:
    """(until every connected worker rests, until this server rests); None for one that does not."""
    try:
        db = SessionLocal()
        try:
            server = linkedin_rest.get(db, SERVER)
            return (_resting_until(db, _now()) if enabled(db) else None), (server[0] if server else None)
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Could not read who is resting from LinkedIn: {e}")
        return None, None


def left_alone(proxies: bool = False) -> bool:
    """Whether a LinkedIn search started now would be skipped: nobody is there to ask."""
    workers, server = resting()
    if not server or workers:
        return bool(server)
    if proxies:                 # a search through the user's proxies does not come from this address
        return False
    db = SessionLocal()
    try:
        return not (enabled(db) and db.query(ScrapeWorker.id).filter(
            ScrapeWorker.revoked_at.is_(None),
            ScrapeWorker.last_seen_at >= _now() - timedelta(seconds=SEEN_SECONDS)).first())
    finally:
        db.close()


def skipped_frame(workers, server):
    """No rows, and why: who rests, and when LinkedIn can be asked again."""
    clock = linkedin_rest.clock
    if workers:
        text = (f"refused the scrape workers (they rest until {clock(workers)}) and this server "
                f"(it rests until {clock(server)}); next try after {clock(min(workers, server))}")
    else:
        text = f"refused this server; next try after {clock(server)}"
    return _frame(error=linkedin_rest.SKIPPED + text)


def note_server_run(rows: int, error: str = "") -> None:
    """One LinkedIn search from this server ended: a refusal rests it as it rests a worker, a clean run ends that."""
    limited = bool(_LIMITED.search(error))
    if error and not limited and not _REFUSED.search(error):
        return                  # a network error is not a refusal, nor a clean run
    try:
        db = SessionLocal()
        try:
            row = db.get(LinkedinCooldown, SERVER)
            strikes, seconds = linkedin_rest.refusal(row.strikes if row else 0, limited, rows) if error else (0, 0)
            if not seconds:
                linkedin_rest.clear(db, SERVER)
                return
            linkedin_rest.put(db, SERVER, seconds, "refused", strikes)
            logger.warning(f"LinkedIn refused this server after {rows} jobs: left alone for {seconds // 60} min")
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"Could not note the LinkedIn search of this server: {e}")


def wait(ticket: Ticket):
    """Block (the caller runs in a thread) until the task is answered; at most until its deadline.
    None = no worker took it, so the caller may fetch it here."""
    while True:
        now = _now()
        try:
            db = SessionLocal()
            try:
                _sweep(db, now)
                task = db.get(ScrapeTask, ticket.task_id)
                if task is None:
                    return _frame(error="the scrape task was deleted")
                if task.status == "done":
                    return _result_frame(task)
                if task.status == "failed":
                    return _frame(error=task.error or "the scrape worker failed")
                unclaimed = task.status == "pending" and now >= _utc(task.claim_by)
                never_taken = unclaimed and task.attempts == 0
                if (unclaimed or now >= ticket.expires_at) and not never_taken:
                    (db.query(ScrapeTask)
                     .filter(ScrapeTask.id == ticket.task_id, ScrapeTask.status.in_(("pending", "leased")))
                     .update({"status": "failed", "error": "timed out", "finished_at": now},
                             synchronize_session=False))
                    db.commit()
                    return _frame(error="the scrape worker did not answer in time")
            finally:
                db.close()
            if never_taken and cancel(ticket):
                logger.info("No scrape worker took the LinkedIn search: it runs from this server")
                return None
        except Exception as e:
            logger.warning(f"Could not read the scrape task: {e}")
            if now >= ticket.expires_at:
                return _frame(error="the scrape worker's answer could not be read")
        time.sleep(WAIT_POLL)
