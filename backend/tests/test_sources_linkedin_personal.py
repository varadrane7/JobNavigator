"""Tests for sources/linkedin_personal.py — LinkedIn /jobs/collections/ scraper."""
import pytest


def test_sources_linkedin_personal_exposes_entry_points():
    from backend.scraper.sources import linkedin_personal
    assert hasattr(linkedin_personal, "run")
    assert hasattr(linkedin_personal, "preview")


def test_run_is_async():
    import asyncio
    from backend.scraper.sources import linkedin_personal
    assert asyncio.iscoroutinefunction(linkedin_personal.run)


def test_preview_is_async():
    import asyncio
    from backend.scraper.sources import linkedin_personal
    assert asyncio.iscoroutinefunction(linkedin_personal.preview)


class _FakeLocator:
    def __init__(self, selector, calls):
        self._selector = selector
        self._calls = calls
        self.first = self

    async def fill(self, value, **kwargs):
        self._calls.append(("fill", self._selector, value))

    async def press(self, key):
        self._calls.append(("press", self._selector, key))


class _FakePage:
    """Records locator use and fails the legacy `page.fill('#username')` path."""

    def __init__(self):
        self.calls = []

    def locator(self, selector):
        return _FakeLocator(selector, self.calls)

    async def fill(self, selector, value):
        raise AssertionError(f"page.fill({selector!r}) — the login page has no such id")

    async def click(self, selector):
        raise AssertionError(f"page.click({selector!r}) — the login page has no submit button")


@pytest.mark.asyncio
async def test_fill_login_form_uses_autocomplete_selectors(monkeypatch):
    import asyncio as _asyncio
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)
    page = _FakePage()
    await lp._fill_login_form(page, "user@example.com", "secret")

    assert page.calls == [
        ("fill", 'input[autocomplete="username"]:visible', "user@example.com"),
        ("fill", 'input[autocomplete="current-password"]:visible', "secret"),
        ("press", 'input[autocomplete="current-password"]:visible', "Enter"),
    ]
    assert _asyncio.iscoroutinefunction(lp._fill_login_form)


class _SessionPage:
    """A page whose voyager /me answer and url the test controls."""

    def __init__(self, url="https://www.linkedin.com/feed/", status=200, raises=False):
        self.url = url
        self._status = status
        self._raises = raises

    async def evaluate(self, _script):
        if self._raises:
            raise RuntimeError("page closed")
        return self._status

    async def goto(self, url, **_kw):
        self.url = url

    def locator(self, selector):
        raise AssertionError(f"locator({selector!r}) — the feed DOM is not a login signal")


class _FakeContext:
    def __init__(self, cookies=None):
        self._cookies = cookies or []

    async def cookies(self):
        return self._cookies

    async def clear_cookies(self):
        self._cookies = []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page,expected",
    [
        (_SessionPage(status=200), True),
        (_SessionPage(status=401), False),
        (_SessionPage(status=0), False),
        (_SessionPage(raises=True), False),
        (_SessionPage(url="https://www.linkedin.com/login", status=200), False),
        (_SessionPage(url="https://www.linkedin.com/checkpoint/ch/login", status=200), False),
    ],
)
async def test_is_logged_in_trusts_voyager_not_the_dom(page, expected):
    from backend.scraper.sources import linkedin_personal as lp
    assert await lp._is_logged_in(page) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,status,has_cookie,expected",
    [
        # /me refuses, but the feed loaded with the auth cookie — a live session.
        ("https://www.linkedin.com/feed/", 401, True, True),
        ("https://www.linkedin.com/mynetwork/", 0, True, True),
        # /jobs is public: a revoked `li_at` still in the jar must not pass as a session.
        ("https://www.linkedin.com/jobs/", 0, True, False),
        # No `li_at`: an anonymous visit, however the URL reads.
        ("https://www.linkedin.com/feed/", 401, False, False),
        # A signed-out URL wins even with the cookie still set.
        ("https://www.linkedin.com/login", 401, True, False),
        ("https://www.linkedin.com/uas/login?session_redirect=%2Ffeed%2F", 0, True, False),
        ("https://www.linkedin.com/authwall?trk=x", 0, True, False),
        # /me 200 is definitive regardless of surface or cookie.
        ("https://www.linkedin.com/feed/", 200, False, True),
    ],
)
async def test_is_logged_in_falls_back_to_the_auth_cookie_on_a_signed_in_surface(url, status, has_cookie, expected):
    from backend.scraper.sources import linkedin_personal as lp
    page = _SessionPage(url=url, status=status)
    ctx = _FakeContext([{"name": "li_at", "value": "x"}] if has_cookie
                       else [{"name": "JSESSIONID", "value": "y"}])
    assert await lp._is_logged_in(page, ctx) is expected


@pytest.mark.asyncio
async def test_ensure_logged_in_skips_credential_login_on_a_live_feed(monkeypatch):
    """/me 401 on a live session must not trigger a credential login: /login redirects an
    authenticated browser to the feed, so the login form's username field never renders and
    the fill times out (the reported failure)."""
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    page = _SessionPage(status=401)      # goto() lands on /feed/, /me still refuses
    ctx = _FakeContext([{"name": "li_at", "value": "x"}])
    called = {}

    async def fake_login(*_a, **_k):
        called["login"] = True
    monkeypatch.setattr(lp, "_login", fake_login)

    await lp._ensure_logged_in(page, ctx, "user@example.com", "secret")
    assert "login" not in called


@pytest.mark.asyncio
async def test_login_treats_a_fill_timeout_on_a_signed_in_page_as_success(monkeypatch):
    """The reported failure: /login is redirecting to the feed, so the username field never
    renders and the fill times out — on a session that is in fact signed in. That is a login."""
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    page = _SessionPage(url="https://www.linkedin.com/login", status=401)
    ctx = _FakeContext([{"name": "li_at", "value": "x"}])

    states = iter([False, True])          # guard sees the login page; after the failed fill, /feed
    async def fake_is_logged_in(_page, _context=None):
        return next(states)
    monkeypatch.setattr(lp, "_is_logged_in", fake_is_logged_in)

    async def fake_fill(*_a, **_k):
        raise RuntimeError("Locator.fill: Timeout 30000ms exceeded")
    monkeypatch.setattr(lp, "_fill_login_form", fake_fill)

    saved = []
    async def fake_save(_c):
        saved.append(True)
    monkeypatch.setattr(lp, "_save_cookies", fake_save)

    await lp._login(page, ctx, "user@example.com", "secret")
    assert saved == [True]


@pytest.mark.asyncio
async def test_login_reraises_a_fill_failure_when_not_signed_in(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    page = _SessionPage(url="https://www.linkedin.com/login", status=401)
    ctx = _FakeContext([{"name": "li_at", "value": "x"}])

    async def fake_is_logged_in(_page, _context=None):
        return False
    monkeypatch.setattr(lp, "_is_logged_in", fake_is_logged_in)
    fills = []

    async def fake_fill(*_a, **_k):
        fills.append(await ctx.cookies())
        raise RuntimeError("Locator.fill: Timeout 30000ms exceeded")
    monkeypatch.setattr(lp, "_fill_login_form", fake_fill)

    with pytest.raises(lp.LinkedInSessionExpiredError, match="did not show its sign-in form: sign in again"):
        await lp._login(page, ctx, "user@example.com", "secret")
    assert [len(c) for c in fills] == [1, 0]        # the second try is without the old cookies


@pytest.mark.asyncio
@pytest.mark.parametrize("offers_another", [True, False])
async def test_login_gets_past_a_page_without_the_email_field(monkeypatch, offers_another):
    """Dead cookies made /login a "Welcome back" page: the fill timed out on every run."""
    from backend.scraper.sources import linkedin_personal as lp

    page = _SessionPage(url="https://www.linkedin.com/login", status=401)
    ctx = _FakeContext([{"name": "li_at", "value": "x"}])
    chosen = []

    async def signed_out(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_is_logged_in", signed_out)

    async def choose(_page):
        chosen.append(offers_another)
        return offers_another
    monkeypatch.setattr(lp, "_choose_another_account", choose)

    async def fill(*_a, **_k):
        if not (any(chosen) or await ctx.cookies() == []):
            raise RuntimeError("Locator.fill: Timeout 10000ms exceeded")
    monkeypatch.setattr(lp, "_fill_login_form", fill)
    assert await lp._submit_login(page, ctx, "user@example.com", "secret") is True
    assert (await ctx.cookies() == []) is not offers_another


@pytest.mark.asyncio
async def test_login_skips_the_form_when_login_redirects_to_the_feed(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    page = _SessionPage(url="https://www.linkedin.com/login", status=401)

    async def _goto(_url, **_kw):
        page.url = "https://www.linkedin.com/feed/"   # LinkedIn redirects a live session
    page.goto = _goto

    ctx = _FakeContext([{"name": "li_at", "value": "x"}])
    filled, saved = [], []

    async def fake_fill(*_a, **_k):
        filled.append(True)

    async def fake_save(_c):
        saved.append(True)

    monkeypatch.setattr(lp, "_fill_login_form", fake_fill)
    monkeypatch.setattr(lp, "_save_cookies", fake_save)

    await lp._login(page, ctx, "user@example.com", "secret")
    assert filled == [] and saved == [True]


def _login_until_wait(monkeypatch, lp, page_url, wait_raises=True):
    """Shared setup for the credential-login outcome tests: fill succeeds (or not), then
    wait_for_url either passes or raises, leaving the page on `page_url`."""
    page = _SessionPage(url=page_url, status=401)
    ctx = _FakeContext([{"name": "li_at", "value": "x"}])

    async def _goto(_url, **_kw):
        page.url = page_url          # where the browser actually ends up after goto
    page.goto = _goto

    async def not_logged_in(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_is_logged_in", not_logged_in)

    async def fake_fill(*_a, **_k):
        return None

    async def fake_wait(*_a, **_k):
        if wait_raises:
            raise RuntimeError("wait_for_url timed out")

    page.wait_for_url = fake_wait
    monkeypatch.setattr(lp, "_fill_login_form", fake_fill)

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)
    return page, ctx


@pytest.mark.asyncio
async def test_login_fills_the_form_and_saves_cookies(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp
    page, ctx = _login_until_wait(monkeypatch, lp, "https://www.linkedin.com/login", wait_raises=False)
    saved = []

    async def fake_save(_c):
        saved.append(True)
    monkeypatch.setattr(lp, "_save_cookies", fake_save)

    await lp._login(page, ctx, "user@example.com", "secret")
    assert saved == [True]


@pytest.mark.asyncio
async def test_login_reports_a_security_challenge(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp
    page, ctx = _login_until_wait(monkeypatch, lp, "https://www.linkedin.com/checkpoint/challenge")
    with pytest.raises(RuntimeError, match="security challenge"):
        await lp._login(page, ctx, "user@example.com", "secret")


@pytest.mark.asyncio
async def test_login_reports_still_on_the_login_page(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp
    page, ctx = _login_until_wait(monkeypatch, lp, "https://www.linkedin.com/login")
    with pytest.raises(RuntimeError, match="Check credentials"):
        await lp._login(page, ctx, "user@example.com", "secret")


@pytest.mark.asyncio
async def test_login_reports_an_unexpected_landing(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp
    page, ctx = _login_until_wait(monkeypatch, lp, "https://www.linkedin.com/somewhere-else")
    with pytest.raises(RuntimeError, match="unexpected page"):
        await lp._login(page, ctx, "user@example.com", "secret")


@pytest.mark.asyncio
async def test_ensure_logged_in_without_credentials_asks_for_them(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def not_logged_in(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_is_logged_in", not_logged_in)

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    page = _SessionPage(url="https://www.linkedin.com/login", status=401)
    with pytest.raises(RuntimeError, match="no credentials configured"):
        await lp._ensure_logged_in(page, _FakeContext([]), "", "")


@pytest.mark.asyncio
async def test_ensure_logged_in_returns_on_a_live_session(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)
    called = []

    async def fake_login(*_a, **_k):
        called.append(True)
    monkeypatch.setattr(lp, "_login", fake_login)

    page = _SessionPage(status=200)          # /me answers 200 → live session
    await lp._ensure_logged_in(page, _FakeContext([]), "user@example.com", "secret")
    assert called == []


@pytest.mark.asyncio
async def test_has_auth_cookie_is_false_when_cookies_raise():
    from backend.scraper.sources import linkedin_personal as lp

    class _Boom:
        async def cookies(self):
            raise RuntimeError("no browser context")

    assert await lp._has_auth_cookie(_Boom()) is False


@pytest.mark.asyncio
async def test_is_logged_in_is_false_when_the_url_is_unreadable():
    from backend.scraper.sources import linkedin_personal as lp

    class _Boom:
        @property
        def url(self):
            raise RuntimeError("target closed")

        async def evaluate(self, _script):
            return 200

    assert await lp._is_logged_in(_Boom()) is False


class _TimeoutLocator:
    def __init__(self, timeouts):
        self._timeouts = timeouts
        self.first = self

    async def fill(self, _value, timeout=None):
        self._timeouts.append(timeout)

    async def press(self, _key):
        return None


class _TimeoutPage:
    def __init__(self):
        self.timeouts = []

    def locator(self, _selector):
        return _TimeoutLocator(self.timeouts)


@pytest.mark.asyncio
async def test_fill_login_form_keeps_the_full_wait_by_default(monkeypatch):
    """The manual session refresh calls it without a timeout: a slow login page gets 30 s."""
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)
    page = _TimeoutPage()
    await lp._fill_login_form(page, "user@example.com", "secret")
    assert page.timeouts == [30000, 30000]


@pytest.mark.asyncio
async def test_login_fills_with_the_short_wait(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    async def not_logged_in(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_is_logged_in", not_logged_in)

    seen = {}
    async def fake_fill(_page, _email, _password, timeout=30000):
        seen["timeout"] = timeout
        raise lp.asyncio.CancelledError("stop here")
    monkeypatch.setattr(lp, "_fill_login_form", fake_fill)

    page = _SessionPage(url="https://www.linkedin.com/login", status=401)
    with pytest.raises(lp.asyncio.CancelledError, match="stop here"):
        await lp._login(page, _FakeContext([]), "user@example.com", "secret")
    assert seen["timeout"] == 10000


@pytest.mark.asyncio
@pytest.mark.parametrize("landing", [
    "https://www.linkedin.com/authwall?trk=x",
    "https://www.linkedin.com/login?session_redirect=%2Fjobs%2Fcollections%2Frecommended",
])
async def test_scrape_collection_reports_an_expired_session(monkeypatch, landing):
    """A collection that lands on the login wall is a dead session, not 0 jobs."""
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    class _WallPage:
        url = ""

        async def goto(self, _url, **_kw):
            self.url = landing

    async def no_cards(*_a, **_k):
        raise AssertionError("cards scraped on the login wall")
    monkeypatch.setattr(lp, "_scrape_page_with_clicks", no_cards)

    with pytest.raises(lp.LinkedInSessionExpiredError, match="session expired"):
        await lp._scrape_collection(_WallPage(), "https://www.linkedin.com/jobs/collections/recommended/",
                                    "recommended")


@pytest.mark.parametrize("pages_before_hang", [0, 1])
@pytest.mark.asyncio
async def test_scrape_collection_stops_on_a_page_that_never_returns(monkeypatch, pages_before_hang):
    """A crashed browser page blocks Playwright calls forever (6.5 days on the box)."""
    import asyncio as real_asyncio
    from backend.scraper.sources import linkedin_personal as lp

    never = real_asyncio.Event()

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(lp, "PAGE_TIMEOUT", 0.05)

    class _Page:
        url = "https://www.linkedin.com/jobs/collections/recommended/"

        async def goto(self, _url, **_kw):
            return None

    async def not_limited(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_handle_rate_limit", not_limited)

    calls = []

    async def cards(*_a, **_k):
        calls.append(1)
        if len(calls) > pages_before_hang:
            await never.wait()
        return [{"job_id": str(len(calls))}]
    monkeypatch.setattr(lp, "_scrape_page_with_clicks", cards)

    if pages_before_hang == 0:
        with pytest.raises(RuntimeError, match="did not finish"):
            await lp._scrape_collection(_Page(), _Page.url, "recommended")
    else:
        jobs = await lp._scrape_collection(_Page(), _Page.url, "recommended")
        assert jobs == [{"job_id": "1"}]


@pytest.mark.parametrize("pages_before_failure", [0, 2])
@pytest.mark.asyncio
async def test_scrape_collection_keeps_its_jobs_when_a_later_page_does_not_load(monkeypatch, pages_before_failure):
    """Page 3 timed out in goto and the 48 jobs of pages 1 and 2 were lost (found=0, no error)."""
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    class _Page:
        url = "https://www.linkedin.com/jobs/collections/recommended/"
        loads = 0

        async def goto(self, _url, **_kw):
            self.loads += 1
            if self.loads > pages_before_failure:
                raise RuntimeError("Page.goto: Timeout 30000ms exceeded.\nCall log: ...")

    async def not_limited(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_handle_rate_limit", not_limited)

    async def cards(page, *_a, **_k):
        return [{"job_id": str(page.loads)}]
    monkeypatch.setattr(lp, "_scrape_page_with_clicks", cards)

    if pages_before_failure == 0:
        with pytest.raises(RuntimeError, match="Timeout 30000ms"):
            await lp._scrape_collection(_Page(), _Page.url, "recommended")
    else:
        jobs = await lp._scrape_collection(_Page(), _Page.url, "recommended")
        assert jobs == [{"job_id": "1"}, {"job_id": "2"}]


# ── Nov 2026 redesign: /jobs/ "Show all" links + search-results cards ────────

def test_collections_to_scrape_accepts_both_spellings():
    from backend.scraper.sources import linkedin_personal as lp
    assert lp._collections_to_scrape(["recommended", "top_applicant"]) == ["recommended", "top-applicant"]
    assert lp._collections_to_scrape(["top-applicant", "top_applicant"]) == ["top-applicant"]
    assert lp._collections_to_scrape([]) == ["recommended", "top-applicant"]
    assert lp._collections_to_scrape(["bogus"]) == ["recommended", "top-applicant"]


def test_seeded_linkedin_personal_search_names_known_collections():
    from backend.seed import SEED_SEARCHES
    from backend.scraper.search_modes import bad_sources, LINKEDIN_COLLECTIONS
    seeded = next(s for s in SEED_SEARCHES if s["search_mode"] == "linkedin_personal")
    assert set(seeded["sources"]) <= set(LINKEDIN_COLLECTIONS)
    assert bad_sources("linkedin_personal", ["recommended", "top_applicant"]) is None
    assert bad_sources("linkedin_personal", ["nope"]) is not None


_PREFS = ("/jobs/search-results/?origin=JobSearchOrigin_PREFERENCES_LANDING"
          "&keywords=Software%20Engineer%20OR%20Backend&geoId=103644278"
          "&originToLandingJobPostings=4300000001%2C4300000002&currentJobId=4300000001")
_TOP = ("https://www.linkedin.com/jobs/search-results/?origin=JobSearchOrigin_QUALIFICATION_LANDING"
        "&keywords=Backend%20Software%20Engineer&geoId=90000070&originToLandingJobPostings=4300000003")


def test_collection_urls_from_links_match_by_origin_and_drop_pinned_postings():
    from urllib.parse import urlsplit, parse_qs
    from backend.scraper.sources import linkedin_personal as lp
    urls = lp._collection_urls_from_links(
        ["https://www.linkedin.com/jobs/view/1/", _PREFS, _TOP, _TOP + "&x=1"], hours_old=24)
    assert set(urls) == {"recommended", "top-applicant"}
    rec = urlsplit(urls["recommended"])
    q = parse_qs(rec.query)
    assert rec.scheme == "https" and rec.netloc == "www.linkedin.com"
    assert rec.path == "/jobs/search-results/"
    assert q == {"origin": ["JobSearchOrigin_PREFERENCES_LANDING"],
                 "keywords": ["Software Engineer OR Backend"], "geoId": ["103644278"],
                 "f_TPR": ["r86400"]}
    top = parse_qs(urlsplit(urls["top-applicant"]).query)
    assert top["origin"] == ["JobSearchOrigin_QUALIFICATION_LANDING"] and "x" not in top
    assert "originToLandingJobPostings" not in top and "f_TPR" in top


def test_collection_search_url_without_hours_old_has_no_time_filter():
    from backend.scraper.sources import linkedin_personal as lp
    url = lp._collection_search_url(_TOP)
    assert "f_TPR" not in url and "originToLandingJobPostings" not in url
    assert lp._collection_search_url(url + "&start=25") == url


@pytest.mark.parametrize("lines, expected", [
    (["Software Engineer (Verified job)", "Software Engineer", "Insight Global",
      "Jersey City, NJ (On-site)", "$68/hr", "•", "4 benefits", "Actively reviewing applicants",
      "Posted 3 days ago", "3 days ago", "·", "Easy Apply"],
     {"title": "Software Engineer", "company": "Insight Global",
      "location": "Jersey City, NJ (On-site)", "salary_text": "$68/hr",
      "posted": "3 days ago", "easy_apply": True}),
    (["Full Stack Software Engineer / AI Platform / NYC (Verified job)",
      "Full Stack Software Engineer / AI Platform / NYC", "Motion Recruitment",
      "New York, NY (On-site)", "$120K/yr - $200K/yr", "Posted 3 days ago", "3 days ago"],
     {"title": "Full Stack Software Engineer / AI Platform / NYC", "company": "Motion Recruitment",
      "location": "New York, NY (On-site)", "salary_text": "$120K/yr - $200K/yr",
      "posted": "3 days ago", "easy_apply": False}),
    (["  Backend Engineer, Agent Infrastructure ", "Backend Engineer, Agent Infrastructur…", "",
      "Acme AI", "Remote"],
     {"title": "Backend Engineer, Agent Infrastructure", "company": "Acme AI",
      "location": "Remote", "salary_text": "", "posted": "", "easy_apply": False}),
    ([], {"title": "", "company": "", "location": "", "salary_text": "", "posted": "",
          "easy_apply": False}),
])
def test_parse_card_lines(lines, expected):
    from backend.scraper.sources import linkedin_personal as lp
    assert lp._parse_card_lines(lines) == expected


@pytest.mark.asyncio
async def test_scrape_collections_reports_a_missing_section(monkeypatch):
    """The collections vanished and every run said 0 jobs, no error."""
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    async def found(_page, hours_old=None):
        assert hours_old == 24
        return {"recommended": "https://www.linkedin.com/jobs/search-results/?origin=x"}
    monkeypatch.setattr(lp, "_find_collection_urls", found)
    scraped = []

    async def coll(_page, url, name, max_pages=None):
        scraped.append((name, url))
        return [{"job_id": "1"}]
    monkeypatch.setattr(lp, "_scrape_collection", coll)

    jobs, warnings = await lp._scrape_collections(object(), ["recommended", "top-applicant"], 24)
    assert jobs == [{"job_id": "1"}]
    assert scraped == [("recommended", "https://www.linkedin.com/jobs/search-results/?origin=x")]
    assert len(warnings) == 1 and warnings[0].startswith("top-applicant: no \"Show all\" link")


@pytest.mark.asyncio
async def test_scrape_collections_reports_an_empty_or_failed_collection(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    async def found(_page, hours_old=None):
        return {"recommended": "u1", "top-applicant": "u2"}
    monkeypatch.setattr(lp, "_find_collection_urls", found)

    async def coll(_page, url, name, max_pages=None):
        if name == "recommended":
            return []
        raise RuntimeError("boom")
    monkeypatch.setattr(lp, "_scrape_collection", coll)

    jobs, warnings = await lp._scrape_collections(object(), ["recommended", "top-applicant"])
    assert jobs == [] and warnings == ["recommended: no job cards found", "top-applicant: boom"]


@pytest.mark.asyncio
async def test_scrape_collections_reraises_an_expired_session(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def found(_page, hours_old=None):
        raise lp.LinkedInSessionExpiredError("LinkedIn session expired")
    monkeypatch.setattr(lp, "_find_collection_urls", found)
    with pytest.raises(lp.LinkedInSessionExpiredError):
        await lp._scrape_collections(object(), ["recommended"])


@pytest.mark.asyncio
async def test_find_collection_urls_reads_the_show_all_links(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    async def not_limited(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_handle_rate_limit", not_limited)

    class _Mouse:
        async def wheel(self, *_a):
            return None

    class _Page:
        url = ""
        mouse = _Mouse()
        visits = []

        async def goto(self, url, **_kw):
            self.visits.append(url)
            self.url = url

        async def evaluate(self, _js, *_a):
            return ["https://www.linkedin.com" + _PREFS, _TOP]

    page = _Page()
    urls = await lp._find_collection_urls(page)
    assert page.visits == ["https://www.linkedin.com/jobs/"]
    assert set(urls) == {"recommended", "top-applicant"}


class _Card:
    def __init__(self, page, job_id, text):
        self.page, self.job_id, self.text = page, job_id, text

    async def inner_text(self):
        return self.text

    async def scroll_into_view_if_needed(self):
        return None

    async def click(self):
        self.page.current = self.job_id


class _CardsPage:
    """A search-results page: two cards (each componentkey twice), a detail pane per click."""
    def __init__(self):
        self.current = None
        self.cards = {
            "4300000001": "Software Engineer (Verified job)\nSoftware Engineer\nInsight Global\n"
                          "Jersey City, NJ (On-site)\n$68/hr\nPosted 3 days ago\nEasy Apply",
            "4300000002": "Platform Engineer\nPlatform Engineer\nAcme\nNew York, NY (Hybrid)\n"
                          "$150K/yr - $180K/yr",
        }
        self.waited = []

    async def query_selector(self, sel):
        if sel == lp_card_selector():
            return True
        for job_id, text in self.cards.items():
            if f'componentkey="job-card-component-ref-{job_id}"' in sel:
                return _Card(self, job_id, text)
        return None

    async def wait_for_selector(self, sel, timeout=None):
        self.waited.append(sel)

    async def evaluate(self, js, *args):
        if args:     # the card keys
            return [f"job-card-component-ref-{i}" for i in self.cards for _ in (0, 1)]
        if "About the job" in js:
            return f"Description of job {self.current}. " * 3
        return ""


def lp_card_selector():
    from backend.scraper.sources import linkedin_personal as lp
    return lp.CARD_SELECTOR


@pytest.mark.asyncio
async def test_scrape_page_with_clicks_reads_search_results_cards(monkeypatch):
    from backend.scraper.sources import linkedin_personal as lp

    async def _no_sleep(_seconds):
        return None
    monkeypatch.setattr(lp.asyncio, "sleep", _no_sleep)

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(lp, "_scroll_job_list", nothing)

    async def not_limited(*_a, **_k):
        return False
    monkeypatch.setattr(lp, "_handle_rate_limit", not_limited)

    async def no_apply(*_a, **_k):
        return ""
    monkeypatch.setattr(lp, "_extract_apply_url", no_apply)

    page = _CardsPage()
    seen = set()
    jobs = await lp._scrape_page_with_clicks(page, seen, "recommended")

    assert [j["job_id"] for j in jobs] == ["4300000001", "4300000002"]
    first, second = jobs
    assert first["title"] == "Software Engineer" and first["company"] == "Insight Global"
    assert first["location"] == "Jersey City, NJ (On-site)" and first["easy_apply"] is True
    assert first["url"] == first["linkedin_url"] == "https://www.linkedin.com/jobs/view/4300000001/"
    assert first["salary_text"] == "$68/hr" and first["salary_min"] is None   # hourly: text only
    assert first["description"].startswith("Description of job 4300000001")
    assert second["salary_min"] == 150000 and second["salary_max"] == 180000
    assert second["description"].startswith("Description of job 4300000002")
    assert page.waited == ['[componentkey="JobDetails_AboutTheCompany_4300000001"]',
                           '[componentkey="JobDetails_AboutTheCompany_4300000002"]']
    # a card already seen on an earlier page is not scraped twice
    assert await lp._scrape_page_with_clicks(page, seen, "recommended") == []


@pytest.mark.asyncio
async def test_run_reports_a_missing_collection_as_an_error(monkeypatch, test_db):
    """Jobs from the collections that worked are kept; the missing one is the run's error.
    `test_db`: run() reads its settings and logs through SessionLocal."""
    from types import SimpleNamespace as NS
    from backend.scraper.sources import linkedin_personal as lp
    import backend.notifier.session_alerts as sa

    monkeypatch.setattr(lp, "_check_set_up", lambda *_a: None)

    class _Browser:
        async def close(self):
            return None

    class _Pw:
        async def stop(self):
            return None

    async def browser():
        return _Pw(), _Browser(), object(), object()
    monkeypatch.setattr(lp, "_get_linkedin_browser", browser)

    async def ok(*_a, **_k):
        return None
    monkeypatch.setattr(lp, "_ensure_logged_in", ok)
    monkeypatch.setattr(sa, "report_up", ok)
    monkeypatch.setattr(lp, "_save_cookies", ok)

    async def colls(_page, names, hours_old=None, max_pages=None):
        assert names == ["recommended", "top-applicant"]
        return [], ["top-applicant: no \"Show all\" link"]
    monkeypatch.setattr(lp, "_scrape_collections", colls)

    search = NS(id=None, name="LI", sources=["recommended", "top_applicant"], hours_old=24,
                title_include_keywords=[], title_exclude_keywords=[], company_exclude=[])
    monkeypatch.setattr("backend.scraper._shared.filters.build_search_exclude_sets",
                        lambda *_a: (set(), set()))
    result = await lp.run(search)
    assert result["jobs_found"] == 0
    assert result["error"] == "top-applicant: no \"Show all\" link"


def test_page_limit_defaults_and_caps():
    from backend.scraper.sources import linkedin_personal as lp
    assert lp._page_limit(None) == lp.DEFAULT_MAX_PAGES
    assert lp._page_limit(2) == 2
    assert lp._page_limit(50) == lp.MAX_PAGES_CAP
    assert lp._page_limit("x") == lp.DEFAULT_MAX_PAGES


class _EmptyStatePage:
    async def evaluate(self, script):
        return "No matching jobs found.\nSome other text"


class _NonEmptyPage:
    async def evaluate(self, script):
        return "4 results"


class _BrokenPage:
    async def evaluate(self, script):
        raise RuntimeError("page closed")


@pytest.mark.asyncio
async def test_says_no_matching_jobs_reads_linkedins_empty_state():
    from backend.scraper.sources import linkedin_personal as lp
    assert await lp._says_no_matching_jobs(_EmptyStatePage()) is True
    assert await lp._says_no_matching_jobs(_NonEmptyPage()) is False
    assert await lp._says_no_matching_jobs(_BrokenPage()) is False


# ── Refusals ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("url, state, limited", [
    ("/jobs/", {"status": 429}, True),
    ("/jobs/", {"status": 999}, True),
    ("/429", {}, True),
    ("/jobs/", {"text": "This page isn't working\nHTTP ERROR 429"}, True),
    ("/jobs/", {"title": "429 Too Many Requests"}, True),
    ("/jobs/view/4290000001/", {}, False),
    ("/jobs/", {"text": "Staff engineer $429K/yr · 429 results"}, False),
    ("/jobs/", {"title": "Section 429 Analyst | LinkedIn"}, False),
    ("/jobs/", {"text": "Too many requests? Build our rate limiter", "content": True}, False),
])
async def test_only_a_real_429_page_counts(url, state, limited):
    from backend.scraper.sources import linkedin_personal as lp

    class _Page:
        async def evaluate(self, _js):
            return {"status": 200, "title": "", "text": "", "content": False, **state}
    _Page.url = "https://www.linkedin.com" + url
    assert await lp._check_rate_limit(_Page()) is limited


@pytest.mark.parametrize("raw, plain", [
    ("Page.goto: Timeout 30000ms exceeded.\nCall log: x", "LinkedIn did not answer within 30 s. Try again later."),
    ("Page.goto: net::ERR_HTTP_RESPONSE_CODE_FAILURE at https://www.linkedin.com/jobs/", "LinkedIn answered with an error instead of a page. Try again later."),
    ("Page.goto: net::ERR_TOO_MANY_REDIRECTS at x", "LinkedIn keeps redirecting: the saved sign-in no longer works. Sign in again in Settings › LinkedIn."),
    ("Page.goto: net::ERR_NAME_NOT_RESOLVED at x", "LinkedIn could not be reached (ERR_NAME_NOT_RESOLVED). Check the server's internet connection, then try again."),
    ("boom", "boom"),
])
def test_browser_errors_become_plain_words(raw, plain):
    from backend.scraper.sources import linkedin_personal as lp
    assert lp._plain_error(RuntimeError(raw)) == plain


@pytest.fixture
def personal(monkeypatch, test_db, tmp_path):
    """run() with a browser that does nothing; the jar is in tmp_path."""
    from types import SimpleNamespace as NS
    from backend import refresh_linkedin_session as rls
    from backend.curator import li_budget
    from backend.scraper.sources import linkedin_personal as lp
    import backend.notifier.session_alerts as sa

    async def ok(*_a, **_k):
        return None
    opened = []

    async def browser():
        opened.append(1)
        return NS(stop=ok), NS(close=ok), object(), object()
    monkeypatch.setattr(rls, "jar", lambda which="mock": str(tmp_path / f"{which}.json"))
    monkeypatch.setattr(lp, "_check_set_up", lambda *_a: None)
    for name in ("_ensure_logged_in", "_save_cookies"):
        monkeypatch.setattr(lp, name, ok)
    for name in ("report_up", "report_down"):
        monkeypatch.setattr(sa, name, ok)
    monkeypatch.setattr(lp, "_get_linkedin_browser", browser)
    search = NS(id=None, name="LI", sources=["recommended"], hours_old=24, title_include_keywords=[],
                title_exclude_keywords=[], company_exclude=[])
    return NS(lp=lp, rls=rls, budget=li_budget, opened=opened, search=search)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop, signed_out", [
    ("LinkedInRateLimitError", False), ("LinkedInCheckpointError", True), ("LinkedInSessionExpiredError", True)])
async def test_a_refused_session_rests_for_every_caller_until_it_signs_in(personal, monkeypatch, stop, signed_out):
    lp, rls = personal.lp, personal.rls

    async def refused(*_a, **_k):
        raise getattr(lp, stop)("refused here")
    monkeypatch.setattr(lp, "_ensure_logged_in", refused)
    assert (await lp.run(personal.search))["error"] == "refused here"
    personal.budget.forget_process_state()                  # a release does not end it
    assert personal.budget.cooling_until("main") and not personal.budget.take("main")
    assert bool(rls.signed_out_at("main")) is signed_out
    again = await lp.run(personal.search)
    assert again["error"].startswith("skipped: LinkedIn refused this session (") and "next try after" in again["error"]
    assert len(personal.opened) == 1
    rls.record_sign_in("main", "me@x.io")
    personal.budget.clear("main")
    assert rls.signed_out_at("main") is None and personal.budget.take("main")


@pytest.mark.asyncio
async def test_a_429_part_way_keeps_the_jobs_and_ends_the_pass(personal, monkeypatch):
    lp, asked = personal.lp, []

    async def found(*_a):
        return {"recommended": "u1", "top-applicant": "u2"}
    monkeypatch.setattr(lp, "_find_collection_urls", found)

    async def coll(_page, url, *_a):
        asked.append(url)
        raise lp.LinkedInRateLimitError("LinkedIn 429 rate limit on recommended page 2.", [{"job_id": "1"}])
    monkeypatch.setattr(lp, "_scrape_collection", coll)
    jobs, warnings = await lp._scrape_collections(object(), ["recommended", "top-applicant"])
    assert jobs == [{"job_id": "1"}] and asked == ["u1"]
    assert "1 job read before that was kept. Next try after" in warnings[0]
