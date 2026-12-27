"""Scrape workers (scraper/worker_queue.py): the owner's list in Settings, and the three endpoints
a worker calls. The auth middleware opens /api/worker/* to a worker token and to nothing else,
and a worker token opens nothing but /api/worker/*."""
import time
import uuid
from collections import deque

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.accounts.auth import require_owner
from backend.connector.tokens import public_base
from backend.models.db import SessionLocal, get_db
from backend.scraper import worker_queue as queue

router = APIRouter(tags=["scrape-workers"])

MAX_WORKERS = 10
MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_SMALL_BYTES = 4096
CALLS_PER_MINUTE = 60


# ── Settings (owner) ─────────────────────────────────────────────────────────

class NewWorker(BaseModel):
    name: str = Field(min_length=1, max_length=40, pattern=r"^[\w .-]*\w[\w .-]*$")


@router.get("/scrape-workers", dependencies=[Depends(require_owner)], summary="The scrape workers and their last result")
def list_scrape_workers(db: Session = Depends(get_db)):
    """{workers: [{id, name, online, busy, last_seen_at, cooling_until, last_result, last_result_at}]}. Owner only."""
    return {"workers": queue.list_workers(db)}


@router.post("/scrape-workers", dependencies=[Depends(require_owner)], summary="Add a scrape worker")
def add_scrape_worker(body: NewWorker, request: Request, db: Session = Depends(get_db)):
    """Returns {id, name, token, url}. The token is shown here only: the database keeps its hash. Owner only."""
    if len(queue.list_workers(db)) >= MAX_WORKERS:
        raise HTTPException(status_code=409, detail=f"At most {MAX_WORKERS} workers: revoke one first")
    worker, token = queue.create_worker(db, body.name.strip())
    return {"id": str(worker.id), "name": worker.name, "token": token, "url": public_base(request)}


@router.delete("/scrape-workers/{worker_id}", dependencies=[Depends(require_owner)], summary="Revoke a scrape worker")
def revoke_scrape_worker(worker_id: uuid.UUID, db: Session = Depends(get_db)):
    """Its token stops working at once. Owner only."""
    if not queue.revoke_worker(db, worker_id):
        raise HTTPException(status_code=404, detail="Worker not found")
    return {"ok": True}


# ── The worker's endpoints ───────────────────────────────────────────────────

_calls: dict = {}   # worker id -> times of its calls in the last minute (one process)


def _worker(request: Request) -> uuid.UUID:
    """The worker the middleware recognised, within its call budget."""
    worker_id = getattr(request.state, "scrape_worker_id", None)
    if worker_id is None:
        raise HTTPException(status_code=401, detail="Worker token required")
    now = time.monotonic()
    calls = _calls.setdefault(worker_id, deque())
    while calls and now - calls[0] > 60:
        calls.popleft()
    if len(calls) >= CALLS_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Too many calls", headers={"Retry-After": "60"})
    calls.append(now)
    return worker_id


async def _read(request: Request, model, limit: int):
    """The body as `model`, never more than `limit` bytes of it in memory."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(status_code=413, detail="Body too large")
    try:
        return model.model_validate_json(bytes(data))
    except ValidationError as e:
        first = e.errors(include_url=False, include_input=False, include_context=False)[0]
        where = ".".join(str(p) for p in first["loc"])
        raise HTTPException(status_code=422, detail=f"{where}: {first['msg']}") from None


def _with_db(call, *args):
    db = SessionLocal()
    try:
        return call(db, *args)
    finally:
        db.close()


@router.post("/worker/claim", include_in_schema=False)
async def worker_claim(worker_id: uuid.UUID = Depends(_worker)):
    task, poll_after = await run_in_threadpool(_with_db, queue.claim, worker_id)
    return {"task": task, "poll_after": poll_after}


@router.post("/worker/heartbeat", include_in_schema=False)
async def worker_heartbeat(request: Request, worker_id: uuid.UUID = Depends(_worker)):
    lease = await _read(request, queue.WorkerLease, MAX_SMALL_BYTES)
    return {"active": await run_in_threadpool(_with_db, queue.heartbeat, worker_id, lease)}


@router.post("/worker/result", include_in_schema=False)
async def worker_result(request: Request, worker_id: uuid.UUID = Depends(_worker)):
    result = await _read(request, queue.WorkerResult, MAX_RESULT_BYTES)
    if not await run_in_threadpool(_with_db, queue.complete, worker_id, result):
        raise HTTPException(status_code=409, detail="The lease is over")
    return {"ok": True}
