"""Setting up a profile over the connector: setup_status, searches, companies, the profile and the
run logs, each for the token's own account only."""
from datetime import datetime, timedelta, timezone

import pytest

from backend.accounts import admin
from backend.accounts.context import use_account
from backend.models.db import Company, JobRun, Persona, Resume, ScrapeLog, Search
from backend.tests.r4_support import client, set_setting  # noqa: F401 (fixture)
from backend.tests.test_connector import _bearer, _call
from backend.tests.test_mt_auth import browser, owner  # noqa: F401 (fixtures)

OWNER_TEXT = "ownersecret"


@pytest.fixture
def member(test_db, owner):  # noqa: F811
    """A member as the first sign-in makes it: own models section, built-in searches only."""
    return admin.create_member(test_db, "Newcomer")


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    """No LinkedIn jar or CLI login of the machine the tests run on."""
    from backend.accounts import credentials as C
    monkeypatch.setattr(C, "LI_ACCOUNTS_ROOT", str(tmp_path / "li"))
    monkeypatch.setattr(C, "LI_PERSONAL_OWNER", str(tmp_path / "li.json"))
    monkeypatch.setattr(C, "LI_PERSONAL_LEGACY", str(tmp_path / "li_old.json"))
    monkeypatch.setattr(C, "AGY_ACCOUNTS_ROOT", str(tmp_path / "agy"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv(C.CLAUDE_TOKEN_ENV, raising=False)


def _ok(c, headers, name, args=None):
    out, failed = _call(c, headers, name, args)
    assert not failed, out
    return out


def _seed_logs(db, account_id, tag):
    now = datetime.now(timezone.utc)
    with use_account(account_id):
        search = Search(name=f"Search {tag}", search_term=tag)
        company = Company(name=f"Company {tag}", scrape_urls=[f"https://{tag}.example/jobs"])
        db.add_all([search, company])
        db.flush()
        for i in range(3):
            db.add(ScrapeLog(search_id=search.id, source="jobspy", jobs_found=4, new_jobs=1,
                             source_breakdown={"linkedin": {"error": f"429 {tag}"}, "indeed": {"seen": 4}},
                             ran_at=now - timedelta(minutes=i)))
            db.add(ScrapeLog(company_id=company.id, source=f"playwright_{tag}", error=f"timeout {tag}",
                             ran_at=now - timedelta(minutes=10 + i)))
        db.add(ScrapeLog(search_id=search.id, source="freehire", jobs_found=2, ran_at=now - timedelta(hours=1)))
        db.add(JobRun(job_type="email_check", trigger="manual", status="failed", error=f"boom {tag}", started_at=now))
        db.add(JobRun(job_type="email_check", trigger="manual", status="completed", result_summary=f"fine {tag}",
                      started_at=now))
        db.commit()
    return str(search.id), str(company.id)


def test_a_new_member_sees_what_is_missing_until_it_is_done(browser, test_db, owner, member):  # noqa: F811
    set_setting(test_db, "anthropic_api_key", "sk-owner")      # the owner's key is not the member's
    headers = _bearer(test_db, member, "write")
    items = {i["id"]: i for i in _ok(browser, headers, "setup_status")["items"]}
    assert set(items) == {"ai_provider", "resume", "searches", "profile", "companies", "linkedin"}
    assert not any(i["done"] for i in items.values()) and all(i["next"] for i in items.values())

    _ok(browser, headers, "add_search", {"name": "Backend", "term": "backend engineer", "location": "Boston, MA"})
    _ok(browser, headers, "add_company", {"name": "Acme", "urls": ["https://jobs.lever.co/acme"]})
    _ok(browser, headers, "update_profile", {"contact": {"first_name": "Kim"}, "resume_content": {"summary": "Builds"}})
    from backend.accounts.settings import put_setting
    put_setting(test_db, "anthropic_api_key", "sk-member", account_id=member.id)
    with use_account(member.id):
        test_db.add(Resume(name="General", is_base=True, json_data={"header": {"name": "Kim"}}))
        test_db.commit()
    status = _ok(browser, headers, "setup_status")
    assert status["complete"] is True
    assert [i["id"] for i in status["items"] if not i["done"]] == ["linkedin"]
    assert "sk-" not in str(status)


@pytest.mark.parametrize("provider, ready", [("lmstudio", True), ("claude_code", False), ("antigravity_cli", False)])
def test_ai_provider_check_follows_the_accounts_own_login(test_db, member, provider, ready):
    from backend.accounts.settings import put_setting
    from backend.api.routes_setup import ai_connected
    set_setting(test_db, "claude_code_oauth_token", "owner-token")
    put_setting(test_db, "llm_provider", provider, account_id=member.id)
    test_db.commit()
    with use_account(member.id):
        assert ai_connected(test_db) is ready


def test_logs_searches_and_errors_stay_in_their_account(browser, test_db, owner, member):  # noqa: F811
    _seed_logs(test_db, owner.id, OWNER_TEXT)
    with use_account(owner.id):    # an install-wide run a member may see, but not its error
        test_db.add(JobRun(job_type="scrape_all", trigger="scheduler", status="failed", error=OWNER_TEXT,
                           result_summary=OWNER_TEXT, started_at=datetime.now(timezone.utc) + timedelta(minutes=1)))
        test_db.commit()
    _seed_logs(test_db, member.id, "mine")
    headers = _bearer(test_db, member)
    for name, args in (("scrape_log", {}), ("scrape_log", {"errors_only": True}), ("scrape_log", {"source": "linkedin"}),
                       ("run_history", {}), ("run_history", {"failed_only": True}), ("list_searches", {}),
                       ("list_companies", {}), ("setup_status", {})):
        out = str(_ok(browser, headers, name, args))
        assert OWNER_TEXT not in out, (name, args)
        assert name == "setup_status" or "mine" in out, (name, args)
    log = _ok(browser, headers, "scrape_log")
    assert [e["name"] for e in log["failing_now"]["companies"]] == ["Company mine"]
    assert [e["name"] for e in log["failing_now"]["searches"]] == ["Search mine"]


def test_scrape_log_filters_by_board_and_by_failure(browser, test_db, owner):  # noqa: F811
    _seed_logs(test_db, owner.id, "own")
    headers = _bearer(test_db, owner)
    linkedin = _ok(browser, headers, "scrape_log", {"source": "LinkedIn", "limit": 2})["runs"]
    assert len(linkedin) == 2 and linkedin[0]["failed_boards"] == {"linkedin": "429 own"}
    assert linkedin[0]["name"] == "Search own"
    assert _ok(browser, headers, "scrape_log", {"source": "indeed", "errors_only": True}).get("runs", []) == []
    assert len(_ok(browser, headers, "scrape_log", {"errors_only": True})["runs"]) == 6
    assert len(_ok(browser, headers, "scrape_log")["runs"]) == 7
    failed = _ok(browser, headers, "run_history", {"failed_only": True})["runs"]
    assert [(r["job"], r["error"]) for r in failed] == [("email_check", "boom own")]


def test_errors_lose_logins_and_tokens():
    from backend.connector.ops import _error
    out = _error("ProxyError http://user:pass@proxy.example:8080 for https://api.example/run?token=abc123&x=1")
    assert "pass" not in out and "abc123" not in out and "proxy.example" in out and "x=1" in out


def test_searches_and_companies_can_be_added_paused_and_changed(browser, test_db, owner):  # noqa: F811
    headers = _bearer(test_db, owner, "write")
    search = _ok(browser, headers, "add_search", {"name": "SRE", "term": "sre", "title_exclude_keywords": ["lead"]})
    assert search["mode"] == "keyword" and search["active"] is True
    paused = _ok(browser, headers, "update_search", {"search_id": search["id"], "active": False})
    assert paused["active"] is False and paused["term"] == "sre"
    company = _ok(browser, headers, "add_company", {"name": "Acme", "urls": ["https://jobs.lever.co/acme"]})
    changed = _ok(browser, headers, "update_company", {"company_id": company["id"], "active": False})
    assert changed["active"] is False and changed["urls"] == ["https://jobs.lever.co/acme"]
    text, failed = _call(browser, headers, "add_company", {"name": "acme", "urls": ["https://x.example"]})
    assert failed and "409" in text
    for args, says in (({"search_id": search["id"], "active": "no"}, "active must be"),
                       ({"search_id": search["id"]}, "at least one field"),
                       ({"search_id": search["id"], "mode": "nope"}, "must be one of")):
        text, failed = _call(browser, headers, "update_search", args)
        assert failed and says in text
    # an apify search costs money, so it starts paused
    apify = _ok(browser, headers, "add_search", {"name": "Paid", "term": "x", "mode": "apify", "sources": ["apify_indeed"]})
    assert apify["active"] is False


def test_another_accounts_search_and_company_cannot_be_changed(browser, test_db, owner, member):  # noqa: F811
    search_id, company_id = _seed_logs(test_db, owner.id, "own")
    headers = _bearer(test_db, member, "write")
    for name, args in (("update_search", {"search_id": search_id, "active": False}),
                       ("update_company", {"company_id": company_id, "active": False})):
        text, failed = _call(browser, headers, name, args)
        assert failed and "404" in text
    test_db.expire_all()
    with use_account(owner.id):
        assert test_db.query(Search).filter(Search.id == search_id).one().active is True
        assert test_db.query(Company).filter(Company.id == company_id).one().active is True


def test_a_read_token_cannot_write(browser, test_db, owner):  # noqa: F811
    search_id, company_id = _seed_logs(test_db, owner.id, "own")
    headers = _bearer(test_db, owner)
    for name, args in (("add_search", {"name": "X"}), ("update_search", {"search_id": search_id, "active": False}),
                       ("add_company", {"name": "X", "urls": []}),
                       ("update_company", {"company_id": company_id, "active": False}),
                       ("update_profile", {"contact": {"city": "Rome"}})):
        text, failed = _call(browser, headers, name, args)
        assert failed and "only read" in text, name


def test_update_profile_keeps_what_it_does_not_name(browser, test_db, owner):  # noqa: F811
    with use_account(owner.id):
        test_db.query(Persona).delete()
        test_db.add(Persona(contact={"first_name": "Kim", "city": "Boston"}, demographics={"gender": "x"},
                            compensation={"desired_salary": "1"}, networking={"pitch": "old", "projects": [{"name": "P"}]},
                            resume_content={"summary": "s", "skills": {"Languages": "Go"}, "experience": [{"company": "A"}]}))
        test_db.commit()
    headers = _bearer(test_db, owner, "write")
    out = _ok(browser, headers, "update_profile", {"contact": {"city": "Rome"}, "networking": {"pitch": "new"},
                                                   "resume_content": {"skills": {"Cloud": "AWS"}}})
    assert out == {"updated": ["contact.city", "networking.pitch", "resume_content.skills"]}
    test_db.expire_all()
    with use_account(owner.id):
        persona = test_db.query(Persona).one()
        assert persona.contact == {"first_name": "Kim", "city": "Rome"}
        assert persona.networking == {"pitch": "new", "projects": [{"name": "P"}]}
        assert persona.resume_content == {"summary": "s", "skills": {"Languages": "Go", "Cloud": "AWS"},
                                          "experience": [{"company": "A"}]}
        assert persona.demographics == {"gender": "x"} and persona.compensation == {"desired_salary": "1"}
    for args, says in (({"demographics": {"gender": "y"}}, "Unknown argument"),
                       ({"compensation": {"desired_salary": "2"}}, "Unknown argument"),
                       ({"networking": {"projects": []}}, "has no field projects"),
                       ({"contact": "Rome"}, "must be")):
        text, failed = _call(browser, headers, "update_profile", args)
        assert failed and says in text


def test_no_agent_text_names_the_owner():
    from backend.connector import ops, tools
    from backend.curator import actions, sequence
    texts = [ops.INSTRUCTIONS, tools.INSTRUCTIONS, *ops.descriptions(), actions.OUTREACH_TEXT, sequence.COMMENT_PLAY_TEXT,
             *sequence.STAGES.values(), *(t.title or "" for t in tools.TOOLS)]
    texts += [o.description + str(o.schema) for o in ops.OPS.values()]
    assert not [t for t in texts if "Varad" in t]
