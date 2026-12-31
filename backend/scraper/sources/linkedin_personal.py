"""LinkedIn Personal source — scrapes the two /jobs/ sections "Jobs based on your preferences"
(collection "recommended") and "Jobs where you'd be a top applicant" ("top-applicant") through
their "Show all" /jobs/search-results/ links. The /jobs/collections/ pages were retired in
Nov 2026 (they show "No matching jobs found")."""
import asyncio
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from backend.models.db import SessionLocal, Job, Search, get_existing_external_ids
from backend.accounts.settings import get_setting
from backend.scraper._shared.dedup import make_external_id, make_content_hash
from backend.scraper._shared.posting_links import counts_as_new
from backend.scraper._shared.postings import resolve_short_links
from backend.scraper._shared.filters import include_hit

logger = logging.getLogger("jobnavigator.linkedin")


def cookie_path() -> str:
    """The current account's LinkedIn Personal cookie jar (MT-16): the owner keeps
    /tmp/linkedin_cookies.json, a member's is under ~/.linkedin_api/accounts/<id>/."""
    from backend.accounts.credentials import linkedin_personal_cookies
    return linkedin_personal_cookies()


NOT_SET_UP = ("LinkedIn is not set up for this account: add your LinkedIn email and "
              "password in Settings › LinkedIn")


def _check_set_up(email: str, password: str) -> None:
    """Fail before opening a browser when the account has neither a saved session nor
    credentials (T7-11: a member's copied LinkedIn Personal search on its own, empty
    LinkedIn section fails clearly; it never borrows the owner's credentials)."""
    if email and password:
        return
    import os
    if not os.path.exists(cookie_path()):
        raise RuntimeError(NOT_SET_UP)


# Delay ranges (seconds) — tuned to avoid 429s
DELAY_BETWEEN_CARDS = (1.5, 3.0)       # after clicking each card
DELAY_BEFORE_CLICK = (0.3, 0.7)        # before clicking a card
DELAY_PAGE_LOAD = (3.0, 5.0)           # after navigating to a new page
DELAY_BETWEEN_PAGES = (2.0, 4.0)       # between pagination pages
DELAY_BETWEEN_COLLECTIONS = (5.0, 8.0) # between collections
DELAY_ENRICHMENT = (5.0, 8.0)          # between enrichment page visits
DELAY_SCROLL = (1.0, 2.0)              # between scroll iterations
PAGE_TIMEOUT = 20 * 60                 # one page of 25 cards; a slow host needs 7 min

JOBS_HOME = "https://www.linkedin.com/jobs/"
# Each /jobs/ section's "Show all" link names its section in the `origin` param; its keywords
# are the user's own, so the link is read from the page rather than built here.
ALL_COLLECTIONS = {
    "recommended": "JobSearchOrigin_PREFERENCES_LANDING",
    "top-applicant": "JobSearchOrigin_QUALIFICATION_LANDING",
}
# Search-results cards: class names are hashed, the componentkey is stable (it appears twice
# per card, so cards are deduped by it).
CARD_SELECTOR = 'div[role="button"][componentkey^="job-card-component-ref-"]'
LEGACY_CARD_SELECTOR = 'a[href*="/jobs/view/"]'


def _collections_to_scrape(sources) -> list:
    """The collections a search asks for, old spellings ("top_applicant") included; all of
    them when it names none we know."""
    from backend.scraper.search_modes import LINKEDIN_COLLECTION_ALIASES
    wanted = []
    for name in sources or []:
        name = LINKEDIN_COLLECTION_ALIASES.get(name, name)
        if name in ALL_COLLECTIONS and name not in wanted:
            wanted.append(name)
    return wanted or list(ALL_COLLECTIONS)


def _collection_search_url(href: str, hours_old=None) -> str:
    """A "Show all" href as the search to paginate: without the landing's pinned postings
    (originToLandingJobPostings, currentJobId, start), with f_TPR when `hours_old` is set."""
    from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode, quote
    parts = urlsplit(urljoin(JOBS_HOME, href))
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in ("originToLandingJobPostings", "currentJobId", "start", "f_TPR")]
    if hours_old:
        query.append(("f_TPR", f"r{int(hours_old) * 3600}"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, quote_via=quote), ""))


def _collection_urls_from_links(hrefs, hours_old=None) -> dict:
    """{collection: search URL} from the /jobs/ page's links, matched by their `origin`."""
    from urllib.parse import urlsplit, parse_qs
    by_origin = {origin: name for name, origin in ALL_COLLECTIONS.items()}
    found = {}
    for href in hrefs or []:
        if "/jobs/search-results" not in (href or ""):
            continue
        origin = (parse_qs(urlsplit(href).query).get("origin") or [""])[0]
        name = by_origin.get(origin)
        if name and name not in found:
            found[name] = _collection_search_url(href, hours_old)
    return found


def _parse_card_lines(lines) -> dict:
    """A search-results card's innerText lines -> title, company, location, salary, posted,
    easy_apply. Line 0 is the title (" (Verified job)" appended on verified posts), the next
    line repeats it (sometimes cut with "…"), then company and location."""
    lines = [l.strip() for l in lines or [] if l and l.strip()]
    out = {"title": "", "company": "", "location": "", "salary_text": "", "posted": "",
           "easy_apply": False}
    if not lines:
        return out
    title = re.sub(r"\s*\(Verified job\)$", "", lines[0]).strip()
    out["title"] = title
    rest = lines[1:]
    if rest:
        repeat = rest[0].rstrip("…").rstrip(".").strip()
        if rest[0] == title or (repeat and title.startswith(repeat)):
            rest = rest[1:]
    if rest:
        out["company"] = rest[0]
    if len(rest) > 1 and "$" not in rest[1] and not rest[1].startswith("Posted"):
        out["location"] = rest[1]
    for line in lines[1:]:
        if not out["salary_text"] and re.search(r"\$\s*[\d,.]+", line):
            out["salary_text"] = line
        elif not out["posted"] and re.match(r"Posted\b", line):
            out["posted"] = line[len("Posted"):].strip()
        elif line == "Easy Apply":
            out["easy_apply"] = True
    return out


REFUSED_STATUSES = (429, 999)          # 999 is LinkedIn's own "request denied"
# The HTTP status of the loaded document, its words, and whether it shows any job or person.
_PAGE_STATE_JS = """
() => ({
  status: (performance.getEntriesByType('navigation')[0] || {}).responseStatus || 0,
  title: document.title || '',
  text: (document.body?.innerText || '').slice(0, 1000),
  content: !!document.querySelector('a[href*="/jobs/view/"], a[href*="/in/"], [componentkey^="job-card-component-ref-"]'),
})
"""
_RATE_LIMIT_TITLE = re.compile(r"(?:error )?429(?:[ :-]+too many requests)?|too many requests", re.I)
_RATE_LIMIT_TEXT = re.compile(r"\bhttp error 429\b|\berror 429\b|\b429[ :-]+too many requests\b|"
                              r"\btoo many requests\b|\brate limit exceeded\b", re.I)


async def _check_rate_limit(page) -> bool:
    """Check if LinkedIn is showing a 429 rate limit page. Returns True if rate-limited.

    The HTTP status decides. The error page's exact words count only on a page without a job or a
    person: a salary, a job id or a result count holds "429" too."""
    try:
        # LinkedIn 429 shows a specific error page or redirect
        from urllib.parse import urlsplit
        if {"429", "too-many-requests"} & set(urlsplit(page.url).path.lower().split("/")):
            return True
        state = await page.evaluate(_PAGE_STATE_JS)
        if state["status"] in REFUSED_STATUSES:
            return True
        return not state["content"] and bool(_RATE_LIMIT_TITLE.fullmatch(state["title"].strip())
                                             or _RATE_LIMIT_TEXT.search(state["text"]))
    except Exception:
        pass
    return False


class LinkedInStopError(RuntimeError):
    """LinkedIn does not serve this session any more: the run ends, and the session is left alone
    (`reason`) for a while. `jobs` holds what was read before that."""
    reason = "refused"
    signed_out = False

    def __init__(self, message: str, jobs=None):
        super().__init__(message)
        self.jobs = list(jobs or [])


class LinkedInRateLimitError(LinkedInStopError):
    """Raised when LinkedIn returns 429 and retries are exhausted."""
    reason = "rate-limited"


class LinkedInCheckpointError(LinkedInStopError):
    """Raised when LinkedIn asks for a security check at sign-in."""
    reason = "it wants a security check"
    signed_out = True


class LinkedInSessionExpiredError(LinkedInStopError):
    """Raised when a collection lands on the login wall: every later collection would too."""
    reason = "signed out"
    signed_out = True


SIGN_IN_AGAIN = "Sign in again in Settings › LinkedIn."
NO_FORM = "LinkedIn did not show its sign-in form: sign in again in Settings › LinkedIn."


def _rest_session(stop: LinkedInStopError) -> None:
    """Leave the main session alone for every caller (curator/li_budget.py), and let its Settings
    row say when LinkedIn signed it out. Never raises."""
    from backend import refresh_linkedin_session as rls
    from backend.curator import li_budget
    try:
        li_budget.cool(li_budget.MAIN, stop.reason)
        if stop.signed_out:
            rls.mark_signed_out(rls.MAIN)
    except Exception as e:
        logger.warning(f"LinkedIn cooldown not set: {e}")


def _session_rests() -> str:
    """Why this session is not asked now, or "". A run started by hand waits too, as the people
    search does: LinkedIn refuses the session, whoever asks. Signing in again ends the wait."""
    from backend.curator import li_budget
    from backend.scraper._shared.linkedin_rest import SKIPPED, clock
    entry = li_budget.cooldown(li_budget.MAIN)
    if not entry:
        return ""
    until, reason = entry
    return (f"{SKIPPED}refused this session ({reason or 'rate-limited'}); next try after {clock(until)}, "
            "or as soon as you sign in again in Settings › LinkedIn")


def _plain_error(e) -> str:
    """A browser error in words that say what to do; any other error as it is. The caller logs the original."""
    text = str(e)
    if "ERR_TOO_MANY_REDIRECTS" in text:
        return f"LinkedIn keeps redirecting: the saved sign-in no longer works. {SIGN_IN_AGAIN}"
    if "ERR_HTTP_RESPONSE_CODE_FAILURE" in text:
        return "LinkedIn answered with an error instead of a page. Try again later."
    timeout = re.search(r"Timeout (\d+)ms exceeded", text)
    if timeout:
        return f"LinkedIn did not answer within {int(timeout[1]) // 1000} s. Try again later."
    network = re.search(r"net::(ERR_\w+)", text)
    if network:
        return f"LinkedIn could not be reached ({network[1]}). Check the server's internet connection, then try again."
    return text


async def _goto(page, url: str, timeout: int = 30000) -> None:
    """page.goto, with a refusal told apart from a page that did not load: an error answer without a
    body raises in Chromium, and so does the redirect loop of dead cookies."""
    statuses = []

    def seen(response):
        try:
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                statuses.append(response.status)
        except Exception:
            pass
    listens = hasattr(page, "on")
    if listens:
        page.on("response", seen)
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    except Exception as e:
        if "ERR_TOO_MANY_REDIRECTS" in str(e):
            logger.warning(f"LinkedIn redirect loop: {e}")
            raise LinkedInSessionExpiredError(_plain_error(e)) from e
        if "ERR_HTTP_RESPONSE_CODE_FAILURE" in str(e) and statuses and statuses[-1] in REFUSED_STATUSES:
            logger.warning(f"LinkedIn answered HTTP {statuses[-1]}: {e}")
            raise LinkedInRateLimitError(f"LinkedIn rate-limited this session (HTTP {statuses[-1]}).") from e
        raise
    finally:
        if listens:
            page.remove_listener("response", seen)


async def _handle_rate_limit(page, context_msg: str = "") -> bool:
    """If rate-limited, wait progressively and return True. Returns False if not rate-limited."""
    if not await _check_rate_limit(page):
        return False
    wait_time = random.uniform(60, 120)
    logger.warning(f"LinkedIn 429 rate limit detected{' — ' + context_msg if context_msg else ''}. "
                   f"Waiting {wait_time:.0f}s before retry...")
    await asyncio.sleep(wait_time)
    return True


async def _get_linkedin_browser():
    """Launch Playwright Chromium with stealth settings + cookie persistence."""
    from playwright.async_api import async_playwright
    from backend.scraper._shared.browser import _STEALTH_ARGS, _USER_AGENT

    pw = await async_playwright().start()
    browser = await pw.chromium.launch(
        headless=True,
        args=_STEALTH_ARGS,
    )
    context = await browser.new_context(
        user_agent=_USER_AGENT,
        viewport={"width": 1280, "height": 900},
    )
    await context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )

    path = cookie_path()
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                cookies = json.load(f)
            if cookies:
                await context.add_cookies(cookies)
                logger.info("Loaded LinkedIn cookies from cache")
        except Exception as e:
            logger.warning(f"Failed to load LinkedIn cookies: {e}")

    page = await context.new_page()
    return pw, browser, context, page


# The feed is server-driven: LinkedIn renames its nav and avatar markup often, so
# a DOM probe reports "logged out" for a live session. Ask the API instead —
# voyager /me answers 200 only for a signed-in member (it can also 401 a live
# session outright, which is why _is_logged_in below does not depend on it alone).
_VOYAGER_ME_JS = """
async () => {
  const csrf = (document.cookie.match(/JSESSIONID="?([^;"]+)/) || [])[1] || '';
  try {
    const r = await fetch('https://www.linkedin.com/voyager/api/me',
                          {credentials: 'include', headers: {'csrf-token': csrf}});
    return r.status;
  } catch (e) {
    return 0;
  }
}
"""


async def _voyager_me_status(page) -> int:
    """Return the status of voyager /me for the page session. 0 means the call failed."""
    try:
        return await page.evaluate(_VOYAGER_ME_JS)
    except Exception:
        return 0


# A URL that only a signed-out visitor lands on. An anonymous /feed redirects here, so the URL
# check alone catches the common case; `li_at` (below) covers the public surfaces it does not.
_SIGNED_OUT_URLS = ("/login", "/checkpoint", "/authwall", "/signup")
# Surfaces only a session reaches, so with the cookie they count as signed in. /jobs is not one:
# LinkedIn serves public job pages there to anyone, so a revoked `li_at` still in the jar would
# pass, and every run would scrape empty collections instead of logging in again.
_SIGNED_IN_SURFACES = ("/feed", "/mynetwork")


async def _has_auth_cookie(context) -> bool:
    """`li_at` is LinkedIn's authentication cookie; without it the session is anonymous."""
    try:
        return any(c.get("name") == "li_at" and c.get("value") for c in await context.cookies())
    except Exception:
        return False


async def _is_logged_in(page, context=None) -> bool:
    """Check if the current page holds a live LinkedIn session.

    /me is definitive when it answers 200, but it can 401/403 on a live session (a cold page,
    app-level blocks), and a false negative used to send every run into a credential login that
    an already-authenticated browser redirects straight back to the feed — the fill then times
    out on a username field that never renders. So when /me refuses, a signed-in surface
    (/feed, /mynetwork) reached with the `li_at` cookie still counts as logged in."""
    try:
        url = page.url or ""
    except Exception:
        return False
    if any(part in url for part in _SIGNED_OUT_URLS):
        return False
    if await _voyager_me_status(page) == 200:
        return True
    if context is not None and await _has_auth_cookie(context):
        return any(surface in url for surface in _SIGNED_IN_SURFACES)
    return False


# The login page renders no <form>, gives each input a generated id ("«r0»"),
# localizes the submit button and keeps a second, hidden copy of every field.
# Only the autocomplete attributes are stable, so select on them and press Enter.
_LOGIN_EMAIL = 'input[autocomplete="username"]:visible'
_LOGIN_PASSWORD = 'input[autocomplete="current-password"]:visible'


async def _fill_login_form(page, email: str, password: str, timeout: int = 30000):
    """Fill the credentials on an open LinkedIn login page and submit them. `_login` and a
    refresh that reuses an existing session pass a short wait so a page redirecting to the
    feed doesn't stall; a fresh sign-in keeps the full wait for a slow login page."""
    await page.locator(_LOGIN_EMAIL).first.fill(email, timeout=timeout)
    await asyncio.sleep(random.uniform(0.5, 1.0))
    pwd = page.locator(_LOGIN_PASSWORD).first
    await pwd.fill(password, timeout=timeout)
    await asyncio.sleep(random.uniform(0.5, 1.0))
    await pwd.press("Enter")


_ANOTHER_ACCOUNT = re.compile(r"(?:sign in|log in) (?:using|with|to) (?:another|a different) account|"
                              r"use (?:another|a different) account", re.I)
_BLANK_INPUTS_JS = "() => document.querySelectorAll('input').forEach(i => { i.value = ''; i.removeAttribute('value'); })"


async def _choose_another_account(page) -> bool:
    """Leave the "Welcome back" page, which names the last account and has no email field."""
    try:
        await page.get_by_text(_ANOTHER_ACCOUNT).first.click(timeout=3000)
        return True
    except Exception:
        return False


async def _submit_login(page, context, email: str, password: str, timeout: int = 10000, which: str = "main") -> bool:
    """Fill the form of an open login page. Old cookies can make LinkedIn show a page without the
    email field: ask for another account there, else drop the cookies and load the page once more.
    False when the browser turned out to be signed in; raises when there is still no form."""
    try:
        await _fill_login_form(page, email, password, timeout=timeout)
        return True
    except Exception as e:
        # Waiting for the username field can time out because the browser is being redirected to
        # the feed (already signed in), so the form never renders. Landing on a signed-in page is
        # a login, not a failure.
        if await _is_logged_in(page, context):
            return False
        logger.warning(f"LinkedIn login form not filled: {e}")
    if await _choose_another_account(page):
        try:
            await _fill_login_form(page, email, password, timeout=timeout)
            return True
        except Exception as e:
            logger.warning(f"LinkedIn login form not filled after choosing another account: {e}")
    try:
        await context.clear_cookies()
        await _goto(page, "https://www.linkedin.com/login")
        await _fill_login_form(page, email, password, timeout=30000)
        return True
    except LinkedInStopError:
        raise
    except Exception as e:
        from backend.refresh_linkedin_session import _save_checkpoint_page
        saved = None
        try:
            await page.evaluate(_BLANK_INPUTS_JS)       # no credentials in the saved page
            saved = await _save_checkpoint_page(page, which)
        except Exception as save_err:
            logger.debug(f"LinkedIn login page not saved: {save_err}")
        logger.warning(f"LinkedIn login form not filled without cookies: {e}" + (f" Page saved to {saved}" if saved else ""))
        raise LinkedInSessionExpiredError(NO_FORM) from e


async def _save_session(context, message: str) -> None:
    """A live session found without filling the form: log why, then persist the cookies."""
    logger.info(message)
    await _save_cookies(context)


async def _login(page, context, email: str, password: str):
    """Log in to LinkedIn with credentials. Raises on CAPTCHA/challenge."""
    logger.info("Logging in to LinkedIn...")
    await _goto(page, "https://www.linkedin.com/login")
    await asyncio.sleep(random.uniform(1.5, 3.0))

    # An authenticated session redirects /login to the feed, so the username field never
    # renders; filling it would time out. Treat that redirect as the login.
    if await _is_logged_in(page, context):
        await _save_session(context, "LinkedIn already signed in — /login redirected to the feed")
        return

    if not await _submit_login(page, context, email, password):
        await _save_session(context, "LinkedIn already signed in — the login page redirected to the feed")
        return

    try:
        await page.wait_for_url(
            lambda url: "/feed" in url or "/jobs" in url or "/mynetwork" in url,
            timeout=30000,
        )
    except Exception:
        # Check for security challenge / CAPTCHA
        current_url = page.url
        if "/checkpoint" in current_url or "/challenge" in current_url:
            raise LinkedInCheckpointError(
                "LinkedIn security challenge: LinkedIn wants a code. Press Sign in for the main "
                "account in Settings › LinkedIn and enter the code it sends you."
            )
        from backend.refresh_linkedin_session import _find_pin_box
        if (await _find_pin_box(page))[1] is not None:      # the code can be asked for on /login itself
            raise LinkedInCheckpointError(
                "LinkedIn security challenge: LinkedIn wants a code. Press Sign in for the main "
                "account in Settings › LinkedIn and enter the code it sends you."
            )
        if "/login" in current_url:
            raise LinkedInSessionExpiredError(
                "LinkedIn login failed — still on login page. Check credentials."
            )
        # Might have landed on an unexpected page but still logged in
        if not await _is_logged_in(page, context):
            raise RuntimeError(f"LinkedIn login failed — landed on unexpected page: {current_url}")

    await _save_cookies(context)
    logger.info("LinkedIn login successful, cookies saved")


async def _save_cookies(context):
    """Persist browser cookies to disk for session reuse."""
    try:
        cookies = await context.cookies()
        path = cookie_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(cookies, f)
    except Exception as e:
        logger.warning(f"Failed to save LinkedIn cookies: {e}")


async def _ensure_logged_in(page, context, email: str, password: str):
    """Navigate to LinkedIn and ensure we're logged in (cookie or credential login)."""
    # Try loading feed with existing cookies
    await _goto(page, "https://www.linkedin.com/feed/")
    await asyncio.sleep(random.uniform(2.0, 3.5))

    if await _check_rate_limit(page):
        raise LinkedInRateLimitError("LinkedIn rate-limited this session (429).")

    if await _is_logged_in(page, context):
        logger.info("LinkedIn session active via cookies")
        return

    # Cookies didn't work — do credential login
    if not email or not password:
        raise LinkedInSessionExpiredError(
            "LinkedIn cookies expired and no credentials configured. "
            "Set linkedin_email and linkedin_password in Settings."
        )
    await _login(page, context, email, password)


def _parse_salary_text(text: str) -> dict:
    """Parse salary string like '$120K/yr - $180K/yr' or '$120,000/yr - $180,000/yr' into min/max ints."""
    result = {"salary_min": None, "salary_max": None, "salary_text": None}
    if not text:
        return result

    text = text.strip()
    # "$45/hr" or "$8K/mo" is not a yearly figure (the bare-number rule below would read
    # $45 as $45K); keep it as text only.
    from backend.analyzer.salary_extractor import is_non_annual
    if is_non_annual(text):
        result["salary_text"] = text
        return result
    # Match $120K, $120,000, $120000, $120.5K etc.
    amounts = []
    for m in re.finditer(r'\$([\d,]+(?:\.\d+)?)\s*([Kk])?', text):
        num = float(m.group(1).replace(",", ""))
        if m.group(2):  # K suffix
            num *= 1000
        elif num < 1000:
            # Bare number under 1000 is likely in thousands (e.g. "$120" meaning $120K)
            num *= 1000
        amounts.append(int(num))

    if amounts:
        result["salary_text"] = text
        result["salary_min"] = amounts[0]
        if len(amounts) >= 2:
            result["salary_max"] = amounts[-1]
    return result


async def _extract_detail_description(page) -> str:
    """Extract job description text from the right-side detail panel."""
    # Current layout: the expandable text box of the "About the job" section.
    try:
        text = await page.evaluate("""() => {
            const h = Array.from(document.querySelectorAll('h2'))
                .find(el => (el.innerText || '').trim() === 'About the job');
            for (let el = h; el; el = el.parentElement) {
                const box = el.querySelector('[data-testid="expandable-text-box"]');
                if (box) return box.innerText || '';
            }
            return '';
        }""")
    except Exception:
        text = ""
    if text and len(text.strip()) > 30:
        return text.strip()
    for sel in [
        '[class*="jobs-description-content__text"]',
        '[class*="jobs-description__content"]',
        '[class*="jobs-box__html-content"]',
        '.jobs-description',
        '#job-details',
    ]:
        el = await page.query_selector(sel)
        if el:
            text = (await el.inner_text()).strip()
            if text and len(text) > 30:
                return text
    return ""


async def _extract_detail_salary(page) -> str:
    """Extract salary text from the detail panel top card / insights area, since LinkedIn renders it there alongside location/workplace type with no dedicated selector."""
    # Strategy 1: specific salary selectors
    for sel in [
        '[class*="salary-main-rail"]',
        '[class*="compensation"]',
        '[class*="job-details-jobs-unified-top-card__job-insight"]',
    ]:
        els = await page.query_selector_all(sel)
        for el in els:
            text = (await el.inner_text()).strip()
            if text and "$" in text:
                # Extract just the salary line from multi-line insight text
                for line in text.split("\n"):
                    line = line.strip()
                    if "$" in line:
                        return line
    # Strategy 2: scan the entire top card for any $ amount
    for sel in [
        '[class*="jobs-unified-top-card"]',
        '[class*="job-details-jobs-unified-top-card"]',
        '[class*="top-card"]',
    ]:
        el = await page.query_selector(sel)
        if el:
            text = (await el.inner_text()).strip()
            for line in text.split("\n"):
                line = line.strip()
                if "$" in line and re.search(r'\$[\d,]+', line):
                    return line
    # Strategy 3: look for the metadata wrapper in cards (visible on the left panel)
    for sel in [
        '[class*="job-card-container__metadata-wrapper"]',
        '[class*="metadata-wrapper"]',
    ]:
        # Find the currently active/selected card
        active = await page.query_selector('[class*="job-card--active"]') or await page.query_selector('[class*="job-card-list__entity--active"]')
        if active:
            el = await active.query_selector(sel)
            if el:
                text = (await el.inner_text()).strip()
                if "$" in text:
                    return text
    return ""


async def _extract_apply_url(page, job_id: str = "") -> str:
    """Extract the external apply URL from the Apply button or embedded data; external Apply buttons are <a> tags linking to /redir/redirect/?url=..., while Easy Apply is a <button> with no href."""
    from urllib.parse import urlparse, parse_qs, unquote

    # Strategy 1: Find <a> tags whose text is "Apply" (not "Easy Apply")
    apply_url = await page.evaluate("""
    () => {
        const links = document.querySelectorAll('a');
        for (const a of links) {
            const text = (a.textContent || '').trim();
            // Match "Apply" but not "Easy Apply" or "Save & apply"
            if (text === 'Apply' || text === 'Apply now') {
                const href = a.getAttribute('href') || '';
                if (href && href.includes('/redir/redirect') || href.startsWith('http')) {
                    return href;
                }
            }
        }
        // Fallback: any <a> with href containing /redir/redirect
        for (const a of links) {
            const href = a.getAttribute('href') || '';
            if (href.includes('/redir/redirect')) {
                return href;
            }
        }
        return '';
    }
    """)

    if apply_url:
        # Parse the real URL from LinkedIn's redirect wrapper
        parsed = urlparse(apply_url)
        url_param = parse_qs(parsed.query).get("url", [])
        if url_param:
            return unquote(url_param[0])
        # If no url param but it's already external, return as-is
        apply_host = (parsed.hostname or "").lower()
        if not (apply_host == "linkedin.com" or apply_host.endswith(".linkedin.com")):
            return apply_url

    # Strategy 2: Search <code> elements (legacy LinkedIn pages)
    code_url = await _search_code_elements_for_apply_url(page, job_id)
    if code_url:
        return code_url

    return ""


async def _search_code_elements_for_apply_url(page, job_id: str = "") -> str:
    """Search <code> elements in current page DOM for JSON containing apply URL."""
    try:
        apply_url = await page.evaluate("""
        (jobId) => {
            const codes = document.querySelectorAll('code');
            for (const code of codes) {
                try {
                    const text = code.textContent;
                    if (!text || text.length < 20) continue;
                    // Quick text checks before expensive JSON parse
                    if (!text.includes('companyApplyUrl') && !text.includes('applyUrl')
                        && !text.includes('applyStarter')) continue;
                    // If we have a job ID, prefer code blocks that reference it
                    if (jobId && !text.includes(jobId)) continue;

                    const trimmed = text.trim();
                    if (!trimmed.startsWith('{') && !trimmed.startsWith('[')) continue;
                    const data = JSON.parse(trimmed);

                    function findApplyUrl(obj, depth) {
                        if (depth > 8 || !obj || typeof obj !== 'object') return null;
                        // Direct field: companyApplyUrl
                        if (typeof obj.companyApplyUrl === 'string'
                            && obj.companyApplyUrl.startsWith('http')) {
                            return obj.companyApplyUrl;
                        }
                        // Nested in applyMethod
                        if (obj.applyMethod && typeof obj.applyMethod === 'object') {
                            if (typeof obj.applyMethod.companyApplyUrl === 'string'
                                && obj.applyMethod.companyApplyUrl.startsWith('http')) {
                                return obj.applyMethod.companyApplyUrl;
                            }
                        }
                        // applyStarters array
                        if (Array.isArray(obj.applyStarters)) {
                            for (const s of obj.applyStarters) {
                                if (s && typeof s.companyApplyUrl === 'string'
                                    && s.companyApplyUrl.startsWith('http')) {
                                    return s.companyApplyUrl;
                                }
                            }
                        }
                        // applyUrl (non-LinkedIn)
                        if (typeof obj.applyUrl === 'string'
                            && obj.applyUrl.startsWith('http')
                            && !obj.applyUrl.includes('linkedin.com')) {
                            return obj.applyUrl;
                        }
                        // Recurse
                        if (Array.isArray(obj)) {
                            for (const item of obj) {
                                const found = findApplyUrl(item, depth + 1);
                                if (found) return found;
                            }
                        } else {
                            for (const key of Object.keys(obj)) {
                                const found = findApplyUrl(obj[key], depth + 1);
                                if (found) return found;
                            }
                        }
                        return null;
                    }

                    const found = findApplyUrl(data, 0);
                    if (found) return found;
                } catch(e) { /* JSON parse error or other — skip */ }
            }

            // Fallback: check <script type="application/ld+json"> for JobPosting
            const scripts = document.querySelectorAll('script[type="application/ld+json"]');
            for (const script of scripts) {
                try {
                    const data = JSON.parse(script.textContent);
                    const items = Array.isArray(data) ? data : [data];
                    for (const item of items) {
                        if (item['@type'] === 'JobPosting') {
                            if (item.url && !item.url.includes('linkedin.com'))
                                return item.url;
                        }
                    }
                } catch(e) {}
            }

            return '';
        }
        """, job_id)
        if apply_url:
            logger.debug(f"Found apply URL for job {job_id}: {apply_url[:80]}")
            return apply_url
    except Exception as e:
        logger.debug(f"Code element apply URL search failed: {e}")
    return ""


async def _enrich_apply_urls(page, jobs: list[dict]):
    """Navigate to individual job pages to backfill apply URLs, as a separate pass after all cards are collected so it doesn't break card element references during the main scrape loop."""
    needs_enrichment = [j for j in jobs if not j.get("apply_url")]
    if not needs_enrichment:
        logger.info("All jobs already have apply URLs, skipping enrichment")
        return

    logger.info(f"Enriching apply URLs for {len(needs_enrichment)} jobs via individual pages")
    enriched = 0
    rate_limit_hits = 0
    for idx, j in enumerate(needs_enrichment):
        job_id = j["job_id"]
        try:
            await _goto(page, f"https://www.linkedin.com/jobs/view/{job_id}/", timeout=15000)
            await asyncio.sleep(random.uniform(*DELAY_ENRICHMENT))

            # 429 check — abort enrichment gracefully (jobs are already collected)
            if await _handle_rate_limit(page, f"enrichment {idx+1}/{len(needs_enrichment)}"):
                rate_limit_hits += 1
                if rate_limit_hits >= 2:
                    logger.warning(f"Hit 429 twice during enrichment, skipping remaining {len(needs_enrichment) - idx} URLs")
                    raise LinkedInRateLimitError("rate-limited twice")
                await _goto(page, f"https://www.linkedin.com/jobs/view/{job_id}/", timeout=15000)
                await asyncio.sleep(random.uniform(*DELAY_ENRICHMENT))
                if await _check_rate_limit(page):
                    logger.warning(f"Still rate-limited after retry, skipping remaining {len(needs_enrichment) - idx} URLs")
                    raise LinkedInRateLimitError("still rate-limited after a retry")

            url = await _extract_apply_url(page, job_id)
            if url:
                j["apply_url"] = url
                j["url"] = url
                enriched += 1
                logger.debug(f"Enriched apply URL for {job_id}: {url[:80]}")
        except LinkedInStopError as stop:
            logger.warning(f"Apply URL enrichment ended at {idx + 1}/{len(needs_enrichment)}: {stop}")
            _rest_session(stop)
            break
        except Exception as e:
            logger.debug(f"Apply URL enrichment failed for {job_id}: {e}")

    logger.info(f"Apply URL enrichment: {enriched}/{len(needs_enrichment)} jobs enriched")


async def _scroll_job_list(page, selector: str = LEGACY_CARD_SELECTOR):
    """Scroll the left-side job list panel via mouse wheel to load lazy-rendered cards, since LinkedIn renders only ~7 initially and mouse wheel is the reliable trigger."""
    count_js = f"() => document.querySelectorAll({json.dumps(selector)}).length"
    initial_count = await page.evaluate(count_js)

    first_card = await page.query_selector(selector)
    if not first_card:
        return

    box = await first_card.bounding_box()
    if not box:
        return

    await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    prev_count = initial_count
    no_change = 0
    for i in range(20):
        await page.mouse.wheel(0, 600)
        await asyncio.sleep(random.uniform(*DELAY_SCROLL))
        cur = await page.evaluate(count_js)
        if cur > prev_count:
            prev_count = cur
            no_change = 0
        else:
            no_change += 1
            if no_change >= 3:
                break

    final_count = await page.evaluate(count_js)
    if final_count > initial_count:
        logger.info(f"Scroll loaded {final_count - initial_count} cards ({initial_count} → {final_count})")


async def _scrape_card_page(page, seen_ids: set, collection_name: str) -> list[dict]:
    """The search-results layout: read each card's text, click it, wait for the detail pane
    of that job, and read the description there."""
    await _scroll_job_list(page, CARD_SELECTOR)
    keys = await page.evaluate(
        "(sel) => Array.from(document.querySelectorAll(sel), el => el.getAttribute('componentkey'))",
        CARD_SELECTOR)
    ordered = []
    for key in keys or []:
        match = re.search(r"job-card-component-ref-(\d+)", key or "")
        if not match or match.group(1) in seen_ids:
            continue
        seen_ids.add(match.group(1))
        ordered.append((match.group(1), key))

    jobs = []
    for idx, (job_id, key) in enumerate(ordered):
        card_sel = f'div[role="button"][componentkey="{key}"]'
        try:
            card = await page.query_selector(card_sel)
            if not card:
                continue
            info = _parse_card_lines((await card.inner_text()).split("\n"))
            if not info["title"]:
                continue
            job_url = f"https://www.linkedin.com/jobs/view/{job_id}/"

            try:
                await card.scroll_into_view_if_needed()
                await asyncio.sleep(random.uniform(*DELAY_BEFORE_CLICK))
                await card.click()
                try:
                    await page.wait_for_selector(
                        f'[componentkey="JobDetails_AboutTheCompany_{job_id}"]', timeout=8000)
                except Exception:
                    pass
                await asyncio.sleep(random.uniform(*DELAY_BETWEEN_CARDS))
                if await _handle_rate_limit(page, f"card {idx+1}/{len(ordered)}"):
                    try:
                        card = await page.query_selector(card_sel)
                        if card:
                            await card.click()
                            await asyncio.sleep(random.uniform(*DELAY_BETWEEN_CARDS))
                    except Exception:
                        pass
            except Exception as click_err:
                logger.debug(f"Click failed for {job_id}: {click_err}")

            description = await _extract_detail_description(page)
            salary_text = info["salary_text"] or await _extract_detail_salary(page)
            salary_info = _parse_salary_text(salary_text)
            apply_url = await _extract_apply_url(page, job_id)

            jobs.append({
                "title": info["title"],
                "company": info["company"],
                "url": apply_url or job_url,
                "linkedin_url": job_url,
                "apply_url": apply_url,
                "location": info["location"],
                "job_id": job_id,
                "collection": collection_name,
                "description": description,
                "salary_text": salary_info["salary_text"],
                "salary_min": salary_info["salary_min"],
                "salary_max": salary_info["salary_max"],
                "easy_apply": info["easy_apply"],
            })
        except Exception as e:
            logger.debug(f"Error processing card {job_id}: {e}")
            continue
    return jobs


async def _says_no_matching_jobs(page) -> bool:
    """True when LinkedIn rendered its empty state on a collection page."""
    try:
        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    except Exception:
        return False
    return "no matching jobs found" in (text or "").lower()


async def _scrape_page_with_clicks(page, seen_ids: set, collection_name: str) -> list[dict]:
    """Extract all cards on the page by clicking each to load its detail panel for salary + description, returning fully enriched job dicts."""
    if await page.query_selector(CARD_SELECTOR):
        return await _scrape_card_page(page, seen_ids, collection_name)
    # Older layout: cards are /jobs/view/ anchors.
    await _scroll_job_list(page)

    job_links = await page.query_selector_all('a[href*="/jobs/view/"]')
    if not job_links:
        return []
    # Build ordered unique list
    ordered = []
    for link in job_links:
        try:
            href = await link.get_attribute("href") or ""
            match = re.search(r"/jobs/view/(\d+)", href)
            if not match:
                continue
            job_id = match.group(1)
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            ordered.append((job_id, link))
        except Exception:
            continue

    if not ordered:
        return []

    jobs = []
    for idx, (job_id, link) in enumerate(ordered):
        try:
            job_url = f"https://www.linkedin.com/jobs/view/{job_id}/"

            # --- Card-level extraction ---
            title = ""
            sr_span = await link.query_selector("span.sr-only")
            if sr_span:
                title = (await sr_span.inner_text()).strip()
            if not title:
                aria = await link.get_attribute("aria-label") or ""
                if aria:
                    title = aria.strip()
            if not title:
                for sel in ["h3", "h4"]:
                    el = await link.query_selector(sel)
                    if el:
                        title = (await el.inner_text()).strip()
                        if title:
                            break
            if not title:
                continue

            # Clean LinkedIn title suffixes
            title = re.sub(r'\s+with verification$', '', title, flags=re.IGNORECASE)

            company = ""
            location = ""
            card_li = await link.evaluate_handle("el => el.closest('li')")
            card_el = card_li.as_element() if card_li else None
            if card_el:
                for sel in ['[class*="subtitle"]', '[class*="company"]', '[class*="artdeco-entity-lockup__subtitle"]']:
                    el = await card_el.query_selector(sel)
                    if el:
                        company = (await el.inner_text()).strip()
                        if company:
                            break
                for sel in ['[class*="caption"]', '[class*="location"]', '[class*="artdeco-entity-lockup__caption"]']:
                    el = await card_el.query_selector(sel)
                    if el:
                        location = (await el.inner_text()).strip()
                        if location:
                            break

            # --- Click card to load detail panel ---
            try:
                await link.scroll_into_view_if_needed()
                await asyncio.sleep(random.uniform(*DELAY_BEFORE_CLICK))
                await link.click()
                # Wait for detail panel to update — watch for description element
                try:
                    await page.wait_for_selector(
                        '[class*="jobs-description-content__text"], [class*="jobs-description__content"], #job-details',
                        timeout=5000,
                    )
                except Exception:
                    pass
                await asyncio.sleep(random.uniform(*DELAY_BETWEEN_CARDS))

                # Check for 429 after loading detail
                if await _handle_rate_limit(page, f"card {idx+1}/{len(ordered)}"):
                    # After waiting, re-click to retry
                    try:
                        await link.click()
                        await asyncio.sleep(random.uniform(*DELAY_BETWEEN_CARDS))
                    except Exception:
                        pass
            except Exception as click_err:
                logger.debug(f"Click failed for {job_id}: {click_err}")

            # --- Detail panel extraction ---
            description = await _extract_detail_description(page)
            salary_text = await _extract_detail_salary(page)
            salary_info = _parse_salary_text(salary_text)
            apply_url = await _extract_apply_url(page, job_id)

            primary_url = apply_url if apply_url else job_url

            jobs.append({
                "title": title,
                "company": company,
                "url": primary_url,
                "linkedin_url": job_url,
                "apply_url": apply_url,
                "location": location,
                "job_id": job_id,
                "collection": collection_name,
                "description": description,
                "salary_text": salary_info["salary_text"],
                "salary_min": salary_info["salary_min"],
                "salary_max": salary_info["salary_max"],
            })
        except Exception as e:
            logger.debug(f"Error processing card {job_id}: {e}")
            continue

    return jobs


async def _open_page(page, page_url: str, label: str, collected: list) -> bool:
    """Load one collection page. A failed load raises when no jobs are collected yet;
    with jobs it returns False, and the caller stops and keeps them."""
    try:
        await _goto(page, page_url)
    except LinkedInStopError as stop:
        stop.jobs = list(collected)
        raise
    except Exception as e:
        if not collected:
            raise
        reason = (str(e).splitlines() or [type(e).__name__])[0]
        logger.warning(f"LinkedIn {label} did not load ({reason}), "
                       f"returning {len(collected)} jobs collected so far")
        return False
    await asyncio.sleep(random.uniform(*DELAY_PAGE_LOAD))
    return True


DEFAULT_MAX_PAGES = 4      # 25 cards a page: 100 jobs per section; every card is a click on LinkedIn
MAX_PAGES_CAP = 20


def _page_limit(max_pages) -> int:
    """Pages to read per section: the search's max_pages, else DEFAULT_MAX_PAGES, at most MAX_PAGES_CAP."""
    try:
        n = int(max_pages or DEFAULT_MAX_PAGES)
    except (TypeError, ValueError):
        n = DEFAULT_MAX_PAGES
    return max(1, min(n, MAX_PAGES_CAP))


async def _scrape_collection(page, url: str, collection_name: str,
                             max_pages: int = DEFAULT_MAX_PAGES) -> list[dict]:
    """Scrape a LinkedIn collection: paginate via ?start=N, click each card for detail panel."""
    logger.info(f"Scraping LinkedIn collection: {collection_name}")

    PAGE_SIZE = 25
    all_jobs = []
    seen_ids = set()

    for page_num in range(_page_limit(max_pages)):
        start = page_num * PAGE_SIZE
        page_url = f"{url}?start={start}" if "?" not in url else f"{url}&start={start}"
        logger.info(f"Loading {collection_name} page {page_num + 1} (start={start})")

        if not await _open_page(page, page_url, f"{collection_name} page {page_num + 1}", all_jobs):
            break

        # A session that died mid-run lands on the login wall: say so instead of reporting 0 jobs.
        if any(part in (page.url or "") for part in _SIGNED_OUT_URLS):
            raise LinkedInSessionExpiredError(
                f"LinkedIn session expired — {collection_name} redirected to the login page. {SIGN_IN_AGAIN}",
                all_jobs)

        if await _handle_rate_limit(page, f"page {page_num + 1}"):
            if not await _open_page(page, page_url, f"{collection_name} page {page_num + 1}", all_jobs):
                break
            if await _check_rate_limit(page):
                # The caller keeps the jobs, reports the error and leaves the session alone
                raise LinkedInRateLimitError(
                    f"LinkedIn 429 rate limit on {collection_name} page {page_num + 1}.", all_jobs)

        try:
            page_jobs = await asyncio.wait_for(
                _scrape_page_with_clicks(page, seen_ids, collection_name), PAGE_TIMEOUT)
        except asyncio.TimeoutError:
            # Playwright calls on a crashed page (mouse.wheel, evaluate) never return.
            message = (f"LinkedIn {collection_name} page {page_num + 1} did not finish in "
                       f"{PAGE_TIMEOUT // 60} min (the browser page stopped responding)")
            if not all_jobs:
                raise RuntimeError(message) from None
            logger.warning(f"{message}, returning {len(all_jobs)} jobs collected so far")
            break
        logger.info(f"Page {page_num + 1}: {len(page_jobs)} new jobs")

        if not page_jobs:
            if not all_jobs and await _says_no_matching_jobs(page):
                logger.warning(
                    f"LinkedIn: the '{collection_name}' collection has no matching jobs for this "
                    "account (LinkedIn says: No matching jobs found)")
            logger.info(f"No new jobs on page {page_num + 1}, stopping pagination")
            break

        all_jobs.extend(page_jobs)

        if (page_num + 1) % 3 == 0:
            logger.info(f"Progress: {len(all_jobs)} total jobs from {collection_name}")

        await asyncio.sleep(random.uniform(*DELAY_BETWEEN_PAGES))

    logger.info(f"Extracted {len(all_jobs)} jobs from {collection_name}")
    return all_jobs


async def _find_collection_urls(page, hours_old=None) -> dict:
    """Open /jobs/ and read the sections' "Show all" links ({collection: search URL})."""
    await _goto(page, JOBS_HOME)
    await asyncio.sleep(random.uniform(*DELAY_PAGE_LOAD))
    if any(part in (page.url or "") for part in _SIGNED_OUT_URLS):
        raise LinkedInSessionExpiredError("LinkedIn session expired — /jobs/ redirected to the login page. " + SIGN_IN_AGAIN)
    if await _handle_rate_limit(page, "jobs home"):
        await _goto(page, JOBS_HOME)
        await asyncio.sleep(random.uniform(*DELAY_PAGE_LOAD))
        if await _check_rate_limit(page):
            raise LinkedInRateLimitError("LinkedIn 429 rate limit on /jobs/.")
    links_js = ("() => Array.from(document.querySelectorAll('a[href*=\"/jobs/search-results\"]'),"
                " a => a.href)")
    found = {}
    for attempt in range(4):
        found = _collection_urls_from_links(await page.evaluate(links_js), hours_old)
        if len(found) == len(ALL_COLLECTIONS):
            break
        # The sections below the fold render on scroll.
        await page.mouse.wheel(0, 1500)
        await asyncio.sleep(random.uniform(*DELAY_SCROLL))
    return found


def _after_a_stop(jobs: int) -> str:
    """What a rate limit left, and when LinkedIn is asked again."""
    from backend.curator import li_budget
    from backend.scraper._shared.linkedin_rest import clock
    kept = f"{jobs} job{'' if jobs == 1 else 's'} read before that {'was' if jobs == 1 else 'were'} kept." if jobs else "No jobs were read."
    until = li_budget.cooling_until(li_budget.MAIN)
    return kept + (f" Next try after {clock(until)}." if until else "")


async def _scrape_collections(page, names: list, hours_old=None,
                              max_pages: int = DEFAULT_MAX_PAGES) -> tuple[list, list]:
    """Scrape each named collection; returns (jobs, warnings). A collection that cannot be
    found or loaded, or holds no cards, is a warning; an expired session raises, with the jobs
    read before that. A rate limit is a warning too, and ends the pass: both rest the session."""
    warnings = []
    all_jobs = []
    try:
        urls = await _find_collection_urls(page, hours_old)
    except LinkedInSessionExpiredError as stop:
        _rest_session(stop)
        raise
    except LinkedInRateLimitError as stop:
        _rest_session(stop)
        logger.warning(str(stop))
        return [], [f"{stop} {_after_a_stop(0)}"]
    except Exception as e:
        logger.warning(f"LinkedIn /jobs/ did not load: {e}")
        return [], [f"LinkedIn /jobs/ did not load: {(_plain_error(e).splitlines() or [type(e).__name__])[0]}"]
    scraped = 0
    for coll_name in names:
        url = urls.get(coll_name)
        if not url:
            msg = (f"{coll_name}: no \"Show all\" link for this section on linkedin.com/jobs/ "
                   f"(LinkedIn layout changed?), skipped")
            logger.warning(f"LinkedIn {msg}")
            warnings.append(msg)
            continue
        if scraped:
            await asyncio.sleep(random.uniform(*DELAY_BETWEEN_COLLECTIONS))
        scraped += 1
        try:
            coll_jobs = await _scrape_collection(page, url, coll_name, max_pages)
        except LinkedInSessionExpiredError as stop:
            _rest_session(stop)
            stop.jobs = all_jobs + stop.jobs
            raise
        except LinkedInRateLimitError as stop:
            _rest_session(stop)
            all_jobs.extend(stop.jobs)
            logger.warning(f"{coll_name}: {stop} Stopping with {len(all_jobs)} jobs")
            warnings.append(f"{coll_name}: {stop} {_after_a_stop(len(all_jobs))}")
            break
        except Exception as coll_err:
            logger.warning(f"Collection scrape error (continuing): {coll_name}: {coll_err}")
            warnings.append(f"{coll_name}: {_plain_error(coll_err)}")
            continue
        if not coll_jobs:
            warnings.append(f"{coll_name}: no job cards found")
        all_jobs.extend(coll_jobs)
    return all_jobs, warnings


async def run(search: Search) -> dict:
    """Main entry point for linkedin_personal search mode. Scrape collections and save to DB."""
    start_time = time.time()

    pw = None
    browser = None
    context = None
    try:
        db_settings = SessionLocal()
        try:
            email = get_setting(db_settings, "linkedin_email", "")
            password = get_setting(db_settings, "linkedin_password", "")
        finally:
            db_settings.close()
        _check_set_up(email, password)
        rests = _session_rests()
        if rests:
            logger.info(f"LinkedIn personal '{search.name}' {rests}")
            return {"jobs_found": 0, "new_jobs": 0, "error": rests, "duration": time.time() - start_time}

        collections_to_scrape = _collections_to_scrape(search.sources)

        pw, browser, context, page = await _get_linkedin_browser()
        from backend.notifier import session_alerts
        try:
            await _ensure_logged_in(page, context, email, password)
        except Exception as login_err:
            if isinstance(login_err, LinkedInStopError):
                _rest_session(login_err)
            if session_alerts.looks_like_auth(login_err):     # a timeout or a network error is not a sign-out
                await session_alerts.report_down("linkedin_main", str(login_err))
            raise
        await session_alerts.report_up("linkedin_main")
        from backend import refresh_linkedin_session as rls
        rls.mark_signed_out(rls.MAIN, False)

        # Scrape each collection (errors per collection are non-fatal, but reported)
        try:
            all_jobs, coll_warnings = await _scrape_collections(
                page, collections_to_scrape, getattr(search, "hours_old", None),
                getattr(search, "max_pages", None))
        except LinkedInSessionExpiredError as expired:
            await session_alerts.report_down("linkedin_main", str(expired))
            if not expired.jobs:
                raise
            all_jobs, coll_warnings = expired.jobs, [str(expired)]

        # Deduplicate by job_id across collections
        seen_ids = set()
        unique_jobs = []
        for j in all_jobs:
            if j["job_id"] not in seen_ids:
                seen_ids.add(j["job_id"])
                unique_jobs.append(j)

        # Apply search-level + global title filters
        from backend.models.db import get_global_title_exclude
        _gte_db = SessionLocal()
        try:
            _global_title_excl = get_global_title_exclude(_gte_db)
        finally:
            _gte_db.close()
        include_kw = search.title_include_keywords or []
        exclude_kw = list(set((search.title_exclude_keywords or []) + _global_title_excl))
        kept_jobs = []
        for j in unique_jobs:
            title_lower = j["title"].lower()
            if include_kw and not any(include_hit(kw, title_lower) for kw in include_kw):
                continue
            if exclude_kw and any(re.search(r'\b' + re.escape(kw) + r'\b', title_lower) for kw in exclude_kw):
                continue
            kept_jobs.append(j)

        # Company exclude (global + per-search + active companies if flag on)
        db_excl = SessionLocal()
        try:
            from backend.scraper._shared.filters import build_search_exclude_sets
            global_exclude_set, search_exclude_set = build_search_exclude_sets(db_excl, search)
            if global_exclude_set or search_exclude_set:
                before = len(kept_jobs)
                kept_jobs = [
                    j for j in kept_jobs
                    if (j.get("company") or "").lower() not in global_exclude_set
                    and (j.get("company") or "").lower() not in search_exclude_set
                ]
                if len(kept_jobs) < before:
                    logger.info(f"LinkedIn: company exclude removed {before - len(kept_jobs)} jobs")
        finally:
            db_excl.close()

        jobs_found = len(kept_jobs)

        # Enrich apply URLs — only for kept jobs, after all filtering (non-fatal)
        if kept_jobs:
            try:
                await _enrich_apply_urls(page, kept_jobs)
            except Exception as enrich_err:
                logger.warning(f"Apply URL enrichment error (continuing): {enrich_err}")

        # Save to DB
        db = SessionLocal()
        new_jobs = 0
        try:
            existing_ids = get_existing_external_ids(db)
            # Load existing LinkedIn job IDs to skip jobs already imported via extension
            existing_li_ids = {r[0] for r in db.query(Job.linkedin_job_id).filter(Job.linkedin_job_id != None).all()}

            # The loop below writes rows; H-1B lookups for the new jobs happen before it (S2-01).
            from backend.scraper._shared.analysis import prefetch_h1b
            await prefetch_h1b([
                j["company"] for j in kept_jobs
                if not (j.get("job_id") and j["job_id"] in existing_li_ids)
                and make_external_id(j["company"], j["title"], j.get("apply_url") or j["url"]) not in existing_ids
            ])

            landed = await resolve_short_links([j.get("apply_url") or j["url"] for j in kept_jobs])
            for j in kept_jobs:
                # Use apply URL (company career page) as primary, LinkedIn URL as fallback
                job_url = j.get("apply_url") or j["url"]
                linkedin_url = j.get("linkedin_url") or j["url"]

                li_id = j.get("job_id") or ""
                if li_id and li_id in existing_li_ids:
                    continue

                ext_id = make_external_id(j["company"], j["title"], job_url)
                if ext_id in existing_ids:
                    continue
                # Also check LinkedIn URL to avoid duplicates across URL formats
                if job_url != linkedin_url:
                    alt_id = make_external_id(j["company"], j["title"], linkedin_url)
                    if alt_id in existing_ids:
                        continue

                content_hash = make_content_hash(j["company"], j["title"])

                job = Job(
                    external_id=ext_id,
                    content_hash=content_hash,
                    linkedin_job_id=li_id or None,
                    company=j["company"],
                    title=j["title"],
                    url=job_url,
                    apply_url=landed.get(job_url),
                    source="linkedin_personal",
                    search_id=search.id,
                    location=j.get("location") or None,
                    description=j.get("description") or None,
                    status="new",
                    seen=False,
                    saved=False,
                )

                # Salary from LinkedIn card/detail
                if j.get("salary_min"):
                    job.salary_min = j["salary_min"]
                    job.salary_source = "posting"
                if j.get("salary_max"):
                    job.salary_max = j["salary_max"]
                    job.salary_source = "posting"

                # H-1B check + language check + salary extraction
                try:
                    from backend.analyzer.h1b_checker import check_job_h1b
                    from backend.analyzer.salary_extractor import apply_salary_to_job
                    from backend.analyzer.work_arrangement import apply_arrangement_to_job
                    from backend.analyzer.location import apply_location_to_job
                    await check_job_h1b(job, db)
                    from backend.models.db import find_company_by_name
                    company_obj = find_company_by_name(db, j["company"])
                    apply_salary_to_job(job, getattr(job, "_h1b_median", None))
                    apply_arrangement_to_job(job)
                    apply_location_to_job(job)
                except Exception as e:
                    logger.warning(f"Inline analysis failed for {j['title']}: {e}")

                if job.h1b_jd_flag:
                    _phrase = getattr(job, "_h1b_matched_phrase", None) or "?"
                    logger.info(f"Skipping job (body exclusion): {j['title']} @ {job.company or j.get('company') or '?'} — matched phrase: {_phrase!r}")
                    continue

                # Use savepoint so one duplicate doesn't kill the whole batch
                try:
                    with db.begin_nested():
                        db.add(job)
                        db.flush()
                    new_jobs += counts_as_new(job)
                    existing_ids.add(ext_id)
                except IntegrityError:
                    logger.debug(f"Duplicate external_id for '{j['title']}' at {j.get('company')}, skipping")
                    continue
                except Exception as e:
                    logger.warning(f"Insert failed for '{j['title']}' at {j.get('company')} ({job_url}): {e}")
                    continue

            # Update last_run_at
            search_obj = db.query(Search).filter(Search.id == search.id).first()
            if search_obj:
                search_obj.last_run_at = datetime.now(timezone.utc)

            db.commit()
        finally:
            db.close()

        # Save cookies on success
        await _save_cookies(context)

        duration = time.time() - start_time
        from backend.activity import log_activity
        log_activity("scrape", f"LinkedIn personal '{search.name}': {new_jobs} new / {jobs_found} found in {duration:.1f}s")

        # A collection that could not be found or loaded is not a quiet 0 (Nov 2026 redesign).
        error = "; ".join(coll_warnings) or None
        return {"jobs_found": jobs_found, "new_jobs": new_jobs, "error": error, "duration": duration}

    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"LinkedIn personal scrape failed for '{search.name}': {e}")
        from backend.activity import log_activity
        log_activity("scrape", f"LinkedIn personal '{search.name}' failed: {_plain_error(e)}")
        return {"jobs_found": 0, "new_jobs": 0, "error": _plain_error(e), "duration": duration}
    finally:
        if browser:
            await browser.close()
        if pw:
            await pw.stop()


async def preview(search, db) -> dict:
    """Test endpoint handler — scrape collections, apply filters, enrich URLs, and return partial results with warnings if a stage fails rather than discarding earlier results."""
    import time as _time
    start = _time.time()

    pw = None
    browser = None
    context = None
    page = None
    all_jobs = []
    warnings = []
    collections_to_scrape = []

    # --- Phase 1: Browser setup + login ---
    try:
        email = get_setting(db, "linkedin_email", "")
        password = get_setting(db, "linkedin_password", "")
        _check_set_up(email, password)

        collections_to_scrape = _collections_to_scrape(search.sources)
        rests = _session_rests()
        if rests:
            raise RuntimeError(rests)

        pw, browser, context, page = await _get_linkedin_browser()
        await _ensure_logged_in(page, context, email, password)
    except Exception as e:
        # Login failure is fatal — no partial results possible
        logger.warning(f"LinkedIn personal test of '{search.name}' stopped: {e}")
        if isinstance(e, LinkedInStopError):
            _rest_session(e)
        if browser:
            await browser.close()
        if pw:
            await pw.stop()
        return {
            "search_name": search.name,
            "error": _plain_error(e),
            "config": {"mode": "linkedin_personal", "collections": collections_to_scrape},
        }

    # --- Phase 2: Scrape collections (errors are non-fatal per collection) ---
    try:
        try:
            coll_jobs, coll_warnings = await _scrape_collections(
                page, collections_to_scrape, getattr(search, "hours_old", None),
                getattr(search, "max_pages", None))
            all_jobs.extend(coll_jobs)
            warnings.extend(coll_warnings)
        except LinkedInSessionExpiredError as expired:
            all_jobs.extend(expired.jobs)
            warnings.append(str(expired))

        await _save_cookies(context)

        # --- Phase 3: Filtering ---
        seen_ids = set()
        unique_jobs = []
        for j in all_jobs:
            if j["job_id"] not in seen_ids:
                seen_ids.add(j["job_id"])
                unique_jobs.append(j)

        raw_count = len(unique_jobs)
        from backend.models.db import get_global_title_exclude
        _global_title_excl = get_global_title_exclude(db)
        include_kw = search.title_include_keywords or []
        exclude_kw = list(set((search.title_exclude_keywords or []) + _global_title_excl))

        global_exclude_raw = get_setting(db, "company_exclude_global")
        global_exclude = json.loads(global_exclude_raw) if global_exclude_raw else []
        global_exclude_set = {e.lower() for e in global_exclude}
        search_exclude = [e.lower() for e in (search.company_exclude or [])]
        search_exclude_set = set(search_exclude)
        all_exclude = list(global_exclude_set | search_exclude_set)

        body_raw = get_setting(db, "body_exclusion_phrases")
        body_phrases = []
        if body_raw:
            try:
                body_phrases = json.loads(body_raw)
            except json.JSONDecodeError:
                pass

        from collections import Counter
        collection_counts = Counter(j["collection"] for j in unique_jobs) if unique_jobs else Counter()
        company_counts = Counter(j["company"] for j in unique_jobs if j.get("company"))
        company_breakdown = dict(company_counts.most_common(20))

        kept_jobs = []
        results = []
        for j in unique_jobs:
            title = j["title"]
            title_lower = title.lower()
            kept = True
            reason = None

            if include_kw and not any(include_hit(kw, title_lower) for kw in include_kw):
                kept = False
                reason = f"No match for: {', '.join(include_kw)}"
            if kept and exclude_kw:
                matched = [kw for kw in exclude_kw if re.search(r'\b' + re.escape(kw) + r'\b', title_lower)]
                if matched:
                    kept = False
                    reason = f"Excluded by: {', '.join(matched)}"
            if kept and (global_exclude_set or search_exclude_set):
                company_lower = (j.get("company") or "").lower()
                if company_lower in global_exclude_set:
                    kept = False
                    reason = f"Company excluded (global): {company_lower}"
                elif company_lower in search_exclude_set:
                    kept = False
                    reason = f"Company excluded: {company_lower}"
            if kept and body_phrases:
                desc_text = j.get("description") or ""
                if desc_text:
                    from backend.analyzer.h1b_checker import scan_jd_for_h1b_flags
                    body_result = scan_jd_for_h1b_flags(desc_text, body_phrases)
                    if body_result["jd_flag"]:
                        kept = False
                        reason = f"Body exclusion: {body_result['jd_snippet'][:80] if body_result['jd_snippet'] else 'matched'}"

            if kept:
                kept_jobs.append(j)
            results.append({"job": j, "kept": kept, "reason": reason})

        # --- Phase 4: Enrich apply URLs (non-fatal) ---
        if kept_jobs:
            try:
                await _enrich_apply_urls(page, kept_jobs)
            except Exception as enrich_err:
                msg = f"Apply URL enrichment: {enrich_err}"
                logger.warning(msg)
                warnings.append(msg)

    except Exception as e:
        # Unexpected error during filtering — still return whatever we have
        warnings.append(f"Processing error: {e}")
        logger.error(f"Test processing error: {e}")
    finally:
        if browser:
            await browser.close()
        if pw:
            await pw.stop()

    duration = round(_time.time() - start, 1)

    if not all_jobs:
        return {
            "search_name": search.name,
            "duration": duration,
            "raw_count": 0,
            "after_filter": 0,
            "source_breakdown": {"linkedin_personal": 0},
            "company_breakdown": {},
            "include_keywords": search.title_include_keywords or [],
            "exclude_keywords": search.title_exclude_keywords or [],
            "company_exclude": [],
            "jobs": [],
            "warnings": warnings or None,
            "config": {"mode": "linkedin_personal", "collections": collections_to_scrape},
        }

    final_results = []
    for r in results:
        j = r["job"]
        salary = None
        if j.get("salary_min"):
            salary = f"${j['salary_min']:,}"
            if j.get("salary_max"):
                salary += f" – ${j['salary_max']:,}"
        elif j.get("salary_text"):
            salary = j["salary_text"]

        desc = j.get("description") or ""
        has_desc = bool(desc and len(desc) > 50)
        display_url = j.get("apply_url") or j.get("url", "")

        final_results.append({
            "title": j["title"],
            "company": j.get("company", ""),
            "url": display_url,
            "linkedin_url": j.get("linkedin_url", ""),
            "source": "linkedin_personal",
            "location": j.get("location", ""),
            "salary": salary,
            "has_description": has_desc,
            "desc_length": len(desc) if has_desc else 0,
            "kept": r["kept"],
            "reason": r["reason"],
            "collection": j.get("collection", ""),
        })

    after_filter = sum(1 for r in final_results if r["kept"])

    return {
        "search_name": search.name,
        "duration": duration,
        "raw_count": raw_count,
        "after_filter": after_filter,
        "source_breakdown": dict(collection_counts),
        "company_breakdown": company_breakdown,
        "include_keywords": include_kw,
        "exclude_keywords": exclude_kw,
        "company_exclude": all_exclude,
        "jobs": final_results,
        "warnings": warnings or None,
        "config": {"mode": "linkedin_personal", "collections": collections_to_scrape},
    }
