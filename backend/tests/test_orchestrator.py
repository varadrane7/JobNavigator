"""Tests for orchestrator.py — entry-point dispatch."""
import pytest
from unittest.mock import AsyncMock, MagicMock


def test_orchestrator_exposes_run_all():
    from backend.scraper import orchestrator
    assert hasattr(orchestrator, "run_all")


def test_orchestrator_exposes_run_search():
    from backend.scraper import orchestrator
    assert hasattr(orchestrator, "run_search")


def test_orchestrator_exposes_run_company():
    from backend.scraper import orchestrator
    assert hasattr(orchestrator, "run_company")


@pytest.mark.asyncio
async def test_run_search_dispatches_keyword(monkeypatch):
    """search_mode='keyword' routes to sources.jobspy."""
    called = {"src": None}

    async def fake_jobspy(search, proxy_url=None):
        called["src"] = "jobspy"
        return {"jobs_found": 0, "new_jobs": 0, "error": None, "duration": 0}

    monkeypatch.setattr("backend.scraper.sources.jobspy.run", fake_jobspy)

    class FakeSearch:
        id = "s-1"
        search_mode = "keyword"

    from backend.scraper.orchestrator import run_search
    await run_search(FakeSearch())
    assert called["src"] == "jobspy"


@pytest.mark.asyncio
async def test_run_search_rejects_legacy_url_mode():
    """The legacy `url` search mode was removed — it is now an unknown mode."""
    class FakeSearch:
        id = "s-1"; search_mode = "url"; direct_url = "https://example.com/jobs"

    from backend.scraper import orchestrator
    assert orchestrator._search_mode_is_valid(FakeSearch()) is False
    with pytest.raises(ValueError):
        await orchestrator.run_search(FakeSearch())


@pytest.mark.asyncio
async def test_run_search_dispatches_levelsfyi(monkeypatch):
    called = {"src": None}
    async def fake_levels(search):
        called["src"] = "levels_fyi"; return {}
    monkeypatch.setattr("backend.scraper.sources.levelsfyi.run", fake_levels)

    class FakeSearch:
        id = "s-1"; search_mode = "levels_fyi"

    from backend.scraper.orchestrator import run_search
    await run_search(FakeSearch())
    assert called["src"] == "levels_fyi"


@pytest.mark.asyncio
async def test_run_search_dispatches_linkedin_personal(monkeypatch):
    called = {"src": None}
    async def fake_li(search):
        called["src"] = "linkedin_personal"; return {}
    monkeypatch.setattr("backend.scraper.sources.linkedin_personal.run", fake_li)

    class FakeSearch:
        id = "s-1"; search_mode = "linkedin_personal"

    from backend.scraper.orchestrator import run_search
    await run_search(FakeSearch())
    assert called["src"] == "linkedin_personal"


@pytest.mark.asyncio
async def test_run_search_dispatches_jobright(monkeypatch):
    called = {"src": None}
    async def fake_jr(search):
        called["src"] = "jobright"; return {}
    monkeypatch.setattr("backend.scraper.sources.jobright.run", fake_jr)

    class FakeSearch:
        id = "s-1"; search_mode = "jobright"

    from backend.scraper.orchestrator import run_search
    await run_search(FakeSearch())
    assert called["src"] == "jobright"


@pytest.mark.asyncio
async def test_run_search_linkedin_extension_is_noop(monkeypatch):
    """linkedin_extension has no scraper — jobs arrive via POST /api/jobs/linkedin-import."""
    class FakeSearch:
        id = "s-1"; search_mode = "linkedin_extension"

    from backend.scraper.orchestrator import run_search
    result = await run_search(FakeSearch())
    # Should return without raising; result should indicate no scrape happened
    assert result is not None
    assert result.get("jobs_found", 0) == 0


@pytest.mark.asyncio
async def test_run_search_raises_on_unknown_mode():
    class FakeSearch:
        id = "s-1"; search_mode = "unknown_mode"

    from backend.scraper.orchestrator import run_search
    with pytest.raises(ValueError):
        await run_search(FakeSearch())


@pytest.mark.asyncio
async def test_run_company_delegates_to_company_pages(monkeypatch):
    called = {"name": None}

    async def fake_scrape(company, shared_browser=None):
        called["name"] = company.name
        return {"jobs_found": 0, "new_jobs": 0}

    monkeypatch.setattr(
        "backend.scraper.sources.company_pages.scrape_single_career_page",
        fake_scrape,
    )

    class FakeCompany:
        name = "Acme"
        scrape_urls = ["https://x.com"]

    from backend.scraper.orchestrator import run_company
    await run_company(FakeCompany())
    assert called["name"] == "Acme"


@pytest.mark.asyncio
async def test_run_search_cancels_a_search_that_never_returns(monkeypatch):
    """A source that hangs must fail: the scheduler runs one scrape at a time."""
    import asyncio
    from backend.scraper import orchestrator
    cancelled = []

    async def hangs(search):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    monkeypatch.setattr("backend.scraper.sources.levelsfyi.run", hangs)
    monkeypatch.setattr(orchestrator, "search_timeout_minutes", lambda: 0.001)

    class FakeSearch:
        id = "s-1"; search_mode = "levels_fyi"

    with pytest.raises(RuntimeError, match="did not finish"):
        await orchestrator.run_search(FakeSearch())
    assert cancelled == [1]


@pytest.mark.parametrize("raw, expected", [(None, 360), ("90", 90), ("0", 1), ("x", 360)])
def test_search_timeout_minutes_reads_the_environment(monkeypatch, raw, expected):
    from backend.scraper import orchestrator
    if raw is None:
        monkeypatch.delenv("JN_SEARCH_TIMEOUT_MINUTES", raising=False)
    else:
        monkeypatch.setenv("JN_SEARCH_TIMEOUT_MINUTES", raw)
    assert orchestrator.search_timeout_minutes() == expected


# ── LinkedIn guest-search cooldown ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_linkedin_cooldown_skips_the_first_search_and_waits_after_one(monkeypatch):
    from backend.scraper import orchestrator as orch
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(orch.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(orch.random, "uniform", lambda a, b: 10)
    monkeypatch.setattr(orch.time, "monotonic", lambda: 1000.0)

    await orch._linkedin_cooldown(None, 90)            # first LinkedIn search of the batch
    await orch._linkedin_cooldown(990.0, 0)            # cooldown turned off
    await orch._linkedin_cooldown(800.0, 90)           # finished long ago
    assert slept == []
    await orch._linkedin_cooldown(990.0, 90)           # finished 10 s ago: 90 + 10 jitter - 10
    assert slept == [90.0]


def test_uses_linkedin_guest_only_for_keyword_linkedin():
    from types import SimpleNamespace as NS
    from backend.scraper.orchestrator import _uses_linkedin_guest
    assert _uses_linkedin_guest(NS(subscribers=[NS(search_mode="keyword", sources=["indeed", "linkedin"])]))
    assert _uses_linkedin_guest(NS(subscribers=[NS(search_mode=None, sources=["linkedin"])]))
    assert not _uses_linkedin_guest(NS(subscribers=[NS(search_mode="keyword", sources=["indeed"])]))
    assert not _uses_linkedin_guest(NS(subscribers=[NS(search_mode="linkedin_personal",
                                                       sources=["recommended"])]))


@pytest.mark.asyncio
async def test_run_all_spaces_out_linkedin_searches(test_db, monkeypatch):
    """4 LinkedIn searches on one tick ran back to back and the 3rd/4th got 429."""
    from backend.models.db import Search
    from backend.scraper import orchestrator as orch
    import backend.scraper.sources.company_pages as cp

    for i, sources in enumerate([["linkedin"], ["indeed"], ["linkedin", "indeed"]]):
        test_db.add(Search(name=f"S{i}", active=True, search_mode="keyword", sources=sources,
                           search_term=f"term {i}", title_include_keywords=[],
                           title_exclude_keywords=[], company_exclude=[],
                           auto_scoring_depth="off"))
    test_db.commit()
    order = []

    async def fake_run_search(search, proxy_url=None, shared=None):
        order.append(("run", search.name))
        return {"jobs_found": 1, "new_jobs": 0, "error": None, "duration": 0}

    async def fake_cooldown(last_done_at, seconds):
        order.append(("cooldown", last_done_at is not None, seconds))

    async def no_companies(**_kw):
        return {}

    monkeypatch.setattr(orch, "run_search", fake_run_search)
    monkeypatch.setattr(orch, "_linkedin_cooldown", fake_cooldown)
    monkeypatch.setattr(cp, "scrape_career_pages", no_companies)

    await orch.run_all(force=True)

    cooldowns = [o for o in order if o[0] == "cooldown"]
    assert cooldowns == [("cooldown", False, 90), ("cooldown", True, 90)]
    runs = [o[1] for o in order if o[0] == "run"]
    assert sorted(runs) == ["S0", "S1", "S2"]
    # the second LinkedIn search waits right before it runs
    second = [o for o in order if o[0] == "run" and o[1] in ("S0", "S2")][1]
    assert order[order.index(second) - 1] == ("cooldown", True, 90)


@pytest.mark.asyncio
async def test_a_skipped_linkedin_search_stays_due_and_goes_first(test_db, monkeypatch):
    """One refusal made the later searches of the batch skip, stamped as if they had run."""
    from datetime import datetime, timedelta, timezone
    from backend.models.db import ScrapeLog, Search
    from backend.scraper import orchestrator as orch
    from backend.scraper._shared.linkedin_rest import SKIPPED
    import backend.scraper.sources.company_pages as cp

    old = datetime.now(timezone.utc) - timedelta(hours=30)
    for name, hours, sources in (("newer", 0, ["linkedin"]), ("oldest", 5, ["linkedin"]), ("mixed", 2, ["linkedin", "indeed"])):
        test_db.add(Search(name=name, active=True, search_mode="keyword", sources=sources, search_term=name,
                           run_interval_minutes=1440, last_run_at=old - timedelta(hours=hours), auto_scoring_depth="off"))
    test_db.commit()
    ran, resting = [], [True]

    async def fake_run_search(search, proxy_url=None, shared=None):
        ran.append(search.name)
        entry = {"seen": 0, "new": 0, **({"error": SKIPPED + "refused this server; next try after 14:30"} if resting[0] else {})}
        return {"jobs_found": 0, "new_jobs": 0, "error": None, "duration": 0, "source_breakdown": {s: dict(entry) for s in search.sources}}

    async def none(*_a, **_kw):
        return {}
    monkeypatch.setattr(orch, "run_search", fake_run_search)
    monkeypatch.setattr(orch, "_linkedin_cooldown", none)
    monkeypatch.setattr(cp, "scrape_career_pages", none)

    def stamps():
        test_db.expire_all()
        return {s.name for s in test_db.query(Search) if s.last_run_at.replace(tzinfo=timezone.utc) > old + timedelta(hours=1)}

    await orch.run_all()
    assert ran == ["oldest", "mixed", "newer"] and stamps() == {"mixed"}
    await orch.run_all()                                   # still due, but the skip is told once
    assert test_db.query(ScrapeLog).count() == 3 and stamps() == {"mixed"}
    resting[0] = False
    await orch.run_all()
    assert stamps() == {"mixed", "newer", "oldest"} and test_db.query(ScrapeLog).count() == 5
