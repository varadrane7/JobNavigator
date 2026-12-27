"""Command line and polling loop of the scrape worker.

    python -m jn_worker run      poll the server and run its searches (the container's default)
    python -m jn_worker check    one single-page search from this machine; needs no server"""
import argparse
import json
import logging
import os
import random
import signal
import sys
import threading
from urllib.parse import urlsplit

import requests

from jn_worker.search import run_search

log = logging.getLogger("jn_worker")

HEARTBEAT_SECONDS = 30
BACKOFF_FIRST = 5
BACKOFF_MAX = 300
REFUSED_WAIT = 600          # a wrong or revoked token: asking faster does not help
DELIVERY_TRIES = 6


class ConfigError(Exception):
    pass


class Unreachable(Exception):
    """The server gave no usable answer; try again after `wait` seconds (None = back off)."""

    def __init__(self, reason: str, wait=None):
        super().__init__(reason)
        self.wait = wait


class Refused(Exception):
    """The server answered, and the same request will not be accepted later."""


def server_url(raw: str) -> str:
    url = (raw or "").strip().rstrip("/")
    parts = urlsplit(url)
    if not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ConfigError("JN_SERVER_URL must be the address of JobNavigator, like https://jobs.example.com")
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise ConfigError("JN_SERVER_URL must start with https:// (http is accepted for localhost only): "
                          "the worker token would travel unencrypted")
    return url


def read_token(env) -> str:
    path = env.get("JN_WORKER_TOKEN_FILE")
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError as e:
            raise ConfigError(f"Cannot read JN_WORKER_TOKEN_FILE: {e.strerror}") from None
    else:
        token = (env.get("JN_WORKER_TOKEN") or "").strip()
    if not token.startswith("jnw_") or not token.isascii() or any(c.isspace() for c in token):
        raise ConfigError("Set JN_WORKER_TOKEN_FILE or JN_WORKER_TOKEN to the token from Settings > Scrape workers")
    return token


class Server:
    """The three calls to JobNavigator. The token goes in the Authorization header only."""

    def __init__(self, url: str, token: str, http=None):
        self.url = url
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                        "User-Agent": "jobnavigator-worker"}
        self.http = http or requests   # a call each: the heartbeat runs in its own thread

    def post(self, name: str, body=None) -> dict:
        data = json.dumps(body or {}, ensure_ascii=False).encode()
        try:
            r = self.http.post(f"{self.url}/api/worker/{name}", data=data, headers=self.headers,
                               timeout=30, allow_redirects=False)
        except requests.RequestException as e:
            raise Unreachable(f"cannot reach the server ({type(e).__name__})") from None
        if r.status_code == 401:
            raise Unreachable("the server refused the token: is it revoked?", REFUSED_WAIT)
        if r.status_code == 429:
            retry = r.headers.get("Retry-After", "")
            raise Unreachable("the server asked to slow down", int(retry) if retry.isdigit() else 60)
        if r.status_code in (409, 413, 422):
            raise Refused(f"the server did not accept it ({r.status_code})")
        if r.status_code != 200:
            raise Unreachable(f"the server answered {r.status_code}")
        try:
            answer = r.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise Unreachable("the server's answer is not JobNavigator's: check JN_SERVER_URL")
        return answer


class Worker:
    def __init__(self, server: Server, search=run_search):
        self.server = server
        self.search = search
        self.stop = threading.Event()       # the container is stopping
        self.abort = threading.Event()      # end the current search

    def shutdown(self, *_):
        log.info("stopping")
        self.stop.set()
        self.abort.set()

    def run(self) -> None:
        failures = 0
        while not self.stop.is_set():
            try:
                answer = self.server.post("claim")
                failures = 0
                if answer.get("task"):
                    self.run_task(answer["task"])
                wait = min(BACKOFF_MAX, max(1, float(answer.get("poll_after") or 10)))
            except Unreachable as e:
                wait = e.wait or min(BACKOFF_MAX, BACKOFF_FIRST * 2 ** min(failures, 10)) * random.uniform(0.8, 1.2)
                failures += 1
                log.warning("%s; next try in %.0f s", e, wait)
            except Exception as e:   # an answer this version cannot use must not end the loop
                wait = 60
                log.error("unexpected %s: %s", type(e).__name__, e)
            self.stop.wait(wait)
        log.info("stopped")

    def run_task(self, task: dict) -> None:
        lease = {"task_id": task["id"], "lease_id": task["lease_id"]}
        params = task["params"]
        log.info("search: up to %s jobs of the last %s h", params["results_wanted"], params["hours_old"])
        self.abort.clear()
        if self.stop.is_set():
            self.abort.set()
        over = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(lease, over), daemon=True)
        beat.start()
        try:
            try:
                result = self.search(params, self.abort)
            except Exception as e:
                log.error("the search failed: %s: %s", type(e).__name__, e)
                result = {"status": "error", "stopped": "", "error": f"the worker failed ({type(e).__name__})",
                          "pages": 0, "rows": []}
            log.info("result: %s%s, %s pages, %s jobs %s", result["status"],
                     f" ({result['stopped']})" if result["stopped"] else "", result["pages"], len(result["rows"]),
                     result["error"])
            self._deliver({**lease, **result})
        finally:
            over.set()

    def _heartbeat(self, lease: dict, over: threading.Event) -> None:
        while not over.wait(HEARTBEAT_SECONDS):
            try:
                if not self.server.post("heartbeat", lease).get("active"):
                    log.info("the server no longer waits for this search")
                    self.abort.set()
                    return
            except (Unreachable, Refused) as e:
                log.warning("heartbeat: %s", e)

    def _deliver(self, body: dict) -> None:
        """The result is worth several tries: the requests behind it are spent."""
        for attempt in range(DELIVERY_TRIES):
            try:
                self.server.post("result", body)
                return
            except Refused as e:
                log.warning("result dropped: %s", e)
                return
            except Unreachable as e:
                log.warning("result not delivered: %s", e)
                if self.stop.is_set() and attempt:
                    return
                self.stop.wait(min(60, e.wait or BACKOFF_FIRST * 2 ** attempt))
        log.error("result dropped after %s tries", DELIVERY_TRIES)


def check(args) -> int:
    params = {"search_term": args.term, "location": args.location, "results_wanted": 10, "hours_old": 24,
              "page_delay": [8, 15]}
    result = run_search(params, threading.Event(), max_pages=1)
    print(f"status: {result['status']}{' - ' + result['error'] if result['error'] else ''}")
    print(f"rows: {len(result['rows'])}")
    return 0 if result["status"] == "ok" else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="jn_worker", description="JobNavigator scrape worker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="poll the server (JN_SERVER_URL, JN_WORKER_TOKEN_FILE or JN_WORKER_TOKEN)")
    one = commands.add_parser("check", help="one single-page LinkedIn search from this machine; needs no server")
    one.add_argument("--term", default="software engineer")
    one.add_argument("--location", default="United States")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if args.command == "check":
        return check(args)
    try:
        worker = Worker(Server(server_url(os.environ.get("JN_SERVER_URL", "")), read_token(os.environ)))
    except ConfigError as e:
        log.error("%s", e)
        return 2
    signal.signal(signal.SIGTERM, worker.shutdown)
    signal.signal(signal.SIGINT, worker.shutdown)
    log.info("polling %s", worker.server.url)
    worker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
