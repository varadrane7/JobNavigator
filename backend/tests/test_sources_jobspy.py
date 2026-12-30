"""Tests for sources/jobspy.py — JobSpy multi-board keyword scrape entry point."""
import pytest
from unittest.mock import AsyncMock, MagicMock


def test_sources_jobspy_exposes_run():
    """Module has a `run` function as its public entry point."""
    from backend.scraper.sources import jobspy
    assert hasattr(jobspy, "run")


@pytest.mark.asyncio
async def test_run_handles_empty_sources():
    """Search with no `sources` configured returns an error dict without raising."""
    from backend.scraper.sources.jobspy import run

    class FakeSearch:
        id = "s-1"
        name = "Empty Search"
        sources = []
        title_include_keywords = []
        title_exclude_keywords = []
        company_exclude = []
        location = None
        distance = None
        max_results = 50
        hours_old = 168
        require_salary = False

    result = await run(FakeSearch())
    assert isinstance(result, dict)
    assert "jobs_found" in result or "error" in result


def test_structured_arrangement_reads_only_tagged_boards():
    """Indeed, Glassdoor and ZipRecruiter tag remote themselves (jobspy 1.4.1); LinkedIn and Google guess."""
    from backend.scraper.sources.jobspy import _structured_arrangement

    assert _structured_arrangement({"is_remote": True}, "indeed") is True
    assert _structured_arrangement({"is_remote": True}, "glassdoor") is True
    assert _structured_arrangement({"is_remote": True}, "zip_recruiter") is True
    assert _structured_arrangement({"is_remote": True}, "linkedin") is None
    assert _structured_arrangement({"is_remote": True}, "google") is None
    # False is "not tagged remote", not "on-site"
    assert _structured_arrangement({"is_remote": False}, "indeed") is None
    assert _structured_arrangement({"is_remote": float("nan")}, "indeed") is None
    assert _structured_arrangement({"work_from_home_type": "Hybrid", "is_remote": False}, "naukri") == "Hybrid"


@pytest.mark.parametrize("raw, expected", [
    ("8,15", (8.0, 15.0)), (" 2.5 , 4 ", (2.5, 4.0)), ("", (8.0, 15.0)), (None, (8.0, 15.0)),
    ("15,8", (8.0, 15.0)), ("abc", (8.0, 15.0)), ("1,2,3", (8.0, 15.0)),
])
def test_parse_page_delay(raw, expected):
    from backend.scraper.sources.jobspy import parse_page_delay
    assert parse_page_delay(raw) == expected


def test_scrape_boards_slows_jobspys_linkedin_pages(monkeypatch, test_db):
    """jobspy's 3-7 s between LinkedIn pages got page 2 a 429."""
    import jobspy
    import jobspy.linkedin as jl
    from backend.scraper.sources import jobspy as src
    from backend.accounts.settings import set_setting
    monkeypatch.setattr(jl.LinkedIn, "delay", (3, 7))
    monkeypatch.setattr(jobspy, "scrape_jobs", lambda **kw: None)
    src.scrape_boards({"site_name": ["indeed"]})
    assert jl.LinkedIn.delay == (3, 7)               # no LinkedIn: left alone
    src.scrape_boards({"site_name": ["linkedin"]})
    assert jl.LinkedIn.delay == (8.0, 15.0)          # the default
    set_setting(test_db, "linkedin_page_delay_seconds", "10,20")
    test_db.commit()
    src.scrape_boards({"site_name": ["linkedin"]})
    assert jl.LinkedIn.delay == (10.0, 20.0)


def test_set_linkedin_page_delay_tolerates_a_jobspy_without_the_attribute(monkeypatch):
    import jobspy.linkedin as jl
    from backend.scraper.sources import jobspy as src
    monkeypatch.delattr(jl.LinkedIn, "delay")
    src._set_linkedin_page_delay()
    assert not hasattr(jl.LinkedIn, "delay")


@pytest.mark.parametrize("refusals, rows, error", [
    (3, 3, None),
    (99, 0, "429: rate-limited by the board on the first page; no jobs were kept (the next page was tried 8 times)"),
])
def test_the_server_tries_a_429_page_again(monkeypatch, test_db, refusals, rows, error):
    """LinkedIn's guest search answers 429 at random; jobspy gave up at the first one."""
    from types import SimpleNamespace as NS
    from jobspy.util import RequestsRotating
    from backend.scraper.sources import jobspy as src
    page = "".join(
        f'<div class="base-search-card" data-entity-urn="urn:li:jobPosting:{i}"><h3 class="base-search-card__title">Job {i}</h3>'
        f'<h4 class="base-search-card__subtitle">Acme</h4><span class="job-search-card__location">New York, NY</span></div>'
        for i in range(4000000100, 4000000103))
    asked, waits = [], []

    def get(self, url, **kw):
        asked.append(kw["params"]["start"])
        return NS(status_code=429 if len(asked) <= refusals else 200, text=page, url=url)
    monkeypatch.setattr(RequestsRotating, "get", get)
    monkeypatch.setattr(src.time, "sleep", waits.append)
    df = src.scrape_boards({"site_name": ["linkedin"], "search_term": "sre", "location": "NYC", "results_wanted": 30, "hours_old": 24})
    assert len(df) == rows and src._errors_of(df).get("linkedin") == error
    assert asked == [0] * (4 if rows else src.LINKEDIN_TRIES)
    assert len(waits) == len(asked) - 1 and all(14 <= w <= 35 for w in waits)
