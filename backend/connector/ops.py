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
from backend.connector.tools import MAX_ROWS, ToolError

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
    "was really taken. Nothing is emailed until the user taps Send."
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


_S = {"type": "string"}


def _schema(props: dict, required=()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


_REST_OPS = (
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
