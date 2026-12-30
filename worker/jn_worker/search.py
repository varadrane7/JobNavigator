"""One LinkedIn guest keyword search.

The requests and the card parser are python-jobspy's own; only the page loop is here, because
jobspy's cannot stop at a page of known jobs, and gives a 429 back as text. One search at a
time, the pause between pages comes from the server. A 429 comes at random, on about two requests
in three, so the same page is asked again a few times; any other refusal ends the search at once:
no proxy, no cookies, no sign-in."""
import logging
import random
import time

import requests
from bs4 import BeautifulSoup
from jobspy.linkedin import LinkedIn
from jobspy.linkedin.constant import empty_page, headers, jobs_per_page, max_results
from jobspy.model import ScraperInput
from jobspy.util import RequestsRotating, create_session

log = logging.getLogger("jn_worker")

MIN_DELAY = 3.0             # never faster than jobspy itself, whatever the server says
REFUSALS = (403, 999)       # 999 is LinkedIn's own "request denied"
TRIES = 8                   # requests for one page before a 429 ends the search
RETRY_WAIT = (6.0, 20.0)    # before the next try, on top of the page delay


def _cap(value, size):
    return " ".join(str(value).split())[:size] if value else None


def _row(job) -> dict:
    return {"job_url": job.job_url, "title": _cap(job.title, 300), "company": _cap(job.company, 200) or "",
            "location": _cap(job.location.display_location() if job.location else None, 200),
            "date_posted": job.date_posted.isoformat() if job.date_posted else None}


def _limited(tries: int, pages: int) -> str:
    """The server reads both numbers from this text (backend/scraper/sources/jobspy.py, _TRIED)."""
    return (f"response status code 429 after {tries} {'try' if tries == 1 else 'tries'} "
            f"({pages} page{'' if pages == 1 else 's'} read)")


def run_search(params: dict, stop, session=None, max_pages: int = max_results) -> dict:
    """{status, stopped, error, pages, rows} for one search; `stop` is a threading.Event that ends
    it between two requests. The rows of the pages read before a refusal are kept."""
    wanted = max(1, min(int(params["results_wanted"]), max_results))
    low, high = (float(p) for p in params["page_delay"])
    low = max(MIN_DELAY, low)
    high = max(low, high)
    known = {str(i) for i in params.get("known_ids") or []}
    stop_after = int(params.get("stop_after_known_pages") or 0)
    deadline = time.monotonic() + float(params.get("max_seconds") or 900)

    board = LinkedIn()
    board.scraper_input = ScraperInput(
        site_name="linkedin", search_term=params.get("search_term") or None, location=params.get("location") or None,
        distance=50, results_wanted=wanted, hours_old=int(params["hours_old"]) or None)
    if session is None:
        session = create_session(RequestsRotating(None, clear_cookies=True), board.scraper_input, headers)
        session.trust_env = False   # no proxy from the environment
    out = {"status": "ok", "stopped": "", "error": "", "pages": 0, "rows": []}
    seen, known_pages, start, tries = set(), 0, 0, 0

    while len(out["rows"]) < wanted and start < max_results and out["pages"] < max_pages:
        if start or tries:
            delay = random.uniform(low, high) + (random.uniform(*RETRY_WAIT) if tries else 0)
            if time.monotonic() + delay > deadline:
                if tries:       # the time ran out on a page LinkedIn kept refusing
                    out.update(status="rate_limited", error=_limited(tries, out["pages"]))
                else:
                    out["stopped"] = "time_limit"
                break
            if stop.wait(delay):
                out["stopped"] = "shutdown"
                break
        try:
            response = session.get(f"{board.base_url}/jobs-guest/jobs/api/seeMoreJobPostings/search",
                                   params={**board._search_params(), "start": start})
        except requests.RequestException as e:
            out.update(status="error", error=f"no answer from LinkedIn ({type(e).__name__})")
            break
        code = response.status_code
        if code == 429:
            tries += 1
            log.info("page %s: 429, try %s of %s", out["pages"] + 1, tries, TRIES)
            if tries < TRIES:
                continue
            out.update(status="rate_limited", error=_limited(tries, out["pages"]))
            break
        if code != 200:
            out.update(status="blocked" if code in REFUSALS else "error", error=f"response status code {code}")
            break
        tries = 0
        cards = BeautifulSoup(response.text, "html.parser").find_all(class_="base-search-card")
        if not cards:
            if response.text.strip() != empty_page:
                out.update(status="blocked", error="unexpected page with no jobs (blocked?)")
            break
        out["pages"] += 1
        ids = [str(card.get("data-entity-urn", "")).split(":")[-1] for card in cards]
        fresh = [(i, card) for i, card in dict(zip(ids, cards)).items() if i and i not in seen]
        seen.update(ids)
        for job_id, card in fresh[:wanted - len(out["rows"])]:
            try:
                out["rows"].append(_row(board._process_job(card, job_id)))
            except Exception as e:
                log.warning("skipping a card: %s", e)
        log.info("page %s: %s jobs, %s so far", out["pages"], len(cards), len(out["rows"]))
        if not fresh or len(cards) < jobs_per_page:
            break
        # The page's own rows are kept either way: the server counts them as seen.
        known_pages = known_pages + 1 if all(i in known for i in ids) else 0
        if stop_after and known_pages >= stop_after:
            out["stopped"] = "known_page"
            break
        start += jobs_per_page
    return out
