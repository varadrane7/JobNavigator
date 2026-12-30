"""Scrape workers, server side (scraper/worker_queue.py, api/routes_scrape_workers.py)."""
import json
import os
import threading
import uuid
from datetime import timedelta

import pandas as pd
import pytest
from pydantic import ValidationError

from backend.accounts.settings import set_setting
from backend.models.db import Account, Job, ScrapeTask, ScrapeWorker, Search, SessionLocal
from backend.scraper import worker_queue as q
from backend.scraper._shared import linkedin_rest
from backend.scraper.sources import jobspy as src

KW = {"site_name": ["linkedin"], "search_term": "platform engineer", "location": "New York", "results_wanted": 30, "hours_old": 24}
ROW = {"job_url": "https://www.linkedin.com/jobs/view/4000000001", "title": "SRE", "company": "Acme",
       "location": "New York, NY", "date_posted": "2026-12-20"}


@pytest.fixture
def on(test_db, monkeypatch):
    """Workers switched on, one worker that was just seen, and no real waiting."""
    set_setting(test_db, "scrape_workers_enabled", "true")
    test_db.commit()
    monkeypatch.setattr(q, "WAIT_POLL", 0.01)
    return _worker(test_db, "mac")


def _worker(db, name):
    worker, token = q.create_worker(db, name)
    q.authenticate(db, token)     # stamps last_seen_at
    return worker.id, token


def _result(task, **over):
    body = {"task_id": task["id"], "lease_id": task["lease_id"], "status": "ok", "pages": 1, "rows": [ROW], **over}
    return q.WorkerResult.model_validate_json(json.dumps(body))


def _age(db, **cols):
    """Move timestamps of the only task."""
    db.query(ScrapeTask).update(cols, synchronize_session=False)
    db.commit()


# ── Queue ────────────────────────────────────────────────────────────────────

def test_claim_result_and_frame(test_db, on):
    ticket = q.submit(KW)
    task, _ = q.claim(test_db, on[0])
    assert task["params"]["search_term"] == "platform engineer" and task["params"]["page_delay"] == [8.0, 15.0]
    assert q.complete(test_db, on[0], _result(task)) is True
    df = q.wait(ticket)
    assert df.iloc[0]["job_url"] == ROW["job_url"] and df.iloc[0]["site"] == "linkedin"
    assert df.attrs["errors"] == {}
    # one result per lease
    assert q.complete(test_db, on[0], _result(task)) is False


def test_a_task_goes_to_one_worker_and_a_worker_gets_one_task(test_db, on):
    second = _worker(test_db, "oracle")
    q.submit(KW)
    assert q.claim(test_db, on[0])[0] is not None
    assert q.claim(test_db, second[0])[0] is None
    q.submit(KW)
    assert q.claim(test_db, on[0])[0] is None        # still busy with the first
    assert q.claim(test_db, second[0])[0] is not None


def test_expired_lease_is_handed_out_once_more_then_fails(test_db, on):
    ticket = q.submit(KW)
    first, _ = q.claim(test_db, on[0])
    past = q._now() - timedelta(seconds=1)
    _age(test_db, lease_expires_at=past)
    again, _ = q.claim(test_db, on[0])
    assert again["id"] == first["id"] and again["lease_id"] != first["lease_id"]
    assert q.complete(test_db, on[0], _result(first)) is False      # the old lease is void
    _age(test_db, lease_expires_at=past)
    df = q.wait(ticket)
    assert df.empty and "stopped answering" in df.attrs["errors"]["linkedin"]


def test_a_requeued_task_nobody_takes_fails_without_a_local_fetch(test_db, on):
    ticket = q.submit(KW)
    q.claim(test_db, on[0])
    _age(test_db, status="pending", worker_id=None, lease_id=None, claim_by=q._now() - timedelta(seconds=1))
    assert "in time" in q.wait(ticket).attrs["errors"]["linkedin"]


def test_heartbeat_renews_only_a_live_lease(test_db, on):
    q.submit(KW)
    task, _ = q.claim(test_db, on[0])
    lease = q.WorkerLease(task_id=task["id"], lease_id=task["lease_id"])
    _age(test_db, lease_expires_at=q._now() + timedelta(seconds=1))
    assert q.heartbeat(test_db, on[0], lease) is True
    test_db.expire_all()
    assert q._utc(test_db.query(ScrapeTask).one().lease_expires_at) > q._now() + timedelta(seconds=60)
    _age(test_db, status="failed")
    assert q.heartbeat(test_db, on[0], lease) is False


def test_wait_ends_at_the_deadline(test_db, on):
    ticket = q.submit(KW)
    q.claim(test_db, on[0])
    ticket.expires_at = q._now() - timedelta(seconds=1)
    assert "in time" in q.wait(ticket).attrs["errors"]["linkedin"]
    assert test_db.query(ScrapeTask.status).scalar() == "failed"


def test_old_tasks_are_deleted(test_db, on):
    q.submit(KW)
    _age(test_db, status="done", created_at=q._now() - timedelta(days=4))
    q.submit(KW)
    assert test_db.query(ScrapeTask).count() == 1


# ── Pacing ───────────────────────────────────────────────────────────────────

def test_429_keeps_rows_cools_the_worker_and_is_not_retried(test_db, on, monkeypatch):
    second = _worker(test_db, "oracle")
    monkeypatch.setattr(src, "_scrape_with_proxy_retry", lambda kw: pytest.fail("fetched here after a 429"))
    ticket = q.submit(KW)
    task, _ = q.claim(test_db, on[0])
    q.complete(test_db, on[0], _result(task, status="rate_limited", error="response status code 429"))
    assert q.claim(test_db, second[0])[0] is None     # not handed to the other worker
    df = src._scrape_with_worker(KW, ticket, 0)
    assert len(df) == 1
    assert src._errors_of(df) == {"linkedin": "429: rate-limited by the board after 1 page; 1 job was kept"}
    # it read a page: neither worker rests, only the usual gap
    assert not any(w["cooling_until"] for w in q.list_workers(test_db))


@pytest.mark.parametrize("over, text", [
    (dict(status="rate_limited", pages=0, rows=[], error="response status code 429"),
     "429: rate-limited by the board on the first page; no jobs were kept"),
    (dict(status="rate_limited", pages=2, error="response status code 429 after 8 tries (2 pages read)"),
     "429: rate-limited by the board after 2 pages; 1 job was kept (the next page was tried 8 times)"),
    (dict(status="blocked", pages=0, rows=[], error="response status code 999"),
     "LinkedIn refused the scrape worker on the first page; no jobs were kept (response status code 999)"),
    (dict(status="error", pages=3, error="response status code 500"),
     "the scrape worker stopped after 3 pages; 1 job was kept (response status code 500)"),
    (dict(stopped="shutdown", pages=0, rows=[]), "the scrape worker was stopped on the first page; no jobs were kept"),
])
def test_the_error_says_what_was_kept(test_db, on, over, text):
    ticket = q.submit(KW)
    task, _ = q.claim(test_db, on[0])
    q.complete(test_db, on[0], _result(task, **over))
    assert src._errors_of(q.wait(ticket)) == {"linkedin": text}


def test_the_server_steps_in_while_every_worker_rests(test_db, on, monkeypatch):
    fetched, error = [], {"text": ""}

    def fake(kw):
        fetched.append((kw["site_name"], kw.get("proxies")))
        if kw["site_name"] != ["linkedin"]:
            return _frame(kw["site_name"][0])
        return _frame("linkedin", error["text"]).iloc[0:0 if error["text"] else 1]
    monkeypatch.setattr(src, "_scrape_with_proxy_retry", fake)
    test_db.get(ScrapeWorker, on[0]).cooling_until = q._now() + timedelta(minutes=30)
    test_db.commit()
    both = {**KW, "site_name": ["linkedin", "indeed"], "proxies": ["p1", "p2"]}
    # signed out and from this address: the proxies are for the other boards
    assert len(src.scrape_boards(both)) == 2
    assert sorted(fetched) == [(["indeed"], ["p1", "p2"]), (["linkedin"], None)]
    # refused as well, on every try of the first page: the server rests on its own clock
    error["text"] = "response status code 429 after 8 tries (0 pages read)"
    assert "no jobs were kept (the next page was tried 8 times)" in src._errors_of(src.scrape_boards(both))["linkedin"]
    assert q.left_alone()
    fetched.clear()
    df = src.scrape_boards(both)
    assert fetched == [(["indeed"], ["p1", "p2"])] and len(df) == 1
    text = src._errors_of(df)["linkedin"]
    server = linkedin_rest.clock(q.resting()[1])
    assert text.startswith(linkedin_rest.SKIPPED + "refused the scrape workers (they rest until ")
    assert text.endswith(f"and this server (it rests until {server}); next try after {server}")
    assert test_db.query(ScrapeTask).count() == 0
    # a rested second worker takes the search; an unplugged one that rests does not block the server
    _worker(test_db, "oracle")
    assert q.submit(KW).task_id is not None
    test_db.query(ScrapeWorker).update({"last_seen_at": q._now() - timedelta(hours=1)})
    test_db.commit()
    assert q.submit(KW) is None


def test_the_servers_own_cooldown(test_db):
    def rest(rows, error=""):
        q.note_server_run(rows, error)
        test_db.expire_all()
        until = q.resting()[1]
        return round((until - q._now()).total_seconds() / 60) if until else 0
    limited, denied = "response status code 429 after 8 tries (0 pages read)", "response status code 999"
    assert [rest(0, limited) for _ in range(4)] == [15, 30, 60, 60]
    assert rest(0, "no answer (ConnectionError)") == 60      # says nothing about a refusal
    assert rest(20, limited) == 0                            # pages came: no block
    assert [rest(0, denied) for _ in range(6)] == [30, 60, 120, 240, 360, 360]
    assert rest(10) == 0


def test_a_long_rest_from_before_ends_after_an_hour(test_db, on):
    """429s used to rest a worker for up to 6 h; a refusal still does."""
    worker = test_db.get(ScrapeWorker, on[0])
    now = q._now()
    worker.cooling_until, worker.last_result_at = now + timedelta(hours=5), now - timedelta(minutes=61)
    worker.last_result = "0 rows, 0 pages, then 429"
    test_db.commit()
    assert q.resting()[0] is None and q.submit(KW) is not None and q.claim(test_db, on[0])[0] is not None
    worker.last_result = "0 rows, 0 pages, then refused"
    test_db.commit()
    assert q.resting()[0] is not None


def test_cooldown_doubles_and_a_clean_or_partial_run_clears_it(test_db, on):
    def run(**over):
        over = {"pages": len(over.get("rows", [ROW])), **over}
        test_db.query(ScrapeWorker).update({"cooling_until": None, "ready_at": None})
        test_db.commit()
        q.submit(KW)
        task, _ = q.claim(test_db, on[0])
        q.complete(test_db, on[0], _result(task, **over))
        test_db.expire_all()
        until = test_db.get(ScrapeWorker, on[0]).cooling_until
        return round((q._utc(until) - q._now()).total_seconds() / 60) if until else 0
    assert [run(status="rate_limited", rows=[]) for _ in range(4)] == [15, 30, 60, 60]
    assert run(status="rate_limited") == 0              # a page was read before the 429
    assert [run(status="blocked", rows=[]) for _ in range(5)] == [30, 60, 120, 240, 360]
    assert run(status="error", rows=[]) == 0            # a network error is not a refusal, nor a clean run
    assert run(status="blocked", rows=[]) == 360
    assert run() == 0
    assert run(status="blocked") == 30


def test_search_cooldown_spaces_a_workers_searches(test_db, on):
    q.submit(KW)
    task, _ = q.claim(test_db, on[0])
    q.complete(test_db, on[0], _result(task))
    q.submit(KW)
    task, poll_after = q.claim(test_db, on[0])
    assert task is None and 5 <= poll_after <= 60


# ── scrape_boards ────────────────────────────────────────────────────────────

def _frame(site, error=None):
    df = pd.DataFrame([{"site": site, "title": "T", "company": "C", "job_url": f"https://{site}/1", "min_amount": 1.0}])
    df.attrs = {"errors": {site: error} if error else {}, "warnings": {}}
    return df


@pytest.fixture
def local(monkeypatch):
    """Local fetches answer at once; the list holds the boards of each call."""
    calls = []

    def fake(kwargs):
        calls.append(list(kwargs["site_name"]))
        return _frame(kwargs["site_name"][0])
    monkeypatch.setattr(src, "_scrape_with_proxy_retry", fake)
    return calls


def test_setting_off_is_one_local_call_and_no_task(test_db, on, local):
    set_setting(test_db, "scrape_workers_enabled", "false")
    test_db.commit()
    src.scrape_boards({**KW, "site_name": ["linkedin", "indeed"]})
    assert local == [["linkedin", "indeed"]] and test_db.query(ScrapeTask).count() == 0
    assert q.claim(test_db, on[0]) == (None, 60)


def test_no_worker_seen_lately_is_the_local_path(test_db, on, local):
    test_db.query(ScrapeWorker).update({"last_seen_at": q._now() - timedelta(hours=1)})
    test_db.commit()
    src.scrape_boards({**KW, "site_name": ["linkedin", "indeed"]})
    assert local == [["linkedin", "indeed"]]


def test_linkedin_is_split_out_and_merged_back(test_db, on, local, monkeypatch):
    def answered(ticket):
        task, _ = q.claim(test_db, on[0])
        q.complete(test_db, on[0], _result(task, status="rate_limited"))
        return real(ticket)
    real = q.wait
    monkeypatch.setattr(q, "wait", answered)
    df = src.scrape_boards({**KW, "site_name": ["linkedin", "indeed"]})
    assert local == [["indeed"]]
    assert sorted(df["site"]) == ["indeed", "linkedin"]
    assert src._errors_of(df)["linkedin"].startswith(src.RATE_LIMITED)


def test_unclaimed_task_falls_back_here_once(test_db, on, local, monkeypatch):
    monkeypatch.setattr(q, "CLAIM_SECONDS", 0)
    src.scrape_boards(KW)
    assert local == [["linkedin"]]
    assert test_db.query(ScrapeTask.status).scalar() == "cancelled"
    assert q.claim(test_db, on[0])[0] is None


def test_failed_worker_run_is_not_fetched_here(test_db, on, local):
    ticket = q.submit(KW)
    q.claim(test_db, on[0])
    q.revoke_worker(test_db, on[0])
    df = src._scrape_with_worker(KW, ticket, 0)
    assert local == [] and "revoked" in df.attrs["errors"]["linkedin"]


def test_known_ids_need_every_linkedin_account(test_db, on):
    owner = test_db.query(Account).one()
    member = Account(name="M", role="member", color="#fff")
    test_db.add(member)
    test_db.commit()

    def job(n, account):
        test_db.add(Job(account_id=account.id, external_id=str(uuid.uuid4()), source="jobspy_linkedin", title="T",
                        company="C", url=f"https://www.linkedin.com/jobs/view/{n}", discovered_at=q._now()))
    job(4000000001, owner), job(4000000002, owner)
    test_db.commit()
    assert set(q.known_linkedin_ids(test_db, 24)) == {"4000000001", "4000000002"}
    from backend.accounts.context import use_account
    with use_account(member.id):
        test_db.add(Search(account_id=member.id, name="s", search_mode="keyword", sources=["linkedin"], active=True))
        job(4000000002, member)
        test_db.commit()
    assert q.known_linkedin_ids(test_db, 24) == ["4000000002"]


# ── Payload ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("row", [
    {"job_url": "https://evil.example/jobs/view/4000000001"},
    {"job_url": "https://linkedin.com.evil.example/jobs/view/4000000001"},
    {"job_url": "https://www.linkedin.com@evil.example/jobs/view/4000000001"},
    {"job_url": "http://www.linkedin.com/jobs/view/4000000001"},
    {"job_url": "javascript:alert(1)//https://www.linkedin.com/jobs/view/4000000001"},
    {"job_url": "https://www.linkedin.com/in/someone"},
    {"title": "x" * 301}, {"title": 5}, {"title": ""}, {"company": ["Acme"]}, {"date_posted": "soon"}, {"apply_url": "x"},
])
def test_bad_rows_are_refused(row):
    with pytest.raises(ValidationError):
        q.WorkerRow.model_validate_json(json.dumps({**ROW, **row}))


def test_row_url_is_canonical_and_text_plain():
    row = q.WorkerRow.model_validate_json(json.dumps(
        {**ROW, "job_url": "https://de.linkedin.com/jobs/view/sre-at-acme-4000000001?refId=x",
         "title": "S" + chr(0) + "R" + chr(10) + "E"}))
    assert row.job_url == ROW["job_url"] and row.title == "S R E"


def test_too_many_rows_are_refused():
    with pytest.raises(ValidationError):
        _result({"id": str(uuid.uuid4()), "lease_id": "x" * 20}, rows=[ROW] * (q.MAX_ROWS + 1))


# ── HTTP: token scope, revocation, limits ────────────────────────────────────

@pytest.fixture
def http(api_client, test_db, on, monkeypatch):
    from backend.api import routes_scrape_workers as routes
    monkeypatch.setattr(routes, "_calls", {})
    set_setting(test_db, "dashboard_api_key", "install-key")
    test_db.commit()
    return api_client


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_worker_token_opens_the_worker_calls_only(http, on):
    assert http.post("/api/worker/claim", headers=_bearer(on[1])).json() == {"task": None, "poll_after": 10}
    for method, path in (("GET", "/api/settings"), ("GET", "/api/jobs"), ("GET", "/api/scrape-workers"),
                         ("POST", "/api/scrape-workers"), ("POST", "/api/mcp"), ("GET", "/api/worker"),
                         ("GET", "/api/connector")):
        assert http.request(method, path, headers=_bearer(on[1])).status_code == 401, path
    assert http.get("/api/settings", headers={"X-API-Key": on[1]}).status_code == 401
    assert http.get("/api/settings", headers={"Cookie": f"jn_session={on[1]}"}).status_code == 401


def test_nothing_else_opens_the_worker_calls(http, on):
    from backend.connector import tokens as connector
    from backend.accounts import auth
    db = SessionLocal()
    access = connector.make_access(db, auth.cached_accounts(db)[0], "write", "t")
    db.close()
    wrong = on[1][:-1] + ("A" if on[1][-1] != "A" else "B")
    for headers in ({}, {"X-API-Key": "install-key"}, _bearer("install-key"), _bearer(access), _bearer(wrong), _bearer("jnw_x")):
        assert http.post("/api/worker/claim", headers=headers).status_code == 401
    assert http.post(f"/api/worker/claim?token={on[1]}").status_code == 401


def test_owner_adds_lists_and_revokes(http, test_db):
    key = {"X-API-Key": "install-key"}
    made = http.post("/api/scrape-workers", json={"name": "oracle"}, headers=key).json()
    listing = http.get("/api/scrape-workers", headers=key)
    assert {w["name"] for w in listing.json()["workers"]} == {"mac", "oracle"}
    secret = made["token"].split("_", 2)[2]
    assert secret not in listing.text and secret not in str([w.token_hash for w in test_db.query(ScrapeWorker)])
    assert http.post("/api/worker/claim", headers=_bearer(made["token"])).status_code == 200
    assert http.delete(f"/api/scrape-workers/{made['id']}", headers=key).status_code == 200
    assert http.post("/api/worker/claim", headers=_bearer(made["token"])).status_code == 401
    assert http.post("/api/scrape-workers", json={"name": "<b>"}, headers=key).status_code == 422


def test_members_cannot_manage_workers(test_db, api_client):
    from fastapi import HTTPException
    from backend.accounts.auth import require_owner
    from backend.accounts.context import use_account
    from backend.api.routes_scrape_workers import router
    for route in router.routes:
        if route.path.startswith("/scrape-workers"):
            assert require_owner in [d.call for d in route.dependant.dependencies], route.path
    member = Account(name="M", role="member", color="#fff")
    test_db.add(member)
    test_db.commit()
    with use_account(member.id), pytest.raises(HTTPException) as e:
        require_owner()
    assert e.value.status_code == 403


def test_result_over_http_and_its_limits(http, test_db, on):
    q.submit(KW)
    task = http.post("/api/worker/claim", headers=_bearer(on[1])).json()["task"]
    lease = {"task_id": task["id"], "lease_id": task["lease_id"]}
    assert http.post("/api/worker/heartbeat", json=lease, headers=_bearer(on[1])).json() == {"active": True}
    body = {**lease, "status": "ok", "stopped": "", "error": "", "pages": 1, "rows": [ROW]}
    evil = {**body, "rows": [{**ROW, "job_url": "https://evil.example/1"}]}
    bad = http.post("/api/worker/result", json=evil, headers=_bearer(on[1]))
    assert bad.status_code == 422 and "evil" not in bad.text
    big = http.post("/api/worker/result", content=b"x" * (2 * 1024 * 1024 + 1), headers=_bearer(on[1]))
    assert big.status_code == 413
    assert http.post("/api/worker/result", json=body, headers=_bearer(on[1])).status_code == 200
    assert http.post("/api/worker/result", json=body, headers=_bearer(on[1])).status_code == 409


def test_calls_are_rate_limited(http, on):
    codes = [http.post("/api/worker/claim", headers=_bearer(on[1])).status_code for _ in range(61)]
    assert codes[:60] == [200] * 60 and codes[60] == 429


# ── Postgres: the claim race ─────────────────────────────────────────────────

@pytest.mark.skipif(not os.environ.get("JN_TEST_PG_URL"), reason="set JN_TEST_PG_URL to an EMPTY throwaway Postgres")
def test_concurrent_claims_on_postgres():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.models.db import Setting
    engine = create_engine(os.environ["JN_TEST_PG_URL"], pool_size=20)
    tables = [t.__table__ for t in (Account, Setting, ScrapeWorker, ScrapeTask)]
    Account.metadata.create_all(engine, tables=tables)
    Session = sessionmaker(bind=engine)
    try:
        db = Session()
        db.add(Setting(key="scrape_workers_enabled", value="true"))
        db.commit()
        workers = [q.create_worker(db, f"w{i}")[0].id for i in range(4)]
        now = q._now()
        for _ in range(3):
            db.add(ScrapeTask(params={"max_seconds": 60}, claim_by=now + timedelta(minutes=5),
                              expires_at=now + timedelta(minutes=10)))
        db.commit()
        start, got, errors = threading.Barrier(16), [], []

        def run(worker_id):
            s = Session()
            try:
                start.wait()
                task, _ = q.claim(s, worker_id)
                if task:
                    got.append((worker_id, task["id"]))
            except Exception as e:
                errors.append(e)
            finally:
                s.close()
        threads = [threading.Thread(target=run, args=(w,)) for w in workers for _ in range(4)]   # each token 4 times
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errors
        assert len(got) == 3 == len({t for _, t in got}) == len({w for w, _ in got})
        db.close()
    finally:
        Account.metadata.drop_all(engine, tables=tables)
        engine.dispose()
