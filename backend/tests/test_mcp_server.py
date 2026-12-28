"""MCP server at /api/mcp: its two tools, the ops under their own names, and the auth of a call
(install password and account are the caller's, checked by the same middleware)."""
import json

from backend.tests.r4_support import ACT_AS, API_KEY, _no_outbound, client, make_job  # noqa: F401 — fixtures

MCP = "/api/mcp"
_ACCEPT = {"Accept": "application/json, text/event-stream"}


def _rpc(c, method, params=None, **headers):
    return c.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                  headers={**_ACCEPT, **headers})


def _call(c, tool, args=None, **headers):
    resp = _rpc(c, "tools/call", {"name": tool, "arguments": args or {}}, **headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


def _data(result):
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _batch(c, tool, calls, agent=None, **headers):
    return _data(_call(c, tool, {"calls": calls, **({"agent": agent} if agent else {})}, **headers))


def _member(db):
    import backend.models.db as db_mod
    member = db_mod.Account(name="Member", role="member", color=db_mod.ACCOUNT_COLORS[1])
    db.add(member)
    db.commit()
    return member


def test_initialize_handshake(client):
    resp = _rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["serverInfo"]["name"] == "JobNavigator"
    assert "tools" in result["capabilities"]


WRITE_TOOLS = {"update_jobs", "mark_job_applied", "generate_cover_letter",
               "generate_for_jobs", "stop_batch", "delete_application", "check_job_open",
               "update_resume", "update_cover_letter", "create_search", "update_search",
               "run_search", "update_base_resume", "create_base_resume", "copy_resume_for_job",
               "delete_resume", "get_upload_link", "update_persona", "import_persona_from_resume",
               "delete_cover_letter", "update_application", "add_interview", "update_interview",
               "delete_interview", "add_job", "score_job", "delete_search", "create_company",
               "update_company", "delete_company", "scrape_company",
               "update_settings", "refresh_llm_models", "telegram_link_code", "telegram_test",
               # the connector's write tools
               "update_lead", "add_lead", "log_note", "set_everify", "ask_varad", "resolve_ask",
               "complete_outreach", "resume_link", "upsert_story",
               "add_qa_entry", "clone_search", "clone_company", "test_search", "test_company_scrape",
               "import_yc_companies", "bulk_activate_companies", "run_all_scrapes",
               "backfill_descriptions", "bulk_update_applications", "add_hiring_post",
               "update_hiring_post", "acknowledge_source_warning", "auto_create_companies_from_jobs",
               "bulk_delete_applications", "delete_hiring_post"}

NEW_READ_TOOLS = {"get_settings", "get_setting_defaults", "list_llm_models", "list_llm_efforts",
                  "check_apify", "gmail_status", "credentials_status", "list_apify_boards",
                  "list_search_countries", "list_search_clone_sources", "list_company_clone_sources",
                  "get_search_test_result", "list_hiring_posts"}
# The connector's read tools (backend/connector/tools.py).
CONNECTOR_READ_TOOLS = {"overview", "insights", "patterns", "journal", "get_application", "search_jobs", "apply_queue",
                        "today", "get_profile", "list_leads", "get_lead", "list_asks", "muse_queue",
                        "list_stories", "get_story", "story_gaps", "email_candidates"}
# Read tools that need an id or reach out to the internet: not called in the loop below.
_NOT_IN_READ_LOOP = {"get_search_test_result", "list_llm_models", "check_apify", "get_story", "email_candidates"}


def _tools(c):
    return _rpc(c, "tools/list").json()["result"]["tools"]


def test_only_read_and_execute_are_listed(client):
    from backend.connector import ops
    tools = {t["name"]: t for t in _tools(client)}
    assert set(tools) == {"read", "execute"}
    assert tools["read"]["annotations"]["readOnlyHint"] and not tools["execute"]["annotations"]["readOnlyHint"]
    assert "agent" in tools["execute"]["inputSchema"]["properties"]
    assert "agent" not in tools["read"]["inputSchema"]["properties"]
    assert sum(len(t["description"]) for t in tools.values()) < 6000
    assert len(json.dumps(list(tools.values()), ensure_ascii=False)) < 7500
    for op in ops.OPS.values():     # every op is named in the tool that runs it
        assert f"\n{op.name}(" in tools["execute" if op.write else "read"]["description"], op.name
    for name in ("get_settings", "update_settings", "create_search", "run_all_scrapes", "delete_application",
                 "generate_cover_letter", "get_stats", "get_persona", "get_job_record", "update_jobs"):
        assert _call(client, name)["isError"], name


def test_a_batch_runs_in_order_and_chains(client, test_db):
    from backend.models.db import ActivityLog, Contact
    job = make_job(test_db, title="Engineer", company="Acme")
    out = _batch(client, "execute", [
        {"op": "search_jobs", "args": {"query": "acme"}},
        {"op": "add_lead", "args": {"name": "New Person", "company": "Acme", "job_id": "$0.jobs.0.id"}},
        {"op": "get_lead", "args": {"lead_id": "$1.id"}},
        {"op": "get_lead", "args": {"lead_id": "00000000-0000-0000-0000-000000000000"}},
        {"op": "update_lead", "args": {"lead_id": "$3.id", "status": "requested"}},
        {"op": "overview"},
    ], agent="muse")
    assert [r["op"] for r in out] == ["search_jobs", "add_lead", "get_lead", "get_lead", "update_lead", "overview"]
    assert out[2]["result"]["name"] == "New Person"
    assert "error" in out[3] and "Skipped" in out[4]["error"] and "call 3 (get_lead) failed" in out[4]["error"]
    assert "result" in out[5]
    test_db.expire_all()
    lead = test_db.query(Contact).one()
    assert lead.job_id == job.id and lead.source == "agent:muse"      # agent went into the op
    row = test_db.query(ActivityLog).filter(ActivityLog.type == "mcp").one()
    assert row.details["agent"] == "muse" and row.details["errors"] == 2
    assert row.details["ops"] == [r["op"] for r in out]
    assert row.details["chars_out"] > 0 and row.details["ms"] >= 0


def test_read_refuses_a_write_op_and_changes_nothing(client, test_db):
    from backend.models.db import Contact
    out = _batch(client, "read", [{"op": "add_lead", "args": {"name": "X"}}, {"op": "help", "args": {"op": "add_lead"}}])
    assert "execute" in out[0]["error"]
    assert out[1]["result"]["schema"]["required"] == ["name"] and out[1]["result"]["tool"] == "execute"
    assert test_db.query(Contact).count() == 0
    assert _call(client, "read", {"calls": []})["isError"]
    assert _call(client, "read", {"calls": [{"op": "overview"}] * 21})["isError"]


def test_the_mcp_log_row_belongs_to_the_caller(client, test_db):
    from backend.accounts.context import unscoped
    from backend.models.db import ActivityLog
    member = _member(test_db)
    _batch(client, "read", [{"op": "overview"}], **{ACT_AS: str(member.id)})
    with unscoped():
        assert [r.account_id for r in test_db.query(ActivityLog).filter(ActivityLog.type == "mcp")] == [member.id]


# ── Ops under their own names (hidden, for old schedules) ────────────────────

def test_list_jobs_is_search_jobs_under_its_old_name(client, test_db):
    from backend.models.db import Job
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    for n in range(3):
        make_job(test_db, title=f"Designer {n}", company="Acme", source="hiring_cafe",
                 discovered_at=now - timedelta(hours=n))
    make_job(test_db, title="Illustrator", company="Globex")
    out = _data(_call(client, "list_jobs", {"title_search": "designer", "source": "hiring_cafe", "limit": 200,
                                            "fields": "id,title", "made_up": 1}))
    assert [j["title"] for j in out["jobs"]] == ["Designer 0", "Designer 1", "Designer 2"]    # newest first
    assert out["total"] == 3 and out["ignored_args"] == ["fields", "made_up", "source"]
    page = _data(_call(client, "list_jobs", {"title_search": "designer", "limit": 2, "offset": 2}))
    assert [j["title"] for j in page["jobs"]] == ["Designer 2"] and "ignored_args" not in page
    assert _data(_call(client, "list_jobs", {"title_search": "designer", "offset": 200}))["jobs"] == []
    assert _data(_call(client, "list_jobs", {"min_score": 99})).get("jobs", []) == []
    assert _batch(client, "read", [{"op": "list_jobs", "args": {"offset": 0, "nope": 1}}])[0]["result"]["total"] == 4
    assert test_db.query(Job).count() == 4


def test_mark_job_applied_creates_the_application(client, test_db):
    from backend.models.db import Application
    job = make_job(test_db)
    out = _data(_call(client, "mark_job_applied", {"job_id": str(job.id)}))
    assert out["status"] == "applied" and out["created_application_id"]
    assert test_db.query(Application).filter(Application.job_id == job.id).count() == 1


def test_get_job_has_description(client, test_db):
    job = make_job(test_db, description="full text")
    assert _data(_call(client, "get_job", {"job_id": str(job.id)}))["description"] == "full text"


def test_api_error_is_a_tool_error(client):
    missing = "00000000-0000-0000-0000-000000000000"
    result = _call(client, "get_run", {"run_id": missing})
    assert result["isError"]
    assert "404" in result["content"][0]["text"]
    # a connector tool's own error is the message itself
    result = _call(client, "get_job", {"job_id": missing})
    assert result["isError"] and result["content"][0]["text"] == f"No job '{missing}'"


def test_connector_tools_run_as_the_caller(client, test_db):
    """The install password and account header open the connector tools as they open the others."""
    from backend.accounts.context import use_account
    make_job(test_db, title="Owner job", status="saved")
    member = _member(test_db)
    with use_account(member.id):
        make_job(test_db, title="Member job", status="saved")
    assert [j["title"] for j in _data(_call(client, "search_jobs"))["jobs"]] == ["Owner job"]
    as_member = _data(_call(client, "search_jobs", **{ACT_AS: str(member.id)}))
    assert [j["title"] for j in as_member["jobs"]] == ["Member job"]
    assert _data(_call(client, "overview"))["jobs"]["saved"] == 1
    bad = _call(client, "overview", {"x": 1})
    assert bad["isError"] and "Unknown argument" in bad["content"][0]["text"]


def test_merged_tools_keep_what_the_rest_versions_offered(client, test_db):
    from backend.models.db import Application, Resume
    job = make_job(test_db)
    base = Resume(name="Base", is_base=True, json_data={"summary": "s"}, template="classic")
    test_db.add(base)
    test_db.commit()
    copy = Resume(name="Copy", is_base=False, parent_id=base.id, job_id=job.id, json_data={})
    app = Application(job_id=job.id, status="applied", notes="old")
    test_db.add_all([copy, app])
    test_db.commit()
    rows = _data(_call(client, "list_resumes", {"job_id": str(job.id)}))["resumes"]
    assert [(r["name"], r["job_id"]) for r in rows] == [("Copy", str(job.id))]
    assert [r["name"] for r in _data(_call(client, "list_resumes", {"created_after": "2000-01-01"}))["resumes"]] == ["Base"]
    assert _call(client, "list_resumes", {"created_after": "soon"})["isError"]
    got = _data(_call(client, "get_resume", {"resume": str(base.id), "format": "json"}))
    assert got["data"] == {"summary": "s"} and got["template"] == "classic"
    out = _data(_call(client, "update_application", {"application_id": str(app.id), "notes": "new",
                                                     "status": "interview"}))
    assert (out["notes"], out["status"]) == ("new", "interview")
    page = _data(_call(client, "list_applications", {"offset": 1}))
    assert page["total"] == 1 and "applications" not in page     # an empty list is left out


def test_wrong_install_password_is_refused(client):
    assert _rpc(client, "tools/list", **{"X-API-Key": "wrong"}).status_code == 401


def test_tool_call_is_scoped_to_the_token_account(client, test_db):
    from backend.accounts.context import use_account
    make_job(test_db, title="Owner job")
    member = _member(test_db)
    with use_account(member.id):
        make_job(test_db, title="Member job")

    as_member = _data(_call(client, "search_jobs", **{ACT_AS: str(member.id)}))
    assert [j["title"] for j in as_member["jobs"]] == ["Member job"]
    as_owner = _data(_call(client, "search_jobs"))
    assert [j["title"] for j in as_owner["jobs"]] == ["Owner job"]


def test_browser_session_cookies_reach_the_tool(client, test_db):
    """A client that is let in by its cookies (no API headers) gets the same account in the tool."""
    from backend.accounts.context import use_account
    make_job(test_db, title="Owner job")
    member = _member(test_db)
    with use_account(member.id):
        make_job(test_db, title="Member job")
    client.headers.pop("X-API-Key")
    client.headers.pop(ACT_AS)
    assert client.post("/api/auth/set-session", json={"api_key": API_KEY}).status_code == 200
    assert client.post("/api/auth/switch", json={"account_id": str(member.id)}).status_code == 200
    out = _data(_call(client, "search_jobs"))
    assert [j["title"] for j in out["jobs"]] == ["Member job"]


def test_two_accounts_need_a_token(client, test_db):
    _member(test_db)
    resp = _rpc(client, "tools/list", **{ACT_AS: ""})
    assert resp.status_code == 401
    assert resp.json() == {"detail": "account_required"}


def test_not_started_without_lifespan(test_db):
    from fastapi.testclient import TestClient
    from backend.main import app
    from backend.models.db import Setting
    # A keyed request, so an install whose .env sets a dashboard key answers 503, not 401.
    test_db.add(Setting(key="dashboard_api_key", value=API_KEY))
    test_db.commit()
    resp = TestClient(app).post(MCP, json={}, headers={**_ACCEPT, "X-API-Key": API_KEY})  # no `with`: no lifespan
    assert resp.status_code == 503


def test_check_job_open_stores_the_answer(client, test_db, monkeypatch):
    import backend.scraper._shared.still_open as still_open

    async def _closed(url, fetch=None):
        return still_open.CLOSED, "page says closed"
    monkeypatch.setattr(still_open, "check_link", _closed)
    job = make_job(test_db)
    out = _data(_call(client, "check_job_open", {"job_id": str(job.id)}))
    assert out["open_state"] == "closed" and out["open_reason"] == "page says closed"
    assert {"apply_ats", "needs_account", "needs_linkedin_session", "apply_link", "apply_reason"} <= out.keys()
    assert out["apply_ats"] == "company_site" and out["apply_link"] == job.url


def _documents(db, job):
    from backend.models.db import CoverLetter, Resume
    base = Resume(name="Base", is_base=True, json_data={"summary": "base"})
    db.add(base)
    db.commit()
    tailored = Resume(name="Tailored", is_base=False, parent_id=base.id, job_id=job.id,
                      json_data={"summary": "12 years"})
    db.add(tailored)
    db.commit()
    letter = CoverLetter(name="Letter", job_id=job.id, resume_id=tailored.id,
                         json_data={"greeting": "Dear Hiring Manager,", "paragraphs": ["p"]})
    db.add(letter)
    db.commit()
    return base, tailored, letter


def test_pdf_link_opens_one_pdf_without_secrets(client, test_db, monkeypatch):
    import backend.api.routes_resumes as routes_resumes
    from backend.accounts import auth as acct_auth
    from backend.accounts.context import use_account

    async def _pdf(html, **options):
        return b"%PDF-1.4 /Type /Page"
    monkeypatch.setattr(routes_resumes, "_render_pdf", _pdf)
    _, tailored, letter = _documents(test_db, make_job(test_db))
    member = _member(test_db)
    with use_account(member.id):
        _, foreign, _ = _documents(test_db, make_job(test_db))

    link = _data(_call(client, "get_pdf_link", {"resume_id": str(tailored.id)}))
    assert link["expires_in"] == 300
    assert link["url"] == "http://testserver" + link["path"]
    token = link["path"].split("?link=")[1]
    other = _data(_call(client, "get_pdf_link", {"cover_letter_id": str(letter.id)}))
    assert other["path"].startswith(f"/api/cover-letters/{letter.id}/pdf?link=")
    assert _call(client, "get_pdf_link", {"resume_id": str(foreign.id)})["isError"]
    assert _call(client, "get_pdf_link")["isError"]

    client.headers.pop("X-API-Key")
    client.headers.pop(ACT_AS)
    resp = client.get(link["path"])
    assert resp.status_code == 200 and resp.content.startswith(b"%PDF")
    # The link opens its own path only, for GET only, and not after 5 minutes.
    assert client.get(f"/api/resumes/{foreign.id}/pdf?link={token}").status_code == 401
    assert client.get(f"/api/resumes/{tailored.id}?link={token}").status_code == 401
    assert client.patch(link["path"], json={"name": "x"}).status_code == 401
    assert client.get(link["path"][:-3] + "abc").status_code == 401
    now = acct_auth._now()
    monkeypatch.setattr(acct_auth, "_now", lambda: now + 301)
    assert client.get(link["path"]).status_code == 401


def test_application_and_interview_tools(client, test_db):
    job = make_job(test_db, description="text")
    app_id = _data(_call(client, "mark_job_applied", {"job_id": str(job.id)}))["created_application_id"]
    out = _data(_call(client, "update_application", {"application_id": app_id, "status": "interview",
                                                     "notes": "Recruiter called"}))
    assert out["status"] == "interview" and out["notes"] == "Recruiter called"
    assert _call(client, "update_application", {"application_id": app_id})["isError"]
    iv = _data(_call(client, "add_interview", {"application_id": app_id, "what": "Portfolio review",
                                               "when_at": "2026-12-01T15:00"}))
    assert _data(_call(client, "update_interview", {"interview_id": iv["id"], "status": "done"}))["status"] == "done"
    assert _data(_call(client, "get_interview_prep", {"application_id": app_id}))
    assert _call(client, "update_interview", {"interview_id": iv["id"]})["isError"]


def test_add_job_and_get_run(client, test_db):
    from backend.models.db import JobRun
    args = {"title": "Illustrator", "company": "Studio", "url": "https://studio.example/jobs/1"}
    out = _data(_call(client, "add_job", args))
    assert out["created"] and out["status"] == "saved"
    assert _data(_call(client, "add_job", args)) == {"id": out["id"], "created": False, "status": "saved"}
    run = JobRun(job_type="tailor_resume", trigger="manual", status="failed", error="runner lost")
    test_db.add(run)
    test_db.commit()
    assert _data(_call(client, "get_run", {"run_id": str(run.id)}))["error"] == "runner lost"


def test_mark_job_applied_reply_is_short(client, test_db):
    job = make_job(test_db, description="x" * 5000)
    out = _data(_call(client, "mark_job_applied", {"job_id": str(job.id)}))
    assert set(out) == {"id", "company", "title", "status", "created_application_id", "created_company_id"}
    again = _data(_call(client, "mark_job_applied", {"job_id": str(job.id)}))
    assert again["created_application_id"] is None


def test_pdf_link_for_both_documents(client, test_db):
    _, tailored, letter = _documents(test_db, make_job(test_db))
    out = _data(_call(client, "get_pdf_link", {"resume_id": str(tailored.id),
                                               "cover_letter_id": str(letter.id)}))
    assert set(out) == {"resume", "cover_letter"}
    assert out["resume"]["path"].startswith(f"/api/resumes/{tailored.id}/pdf?link=")
    assert out["cover_letter"]["url"].startswith(f"http://testserver/api/cover-letters/{letter.id}/pdf?link=")


# ── Connector bearer tokens (claude.ai) on /api/mcp ──────────────────────────

def _bearer_client(client, db, account, scope):
    from backend.connector import tokens
    client.headers.pop("X-API-Key", None)
    client.headers.pop(ACT_AS, None)
    acc = {"id": account.id, "name": account.name, "pin_hash": account.pin_hash}
    return {"Authorization": "Bearer " + tokens.make_access(db, acc, scope, "test")}


def test_no_credentials_is_401_with_the_oauth_pointer(client):
    client.headers.pop("X-API-Key", None)
    client.headers.pop(ACT_AS, None)
    resp = _rpc(client, "tools/list")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == (
        'Bearer resource_metadata="http://testserver/.well-known/oauth-protected-resource/api/mcp"')
    meta = client.get("/.well-known/oauth-protected-resource/api/mcp").json()
    assert meta["resource"] == "http://testserver/api/mcp"
    assert meta["authorization_servers"] == ["http://testserver"]
    bad = _rpc(client, "tools/list", Authorization="Bearer not-a-token")
    assert bad.status_code == 401 and "invalid_token" in bad.headers["www-authenticate"]


def test_bearer_token_runs_tools_as_its_account(client, test_db):
    from backend.accounts.context import use_account
    make_job(test_db, title="Owner job")
    member = _member(test_db)
    with use_account(member.id):
        make_job(test_db, title="Member job")
    auth = _bearer_client(client, test_db, member, "write")
    out = _data(_call(client, "search_jobs", **auth))
    assert [j["title"] for j in out["jobs"]] == ["Member job"]
    job_id = out["jobs"][0]["id"]
    _data(_call(client, "mark_job_applied", {"job_id": job_id}, **auth))


def test_bearer_token_does_not_open_the_rest_api(client, test_db):
    from backend.connector import tokens
    member = _member(test_db)
    auth = _bearer_client(client, test_db, member, "write")
    assert client.get("/api/jobs", headers=auth).status_code == 401
    forged = {**auth, tokens.INTERNAL_HEADER: "guess"}
    assert client.get("/api/jobs", headers=forged).status_code == 401


def test_read_scope_token_cannot_call_write_tools(client, test_db):
    member = _member(test_db)
    auth = _bearer_client(client, test_db, member, "read")
    out = _batch(client, "execute", [{"op": "overview"}, {"op": "log_note", "args": {"note": "x"}}], **auth)
    assert "result" in out[0] and "only read" in out[1]["error"]
    for tool, args in (("log_note", {"note": "x"}), ("add_job", {"title": "T", "company": "C", "url": "https://c.example"})):
        result = _call(client, tool, args, **auth)
        assert result["isError"] and "only read" in result["content"][0]["text"], (tool, result)
    # the in-process call itself is refused too (defence in depth)
    from backend.connector import tokens
    internal = {**auth, tokens.INTERNAL_HEADER: tokens.INTERNAL_KEY}
    assert client.patch("/api/settings", json={"fit_score_threshold": 5}, headers=internal).status_code == 403
    assert client.get("/api/settings", headers=internal).status_code == 200
