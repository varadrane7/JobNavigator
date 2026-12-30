"""The operations behind the two MCP tools `read` and `execute` (backend/mcp_server.py).

An op is one thing an agent can do. The catalogue is every tool of the connector registry
(tools.py) plus the few REST-backed ops below, so a new registry entry is an op by itself.
Each op runs as one in-process request through the auth middleware: `send`, given by the MCP
server, carries the caller's own credentials. This module holds no transport and no query
logic, only the catalogue, the batch rules and the short texts the client reads.
"""
import json
import logging
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional
from urllib.parse import quote

from backend.connector import tools as connector_tools
from backend.connector.tools import MAX_ROWS, ToolError, _lean
from backend.job_monitor import sanitize_run_error
from backend.scraper.search_modes import SEARCH_MODES

logger = logging.getLogger("jobnavigator.connector")

MAX_CALLS = 20
# The two tool descriptions together stay under this many characters.
DESCRIPTION_CHARS = 6000
_ERROR_CHARS = 500

INSTRUCTIONS = (
    "JobNavigator holds one person's job search: jobs, applications, résumés, profile, the people to reach out "
    "to, LinkedIn hiring posts and the emails around them. Two tools: read (look things up) and execute (change "
    "things). Each takes a list of calls [{op, args}] that run in order, so batch what belongs together. Start "
    "with overview for progress, muse_queue for LinkedIn outreach, duet_queue for email and scheduling. Before "
    "writing in the user's voice, read get_profile and the lead (get_lead). Change a status only after the step "
    "was really taken. Nothing is emailed until the user taps Send. For a new profile start with setup_status."
)


@dataclass(frozen=True)
class Op:
    name: str
    description: str
    schema: dict
    write: bool
    # async (send, args) -> the reply as JSON text; send(method, path, params=, body=) -> httpx.Response
    run: Callable[..., Awaitable[str]]


# ── REST-backed ops ──────────────────────────────────────────────────────────

def _present(values: dict) -> dict:
    return {k: v for k, v in values.items() if v is not None}


def _id(value) -> str:
    """An id as one path segment: it can never reach another endpoint."""
    return quote(str(value), safe="")


async def _rest(send, method: str, path: str, *, params=None, body=None) -> str:
    resp = await send(method, path, params=params, body=body)
    if resp.status_code >= 400:
        raise ToolError(f"{method} {path} returned {resp.status_code}: {resp.text[:_ERROR_CHARS]}")
    return resp.text


async def _get_run(send, a):
    return await _rest(send, "GET", f"/api/monitor/run/{_id(a['run_id'])}")


async def _get_interview_prep(send, a):
    return await _rest(send, "GET", f"/api/applications/{_id(a['application_id'])}/prep")


async def _get_pdf_link(send, a):
    ids = {k: a[k] for k in ("resume_id", "cover_letter_id") if a.get(k)}
    if not ids:
        raise ToolError("Give resume_id, cover_letter_id or both")
    links = {}
    for key, value in ids.items():
        link = json.loads(await _rest(send, "POST", "/api/auth/download-link", body={key: value}))
        if send.origin:
            link["url"] = send.origin + link["path"]
        links[key[:-3]] = link
    return json.dumps(links if len(links) > 1 else next(iter(links.values())))


async def _add_job(send, a):
    return await _rest(send, "POST", "/api/jobs/manual", body={"status": "saved", "source": "manual", **_present(a)})


async def _mark_job_applied(send, a):
    job = json.loads(await _rest(send, "PATCH", f"/api/jobs/{_id(a['job_id'])}", body={"status": "applied"}))
    return json.dumps({key: job.get(key) for key in ("id", "company", "title", "status",
                                                     "created_application_id", "created_company_id")})


async def _check_job_open(send, a):
    return await _rest(send, "POST", f"/api/jobs/{_id(a['job_id'])}/open-check",
                       params=_present({"force": a.get("force") or None}))


async def _add_interview(send, a):
    body = _present({k: v for k, v in a.items() if k != "application_id"})
    return await _rest(send, "POST", f"/api/applications/{_id(a['application_id'])}/interviews", body=body)


async def _update_interview(send, a):
    body = _present({k: v for k, v in a.items() if k != "interview_id"})
    if not body:
        raise ToolError("Give at least one field to change")
    return await _rest(send, "PATCH", f"/api/applications/interviews/{_id(a['interview_id'])}", body=body)


# ── Searches, companies, logs and the profile ────────────────────────────────

_TYPES = {"string": str, "boolean": bool, "integer": int, "array": list, "object": dict}


def _typed(schema: dict, args: dict) -> dict:
    """The given arguments, or a ToolError: the update routes store what they are sent."""
    given = _present(args)
    for key, value in given.items():
        want = schema["properties"][key]
        ok = isinstance(value, _TYPES[want["type"]]) and not (want["type"] == "integer" and isinstance(value, bool))
        if ok and want["type"] == "array":
            ok = all(isinstance(v, str) for v in value)
        if not ok:
            raise ToolError(f"{key} must be " + ("a list of texts" if want["type"] == "array" else f"of type {want['type']}"))
        if "enum" in want and value not in want["enum"]:
            raise ToolError(f"{key} must be one of: {', '.join(want['enum'])}")
        if key == "name" and not value.strip():
            raise ToolError("name cannot be empty")
    return given


def _limited(value, default: int, most: int = 100) -> int:
    return max(1, min(most, _count(value, default)))


# A proxy login or an API token can sit in the address an error names.
_URL_LOGIN = re.compile(r"(?<=://)[^/\s@]+@")
_URL_SECRET = re.compile(r"([?&](?:token|key|api_?key|access_token|password)=)[^&\s'\")]+", re.I)


def _error(text) -> Optional[str]:
    """An error as an agent may read it: one short message without SQL, logins or tokens."""
    clean = sanitize_run_error(str(text)) if text else None
    return _URL_SECRET.sub(r"\1***", _URL_LOGIN.sub("***@", clean))[:300] if clean else None


def _json(value) -> str:
    return json.dumps(_lean(value), ensure_ascii=False, separators=(",", ":"))


# The names an agent uses for the fields of a search and a company -> the names of the REST API.
_SEARCH_FIELDS = {"mode": "search_mode", "term": "search_term", "url": "direct_url"}
_COMPANY_FIELDS = {"urls": "scrape_urls"}


def _body(schema: dict, args: dict, names: dict, skip: str = "") -> dict:
    body = {names.get(k, k): v for k, v in _typed(schema, args).items() if k != skip}
    if skip and not body:
        raise ToolError("Give at least one field to change")
    return body


def _search_row(s: dict) -> dict:
    return {"id": s["id"], "name": s["name"], "active": s["active"], "mode": s["search_mode"],
            "term": s["search_term"], "url": s["direct_url"], "location": s["location"], "country": s["country"],
            "sources": s["sources"], "last_run": s["last_run_at"], "last_error": _error(s["last_error"]),
            "failed_boards": {e["source"]: _error(e["error"]) for e in s["last_source_errors"]}}


def _company_row(c: dict) -> dict:
    return {"id": c["id"], "name": c["name"], "active": c["active"], "urls": c["scrape_urls"],
            "last_run": c["last_run_at"], "last_error": _error(c["last_error"])}


def _rows(rows: list, args: dict) -> list:
    query = str(args.get("query") or "").strip().lower()
    active = args.get("active")
    return [r for r in rows if query in r["name"].lower() and (active is None or bool(r["active"]) == active)]


async def _list_searches(send, a):
    rows = _rows(json.loads(await _rest(send, "GET", "/api/searches", params={"brief": True})), a)
    return _json({"total": len(rows), "searches": [_search_row(s) for s in rows]})


async def _list_companies(send, a):
    fields = "id,name,active,scrape_urls,last_run_at,last_error"
    rows = _rows(json.loads(await _rest(send, "GET", "/api/companies", params={"fields": fields})), a)
    return _json({"total": len(rows), "companies": [_company_row(c) for c in rows[:_limited(a.get("limit"), 100, 500)]]})


async def _scrape_log(send, a):
    params = _present({"limit": _limited(a.get("limit"), 20), "source": a.get("source") or None,
                       "failed_only": a.get("errors_only") or None})
    runs = json.loads(await _rest(send, "GET", "/api/scrape-log", params=params))
    failing = json.loads(await _rest(send, "GET", "/api/health/entities"))
    return _json({
        "runs": [{"at": r["ran_at"], "name": r["name"], "source": r["source"], "found": r["jobs_found"],
                  "new": r["new_jobs"], "error": _error(r["error"]),
                  "failed_boards": {k: _error(v["error"]) for k, v in (r["source_breakdown"] or {}).items()
                                    if isinstance(v, dict) and v.get("error")}} for r in runs],
        "failing_now": {kind: [{"id": e["id"], "name": e["name"], "reason": _error(e["reason"])}
                               for e in failing[kind][:20]] for kind in ("searches", "companies")}})


async def _run_history(send, a):
    params = _present({"limit": _limited(a.get("limit"), 20), "status": "failed" if a.get("failed_only") else None})
    runs = json.loads(await _rest(send, "GET", "/api/monitor/history", params=params))
    return _json({"runs": [{"run_id": r["id"], "job": r["job_type"], "trigger": r["trigger"], "status": r["status"],
                            "started": r["started_at"], "seconds": r["duration_seconds"],
                            "summary": r["result_summary"], "error": _error(r["error"])} for r in runs]})


async def _setup_status(send, a):
    status = json.loads(await _rest(send, "GET", "/api/setup-status"))
    return json.dumps({"complete": status["complete"], "items": [
        _present({k: i[k] for k in ("id", "done", "required", "next")}) for i in status["items"]]}, ensure_ascii=False)


async def _add_search(send, a):
    return _json(_search_row(json.loads(await _rest(send, "POST", "/api/searches",
                                                    body=_body(_NEW_SEARCH, a, _SEARCH_FIELDS)))))


async def _update_search(send, a):
    body = _body(_CHANGED_SEARCH, a, _SEARCH_FIELDS, skip="search_id")
    return _json(_search_row(json.loads(await _rest(send, "PATCH", f"/api/searches/{_id(a['search_id'])}", body=body))))


async def _add_company(send, a):
    return _json(_company_row(json.loads(await _rest(send, "POST", "/api/companies",
                                                     body=_body(_NEW_COMPANY, a, _COMPANY_FIELDS)))))


async def _update_company(send, a):
    body = _body(_CHANGED_COMPANY, a, _COMPANY_FIELDS, skip="company_id")
    return _json(_company_row(json.loads(await _rest(send, "PATCH", f"/api/companies/{_id(a['company_id'])}", body=body))))


# What update_profile may set. Demographics, compensation, saved answers, projects and the point bank
# are edited in the dashboard.
_PROFILE_FIELDS = {
    "contact": ("first_name", "last_name", "email", "phone", "city", "state", "country", "current_company", "linkedin",
                "github", "portfolio", "nationality"),
    "work_auth": ("authorized_us", "requires_sponsorship_now", "requires_sponsorship_future", "over_18",
                  "work_auth_type"),
    "preferences": ("willing_to_relocate", "willing_remote", "notice_period", "earliest_start", "referral_source",
                    "how_did_you_hear", "visa_route", "preferred_locations"),
    "resume_content": ("header", "summary", "experience", "skills", "education", "projects", "publications",
                       "certifications"),
    "networking": ("pitch", "asks", "affinities", "visa_note", "target_roles", "target_domains", "talking_points"),
}


async def _update_profile(send, a):
    body = _typed(_PROFILE, a)
    for section, fields in body.items():
        unknown = [k for k in fields if k not in _PROFILE_FIELDS[section]]
        if unknown:
            raise ToolError(f"{section} has no field {', '.join(unknown)}; it takes: {', '.join(_PROFILE_FIELDS[section])}")
    changed = [f"{section}.{k}" for section, fields in body.items() for k in fields]
    if not changed:
        raise ToolError("Give at least one field to change")
    await _rest(send, "PATCH", "/api/persona", params={"merge": True}, body=body)
    return json.dumps({"updated": changed})


_S = {"type": "string"}
_B = {"type": "boolean"}
_I = {"type": "integer"}
_L = {"type": "array", "items": _S}


def _schema(props: dict, required=()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


_SEARCH_PROPS = {
    "name": _S, "mode": {"type": "string", "enum": [k for k, m in SEARCH_MODES.items() if not m.extension]},
    "term": _S, "location": _S, "country": _S, "url": _S, "sources": _L, "active": _B, "is_remote": _B,
    "job_type": {"type": "string", "enum": ["fulltime", "parttime", "contract"]}, "hours_old": _I, "results_wanted": _I, "title_include_keywords": _L, "title_exclude_keywords": _L,
    "company_exclude": _L}
_COMPANY_PROPS = {"name": _S, "urls": _L, "aliases": _L, "title_include_expr": _S, "title_exclude_keywords": _L,
                  "notes": _S}
_NEW_SEARCH = _schema(_SEARCH_PROPS, ["name"])
_CHANGED_SEARCH = _schema({"search_id": _S, **_SEARCH_PROPS}, ["search_id"])
_NEW_COMPANY = _schema(_COMPANY_PROPS, ["name", "urls"])
_CHANGED_COMPANY = _schema({"company_id": _S, "active": _B, **_COMPANY_PROPS}, ["company_id"])
_PROFILE = _schema({section: {"type": "object", "description": ", ".join(fields)}
                    for section, fields in _PROFILE_FIELDS.items()})

_REST_OPS = (
    Op("setup_status", "What this profile still lacks: AI provider, résumé, searches (required), profile, companies and "
       "LinkedIn session, each done or with the next step. Start here for a new user. Keys, logins and the résumé "
       "file are added by the user in the dashboard; the profile, searches and companies you can add.",
       _schema({}), False, _setup_status),
    Op("list_searches", "The saved job searches: mode (the board or source), term, location or url, active (false is "
       "paused), the last run and its error; failed_boards names boards that failed inside a run.",
       _schema({"query": _S, "active": _B}), False, _list_searches),
    Op("list_companies", "The companies whose career pages are watched, by name: urls, active, the last run and its "
       "error. query filters by name; limit is 100 by default, 500 at most.",
       _schema({"query": _S, "active": _B, "limit": _I}), False, _list_companies),
    Op("scrape_log", "Recent scrape runs, newest first: search or company, jobs found and new, the error, and "
       "failed_boards (a board can fail, for example with 429, in a run that worked). source keeps one board or "
       "source, by part of its name (linkedin). failing_now lists what keeps failing. limit is 20 by default, 100 at most.",
       _schema({"source": _S, "errors_only": _B, "limit": _I}), False, _scrape_log),
    Op("run_history", "Background runs, newest first (scrapes, scoring, tailoring, email checks, sign-ins): status, "
       "times, summary and error. limit is 20 by default, 100 at most.",
       _schema({"failed_only": _B, "limit": _I}), False, _run_history),
    Op("add_search", "Add a job search; it runs on the schedule. Look at list_searches first: a duplicate is not "
       "refused. mode is the source, keyword (Indeed, LinkedIn and others) by default. keyword takes term, "
       "location (without the country) and country; levels_fyi, hiring_cafe and remote_rocketship need the url of a "
       "search page. apify costs money for each run: it starts paused, and only the user decides to turn it on; its "
       "sources are apify_indeed, apify_linkedin, apify_glassdoor, apify_behance or apify_hollylist.",
       _NEW_SEARCH, True, _add_search),
    Op("update_search", "Change a search: active false pauses it, true resumes it (an apify search costs money: resume "
       "it only when the user says so). Only the fields given change; a list replaces the stored list.",
       _CHANGED_SEARCH, True, _update_search),
    Op("add_company", "Watch a company's career page: urls are its job board or careers pages (Greenhouse, Lever, "
       "Ashby and similar work best). title_include_expr keeps titles that match, for example \"backend OR platform\". "
       "A name that is there already is refused: use update_company.", _NEW_COMPANY, True, _add_company),
    Op("update_company", "Change a watched company: active false pauses it, true resumes it. Only the fields given "
       "change; a list replaces the stored list.", _CHANGED_COMPANY, True, _update_company),
    Op("update_profile", "Fill in or correct the user's profile with facts the user gave. Only the fields you name "
       "change; a list replaces the stored list, so read it first (get_profile, sections contact, work_auth, "
       "preferences, networking, experience). resume_content is the résumé text in the shape that get_resume "
       "format=json shows.", _PROFILE, True, _update_profile),
    Op("get_run", "One background run by its run_id: status (running, completed, failed), times and the error text of "
       "a failure. A run that a backend restart ended is failed with the error \"Process restarted\". A completed run "
       "has what it created in meta.created.", _schema({"run_id": _S}, ["run_id"]), False, _get_run),
    Op("get_interview_prep", "The interview preparation of an application: the role, the résumé that was sent, the "
       "posting text and a closing question. Use it as context to prepare the user.",
       _schema({"application_id": _S}, ["application_id"]), False, _get_interview_prep),
    Op("get_pdf_link", "A link that downloads the PDF of a résumé or a cover letter with no header; with both ids, one "
       "link for each: {resume, cover_letter}. It opens that one PDF only and expires after expires_in seconds (5 "
       "minutes). Save it with curl -fsSLOJ '<url>'. When the host in url is wrong (a proxy changes it), join path to "
       "the dashboard address. For a lasting public link use resume_link.",
       _schema({"resume_id": _S, "cover_letter_id": _S}), False, _get_pdf_link),
    Op("add_job", "Add one job found outside the searches. description is the full text of the posting: give it "
       "whenever you have the page open, and always for hiring_cafe, whose pages refuse the server; the job is then "
       "scored at once. Without it the server tries to read the posting page, and a job with no text cannot be scored "
       "or tailored to. source names the board it was found on when an agent collects it there; keep manual for a job the "
       "user found. A posting the account already has is not added again: the reply has its id, created false and its "
       "current status, and a missing description is filled in.",
       _schema({"title": _S, "company": _S, "url": _S, "location": _S, "description": _S,
                "status": {"type": "string", "enum": ["new", "saved"], "default": "saved"},
                "source": {"type": "string", "enum": ["manual", "hiring_cafe", "wellfound", "ycombinator"],
                           "default": "manual"}}, ["title", "company", "url"]), True, _add_job),
    Op("mark_job_applied", "Record that the application for one job was really sent: status applied. Creates the "
       "application, and the company when it is new. The reply has created_application_id and created_company_id (null "
       "when they were there already).", _schema({"job_id": _S}, ["job_id"]), True, _mark_job_applied),
    Op("check_job_open", "Is the posting still open, and where does the application go? The server fetches the job "
       "link and stores the answer on the job (open_state, open_reason, open_checked_at); an answer under a day old is "
       "reused unless force. apply_ats is the applicant system (greenhouse, lever, workday, linkedin_easy_apply, "
       "linkedin_offsite, board, company_site, or null when only a board listing is known; apply_reason says why). "
       "needs_account: true when the form usually needs an account; ask the user before you make one. "
       "needs_linkedin_session: you apply through LinkedIn signed in as the user. apply_link is the link to open.",
       _schema({"job_id": _S, "force": {"type": "boolean"}}, ["job_id"]), True, _check_job_open),
    Op("add_interview", "Add an interview round to an application: what names the round (\"Phone screen\"), when_at is "
       "an ISO date and time, where_text the place or call link, prep free notes.",
       _schema({"application_id": _S, "what": _S, "when_at": _S, "where_text": _S, "prep": _S},
               ["application_id", "what"]), True, _add_interview),
    Op("update_interview", "Change an interview round: status (for example done or cancelled), a new when_at, "
       "where_text, what, or the prep notes (replaced as a whole). get_application lists the rounds with their ids.",
       _schema({"interview_id": _S, "what": _S, "when_at": _S, "where_text": _S, "status": _S, "prep": _S},
               ["interview_id"]), True, _update_interview),
)


# ── Connector ops ────────────────────────────────────────────────────────────

def _connector_op(t) -> Op:
    async def run(send, args):
        path = f"/api/connector/tools/{t.name}"
        if t.write:
            resp = await send("POST", path, body=args)
        else:
            resp = await send("GET", path, params={"arguments": json.dumps(args)})
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            raise ToolError(detail if isinstance(detail, str)
                            else f"{t.name} returned {resp.status_code}: {resp.text[:_ERROR_CHARS]}")
        return resp.text
    return Op(t.name, t.description, t.schema, t.write, run)


# ── Old names ────────────────────────────────────────────────────────────────
# They stay callable for schedules written before the two tools, and are not listed. An
# argument the new op lacks never fails the call: it is dropped and named in ignored_args.

def _count(value, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _list_jobs_args(args: dict) -> dict:
    """list_jobs arguments as search_jobs ones; the rest keep their names and are dropped."""
    out = dict(args)
    if out.get("title_search"):
        out["query"] = out.pop("title_search")
    elif out.get("company") and "," not in str(out["company"]):   # one text, not a list of names
        out["query"] = out.pop("company")
    if out.get("min_score") is not None:
        out["min_fit"] = out.pop("min_score")
    out["sort"] = "fit" if out.pop("sort_by", None) == "score" else "newest"
    # search_jobs has no offset: ask for the rows up to the end of the page, then cut (_page).
    out["limit"] = max(1, min(MAX_ROWS, _count(out.get("limit"), 20) + _count(out.get("offset"), 0)))
    return out


def _page(result: dict, args: dict) -> dict:
    """The page list_jobs asked for. Past MAX_ROWS it is empty, so a paging client stops."""
    offset = _count(args.get("offset"), 0)
    if offset:
        result["jobs"] = result.get("jobs", [])[offset:]
    return result


@dataclass(frozen=True)
class Alias:
    op: str
    args: Callable[[dict], dict] = dict
    result: Optional[Callable[[dict, dict], dict]] = None
    handled: tuple = ()     # arguments `result` takes care of: dropped, but not ignored


_OLD_NAMES = {
    "complete_outreach": Alias("complete_task"),
    "list_jobs": Alias("search_jobs", _list_jobs_args, _page, ("offset",)),
}


def _alias_op(name: str, alias: Alias, target: Op) -> Op:
    async def run(send, args):
        mapped = alias.args(args)
        known = target.schema["properties"]
        sent = _present({k: v for k, v in mapped.items() if k in known})
        _check(target, sent)
        result = json.loads(await target.run(send, sent))
        if alias.result:
            result = alias.result(result, args)
        ignored = sorted(k for k, v in mapped.items() if k not in known and k not in alias.handled and v is not None)
        if ignored and isinstance(result, dict):
            result["ignored_args"] = ignored
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return Op(name, f"Old name of {target.name}. {target.description}",
              {**target.schema, "required": [], "additionalProperties": True}, target.write, run)


def _catalogue() -> tuple:
    """(listed ops by name, old names that still work by name)."""
    ops = {}
    for op in [_connector_op(t) for t in connector_tools.TOOLS] + list(_REST_OPS):
        if op.name in ops or op.name in ("read", "execute", "help"):
            raise RuntimeError(f"Two MCP ops are named {op.name}")
        ops[op.name] = op
    old = {name: _alias_op(name, alias, ops[alias.op]) for name, alias in _OLD_NAMES.items() if alias.op in ops}
    for name in old:
        ops.pop(name, None)
    return ops, old


OPS, ALIASES = _catalogue()


def find(name) -> Optional[Op]:
    return (OPS.get(name) or ALIASES.get(name)) if isinstance(name, str) else None


# ── The descriptions the client reads ────────────────────────────────────────

# 3-8 words per op. An op without a line here shows the start of its own description.
_SHORT = {
    "overview": "whole search at a glance",
    "insights": "what gets replies",
    "patterns": "rejection and reply patterns",
    "journal": "dated notes of the search",
    "list_applications": "applications, latest first",
    "get_application": "one in full, with interviews",
    "search_jobs": "jobs, best fit first",
    "apply_queue": "jobs to apply to, with links",
    "get_job": "one posting (id or number)",
    "today": "jobs picked to apply today",
    "list_resumes": "base résumés, or tailored copies",
    "get_resume": "one résumé as text",
    "resume_link": "public link to a résumé PDF",
    "get_profile": "who the user is, for drafts",
    "list_leads": "people, best first",
    "get_lead": "one person in full",
    "update_lead": "record a step or draft",
    "add_lead": "log a person",
    "set_everify": "record a company's E-Verify",
    "log_note": "journal note or check-in",
    "email_candidates": "likely work emails of a person",
    "update_application": "status, note, next step",
    "ask_varad": "ask what only the user can do",
    "list_asks": "asks waiting for the user",
    "resolve_ask": "close or snooze an ask",
    "muse_queue": "LinkedIn work, in order",
    "complete_task": "close a queue task or handoff",
    "complete_outreach": "close an outreach task",
    "list_hiring_posts": "LinkedIn hiring posts, newest first",
    "add_hiring_post": "save a hiring post",
    "update_hiring_post": "change a hiring post",
    "list_stories": "STAR stories",
    "get_story": "one STAR story in full",
    "upsert_story": "save a story the user told",
    "story_gaps": "themes with no story yet",
    "duet_queue": "email and scheduling work, in order",
    "draft_email": "email draft for the user to send",
    "update_draft": "edit a waiting draft",
    "tailor_resume": "résumé for a job, post or text",
    "log_email": "track an email thread",
    "list_emails": "tracked email threads",
    "history": "outreach done, per day",
    "quarantine": "flag or clear a scam profile",
    "list_quarantine": "flagged profiles",
    "handoff": "pass work to muse or duet",
    "get_run": "state of a background run",
    "get_interview_prep": "role, résumé sent, posting",
    "get_pdf_link": "5-minute PDF download link",
    "add_job": "add a job by hand",
    "mark_job_applied": "record a sent application",
    "check_job_open": "still open, and where to apply",
    "add_interview": "add an interview round",
    "update_interview": "change an interview round",
    "setup_status": "what a new profile lacks",
    "list_searches": "job searches",
    "list_companies": "watched companies",
    "scrape_log": "scrape runs and errors",
    "run_history": "background runs and errors",
    "add_search": "add a job search",
    "update_search": "pause, resume, change",
    "add_company": "watch a career page",
    "update_company": "pause, resume, change",
    "update_profile": "fill in profile fields",
}


def short(op: Op) -> str:
    if op.name in _SHORT:
        return _SHORT[op.name]
    first = re.split(r"[.:;(]", op.description, maxsplit=1)[0].split()
    return " ".join(first[:8])


def _signature(op: Op, optional: int) -> str:
    """name(required, optional?): at most `optional` optional arguments, then an ellipsis."""
    required = op.schema.get("required") or []
    rest = [k for k in op.schema.get("properties", {}) if k not in required]
    shown = required + [f"{k}?" for k in rest[:optional]] + (["…"] if len(rest) > optional else [])
    return f"{op.name}({', '.join(shown)})"


def _lines(write: bool, optional: int) -> str:
    return "\n".join(f"{_signature(op, optional)} – {short(op)}" for op in OPS.values() if op.write == write)


_READ_INTRO = (
    f"Look things up. calls: 1-{MAX_CALLS} items {{op, args}}, run in order; batch what you need. The reply is a list "
    "in the same order: {op, result} or {op, error}. A string arg \"$0.id\" or \"$1.leads.0.id\" takes a value from the "
    "result of call 0 or 1 of this batch. ? = optional, … = more arguments: help {op: \"name\"} gives the full text and "
    "schema of an op.\nOps:\nhelp(op?) – how to use an op\n"
)
_EXECUTE_INTRO = (
    "Change things. Same calls, reply and $ references as read; read ops work here too, so one batch can look up and "
    "then act. A failed call does not stop the others; a call that references it is skipped. agent: your name (muse, "
    "claude-duet), put into every op that takes it. No op sends an email: the user does.\nOps:\n"
)


def descriptions() -> tuple:
    """(read, execute): as many optional arguments per op as fit in DESCRIPTION_CHARS."""
    for optional in range(20, -1, -1):
        texts = _READ_INTRO + _lines(False, optional), _EXECUTE_INTRO + _lines(True, optional)
        if sum(map(len, texts)) < DESCRIPTION_CHARS:
            break
    return texts


_CALLS = {"type": "array", "minItems": 1, "maxItems": MAX_CALLS,
          "items": {"type": "object", "properties": {"op": _S, "args": {"type": "object"}}, "required": ["op"]}}
READ_SCHEMA = _schema({"calls": _CALLS}, ["calls"])
EXECUTE_SCHEMA = _schema({"calls": _CALLS, "agent": _S}, ["calls"])


def help_for(names=None) -> dict:
    """Full text and schema of the named ops (comma-separated); without a name, one line per op."""
    if not names:
        return {"read": _lines(False, 99).split("\n"), "execute": _lines(True, 99).split("\n"),
                "more": "help {op: \"name\"} gives the full description and schema"}
    found = []
    for name in (n.strip() for n in str(names).split(",")):
        op = find(name)
        if op is None:
            raise ToolError(_unknown(name))
        found.append({"op": op.name, "tool": "execute" if op.write else "read", "description": op.description,
                      "schema": op.schema})
    return found[0] if len(found) == 1 else {"ops": found}


# ── Running a batch ──────────────────────────────────────────────────────────

# A whole argument value: a call number, then a path that starts with a key ("$1.5M" is plain text).
_REF = re.compile(r"\$(\d{1,2})\.([A-Za-z_][\w-]*(?:\.[\w-]+)*)")


def _unknown(name) -> str:
    return f"No op named {name!r}. help lists the ops"


def _resolve(value, done: list):
    """`value` with every "$N.path" string replaced by that value of an earlier result."""
    if isinstance(value, dict):
        return {k: _resolve(v, done) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, done) for v in value]
    match = _REF.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return value
    index, path = int(match[1]), match[2]
    if index >= len(done):
        raise ToolError(f"{value}: call {index} is not an earlier call of this batch")
    if "error" in done[index]:
        raise ToolError(f"Skipped: it uses {value}, and call {index} ({done[index]['op']}) failed")
    node = done[index]["result"]
    for step in path.split("."):
        try:
            node = node[int(step)] if isinstance(node, list) else node[step]
        except (KeyError, IndexError, ValueError, TypeError):
            raise ToolError(f"Skipped: {value} is not in the result of call {index} (empty fields are left out)")
    return node


def _object(value):
    """Some clients send a nested object or list as its JSON text."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _check(op: Op, args: dict) -> None:
    props = op.schema.get("properties", {})
    unknown = [k for k in args if k not in props]
    if unknown and not op.schema.get("additionalProperties"):
        raise ToolError(f"Unknown argument(s) {', '.join(unknown)}; {op.name} takes: {', '.join(props) or 'none'}")
    missing = [k for k in op.schema.get("required") or [] if args.get(k) in (None, "")]
    if missing:
        raise ToolError(f"Missing required argument(s): {', '.join(missing)}")


async def run_op(send, op: Op, args: dict, agent: Optional[str] = None) -> str:
    """One op as its JSON text; raises ToolError."""
    if agent and "agent" in op.schema.get("properties", {}) and not args.get("agent"):
        args = {**args, "agent": agent}
    _check(op, args)
    return await op.run(send, args)


async def run_batch(send, calls, *, write: bool, agent: Optional[str] = None, may_write=None) -> list:
    """[{op, result} | {op, error}], one per call and in order. `write`: this is execute, not read.
    `may_write` (async) raises ToolError when the connection is read-only."""
    calls = _object(calls)
    if not isinstance(calls, list) or not 1 <= len(calls) <= MAX_CALLS:
        raise ToolError(f"calls must be a list of 1 to {MAX_CALLS} items {{op, args}}")
    done = []
    for call in calls:
        name = call.get("op") if isinstance(call, dict) else None
        row = {"op": name}
        try:
            if not isinstance(name, str):
                raise ToolError("Each call must be an object {op, args}")
            args = _object(call.get("args"))
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ToolError("args must be an object")
            args = _resolve(args, done)
            if name == "help":
                row["result"] = help_for(args.get("op"))
            else:
                op = find(name)
                if op is None:
                    raise ToolError(_unknown(name))
                if op.write and not write:
                    raise ToolError(f"{name} changes data: call it with execute")
                if op.write and may_write is not None:
                    await may_write()
                row["result"] = json.loads(await run_op(send, op, args, agent))
        except ToolError as exc:
            row["error"] = str(exc)
        except Exception:
            logger.exception("MCP op %s failed", name)
            row["error"] = f"{name} failed inside JobNavigator; the error is in the backend log"
        done.append(row)
    return done
