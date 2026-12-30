"""The worker package (worker/jn_worker): page loop and polling loop, with fake HTTP."""
import json
import logging
import pathlib
import sys
import threading

import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parents[2] / "worker"
if not ROOT.is_dir():   # the backend container mounts backend/ only
    pytest.skip("worker/ is not here", allow_module_level=True)
sys.path.insert(0, str(ROOT))
from jn_worker import __main__ as cli   # noqa: E402
from jn_worker import search   # noqa: E402

TOKEN = "jnw_" + "0" * 32 + "_secret"


class Reply:
    def __init__(self, status=200, body=None, text=None):
        self.status_code, self.headers = status, {}
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        return json.loads(self.text)


def _page(first, n=10):
    return Reply(text="".join(
        f'<div class="base-search-card" data-entity-urn="urn:li:jobPosting:{i}">'
        f'<h3 class="base-search-card__title">Job {i}</h3><h4 class="base-search-card__subtitle">Acme</h4>'
        f'<span class="job-search-card__location">New York, NY</span><time datetime="2026-12-20"></time></div>'
        for i in range(first, first + n)))


class Board:
    """LinkedIn's side: one reply per page."""
    def __init__(self, *pages):
        self.pages, self.starts = list(pages), []

    def get(self, url, params):
        assert url == "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
        self.starts.append(params["start"])
        reply = self.pages.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class NoWait(threading.Event):
    """An event whose waits are recorded, not slept."""
    def __init__(self):
        super().__init__()
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.is_set()


def _run(board, stop=None, **over):
    params = {"search_term": "sre", "location": "NYC", "results_wanted": 50, "hours_old": 24, "page_delay": [8, 15], **over}
    return search.run_search(params, stop or NoWait(), session=board)


def test_rows_pages_and_the_servers_delay():
    stop, board = NoWait(), Board(_page(4000000100), _page(4000000110), _page(4000000120, 3))
    out = _run(board, stop)
    assert (out["status"], out["pages"], len(out["rows"]), board.starts) == ("ok", 3, 23, [0, 10, 20])
    assert out["rows"][0] == {"job_url": "https://www.linkedin.com/jobs/view/4000000100", "title": "Job 4000000100",
                              "company": "Acme", "location": "New York, NY, USA", "date_posted": "2026-12-20"}
    assert len(stop.waits) == 2 and all(8 <= w <= 15 for w in stop.waits)


def test_rows_pass_the_servers_schema():
    from backend.scraper.worker_queue import WorkerResult
    out = _run(Board(_page(4000000100, 4)))
    WorkerResult.model_validate_json(json.dumps({"task_id": "0" * 36, "lease_id": "x" * 20, **out}))


@pytest.mark.parametrize("reply, status", [
    (Reply(403, text=""), "blocked"), (Reply(999, text=""), "blocked"), (Reply(text="<html>sign in</html>"), "blocked"),
    (Reply(500, text=""), "error"), (requests.ConnectionError("x"), "error")])
def test_a_refusal_ends_the_search_and_keeps_the_rows(reply, status):
    board = Board(_page(4000000100), reply, _page(4000000120))
    out = _run(board)
    assert (out["status"], len(out["rows"]), len(board.starts)) == (status, 10, 2)


def test_a_429_is_tried_again_on_the_same_page():
    """LinkedIn answers 429 at random: 11 of 16 requests, mixed with good ones."""
    no, stop = Reply(429, text=""), NoWait()
    board = Board(no, no, _page(4000000100), no, _page(4000000110, 3))
    out = _run(board, stop)
    assert (out["status"], out["pages"], len(out["rows"]), board.starts) == ("ok", 2, 13, [0, 0, 0, 10, 10])
    assert all(14 <= w <= 35 for w in stop.waits[:2] + stop.waits[3:]) and 8 <= stop.waits[2] <= 15
    # eight in a row end it, with the rows so far and the count
    board = Board(_page(4000000100), *[no] * 9)
    out = _run(board)
    assert (out["status"], len(out["rows"]), len(board.starts)) == ("rate_limited", 10, 1 + search.TRIES)
    assert out["error"] == "response status code 429 after 8 tries (1 page read)"
    # so does the deadline of the task
    out = _run(Board(no), max_seconds=5)
    assert (out["status"], out["error"]) == ("rate_limited", "response status code 429 after 1 try (0 pages read)")


def test_stops_after_known_pages_and_returns_their_rows():
    known = [str(i) for i in range(4000000110, 4000000150)]
    pages = [_page(4000000100 + 10 * i) for i in range(5)]
    out = _run(Board(*pages), known_ids=known, stop_after_known_pages=2)
    assert (out["stopped"], out["pages"], len(out["rows"])) == ("known_page", 3, 30)
    out = _run(Board(*pages), known_ids=known, stop_after_known_pages=0)
    assert (out["stopped"], out["pages"]) == ("", 5)
    # one unknown job on a page starts the count again
    out = _run(Board(*pages), known_ids=[i for i in known if i != "4000000125"], stop_after_known_pages=2)
    assert out["pages"] == 5


def test_time_limit_shutdown_and_minimum_delay():
    assert _run(Board(_page(4000000100)), max_seconds=5)["stopped"] == "time_limit"
    stop = NoWait()
    stop.set()
    assert _run(Board(_page(4000000100)), stop)["stopped"] == "shutdown"
    stop = NoWait()
    _run(Board(_page(4000000100), _page(4000000110, 1)), stop, page_delay=[0, 0])
    assert stop.waits == [search.MIN_DELAY]


def test_the_search_session_has_no_proxy(monkeypatch):
    seen = {}

    def send(self, request, **kw):
        seen.update(kw, cookie=request.headers.get("Cookie"))
        raise requests.ConnectionError("x")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:1")
    monkeypatch.setattr(requests.Session, "send", send)
    assert _run(None)["status"] == "error"
    assert not seen["proxies"] and seen["cookie"] is None


# ── Configuration ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url", ["", "jobs.example.com", "http://jobs.example.com", "http://192.168.1.5", "ftp://localhost",
                                 "http://localhost.evil.example", "https://user:pw@jobs.example.com"])
def test_unsafe_server_urls_are_refused(url):
    with pytest.raises(cli.ConfigError):
        cli.server_url(url)


def test_server_urls_and_token_sources(tmp_path):
    assert cli.server_url("https://jobs.example.com/") == "https://jobs.example.com"
    assert cli.server_url("http://localhost:8000") == "http://localhost:8000"
    (tmp_path / "token").write_text(TOKEN + "\n")
    assert cli.read_token({"JN_WORKER_TOKEN_FILE": str(tmp_path / "token")}) == cli.read_token({"JN_WORKER_TOKEN": TOKEN}) == TOKEN
    with pytest.raises(cli.ConfigError):
        cli.read_token({})


# ── Polling loop ─────────────────────────────────────────────────────────────

class Http:
    """JobNavigator's side: replies per call name; stops the worker when the claims run out."""
    def __init__(self, claims, results=(), beats=()):
        self.replies = {"claim": list(claims), "result": list(results), "heartbeat": list(beats)}
        self.calls, self.worker = [], None

    def post(self, url, data, headers, timeout, allow_redirects):
        assert headers["Authorization"] == f"Bearer {TOKEN}" and TOKEN not in url and allow_redirects is False
        name = url.rsplit("/", 1)[1]
        self.calls.append((name, json.loads(data)))
        queue = self.replies[name]
        if name == "claim" and len(queue) == 1:
            self.worker.stop.set()
        reply = queue.pop(0) if queue else Reply(body={"ok": True, "active": True})
        if isinstance(reply, Exception):
            raise reply
        return reply


TASK = {"id": "t1", "lease_id": "l1", "params": {"results_wanted": 10, "hours_old": 24}}
RESULT = {"status": "ok", "stopped": "", "error": "", "pages": 1, "rows": []}
LAST = {"task": None, "poll_after": 10}


def _loop(http, run=lambda params, stop: dict(RESULT)):
    worker = cli.Worker(cli.Server("https://jn.test", TOKEN, http), run)
    worker.stop = NoWait()
    http.worker = worker
    worker.run()
    return worker


def test_loop_claims_searches_and_delivers():
    http = Http([Reply(body={"task": TASK, "poll_after": 10}), Reply(body=LAST)])
    worker = _loop(http)
    assert [c[0] for c in http.calls] == ["claim", "result", "claim"]
    assert http.calls[1][1] == {"task_id": "t1", "lease_id": "l1", **RESULT}
    assert worker.stop.waits == [10.0, 10.0]


def test_loop_backs_off_and_never_logs_the_token(caplog):
    caplog.set_level(logging.DEBUG)
    http = Http([requests.ConnectionError(TOKEN), Reply(502, text="x"), Reply(302, text=""), Reply(401, body={}),
                 Reply(text="<html>"), Reply(body=LAST)])
    waits = _loop(http).stop.waits
    assert 4 <= waits[0] <= 6 and 8 <= waits[1] <= 12 and 16 <= waits[2] <= 24 and waits[3] == cli.REFUSED_WAIT
    assert TOKEN not in caplog.text and "revoked" in caplog.text


def test_result_is_sent_again_after_an_outage_but_not_after_a_refusal():
    http = Http([Reply(body={"task": TASK}), Reply(body=LAST)], [requests.ConnectionError("x"), Reply(body={"ok": True})])
    _loop(http)
    assert [c[0] for c in http.calls] == ["claim", "result", "result", "claim"]
    http = Http([Reply(body={"task": TASK}), Reply(body=LAST)], [Reply(409, body={})])
    _loop(http)
    assert [c[0] for c in http.calls] == ["claim", "result", "claim"]


def test_a_crashed_search_is_reported():
    http = Http([Reply(body={"task": TASK}), Reply(body=LAST)])

    def crash(params, stop):
        raise RuntimeError("boom")
    _loop(http, crash)
    assert http.calls[1][1]["status"] == "error" and "boom" not in http.calls[1][1]["error"]


def test_a_lost_lease_ends_the_search(monkeypatch):
    monkeypatch.setattr(cli, "HEARTBEAT_SECONDS", 0.01)
    http = Http([Reply(body={"task": TASK}), Reply(body=LAST)], beats=[Reply(body={"active": False})])
    _loop(http, lambda params, stop: {**RESULT, "stopped": "shutdown" if stop.wait(5) else ""})
    assert [c[0] for c in http.calls][:2] == ["claim", "heartbeat"]
    assert next(b for n, b in http.calls if n == "result")["stopped"] == "shutdown"
