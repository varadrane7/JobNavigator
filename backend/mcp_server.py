"""MCP server at /api/mcp: two tools, `read` and `execute`, for MCP clients such as claude.ai,
Claude Desktop and Claude Code.

It is the only MCP server of JobNavigator. Each tool takes a list of calls `{op, args}`; the
ops, their short texts and the batch rules are in backend/connector/ops.py. The ops' own
names stay callable as tools (old schedules use them) but are not listed.

Each op is a request to this backend's own REST API, sent in-process (no socket) with
the caller's own credentials (`_FORWARDED`). The auth middleware in
`backend.main` therefore checks the call exactly as it checks a REST call: the
install password, the account, the account's data scope. This module holds no query logic.

Transport: streamable HTTP, stateless, plain JSON replies (no SSE stream, no session).
See docs/MCP.md for the client setup.
"""
import json
import time
from contextlib import asynccontextmanager
from typing import Optional

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.server.mcpserver.tools.base import Tool as _SdkTool
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from backend.connector import ops

PATH = "/api/mcp"
# Every header the auth middleware reads: the two of an API client and the cookies of
# a browser session. Whatever let the MCP request in must also let the tool's request
# in; a subset made the tool fail with a 401 after the MCP request itself passed.
_FORWARDED = ("x-api-key", "x-account-token", "cookie")


class _Server(MCPServer):
    async def list_tools(self):
        return [t for t in await super().list_tools() if t.name in ("read", "execute")]


server = _Server("JobNavigator", instructions=ops.INSTRUCTIONS)


def _bearer_of(ctx: Optional[Context]) -> str:
    """The connector access token the MCP request was let in with (see main.py), else ""."""
    sent = (ctx.headers if ctx is not None else None) or {}
    if sent.get("x-api-key") or sent.get("x-account-token"):
        return ""   # the middleware lets these in first and ignores the bearer
    scheme, _, value = (sent.get("authorization") or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


async def _require_write(ctx: Optional[Context]) -> None:
    """A connection made with a read-only connector token cannot run a write tool."""
    token = _bearer_of(ctx)
    if not token:
        return
    from fastapi.concurrency import run_in_threadpool
    from backend.connector import tokens
    from backend.models.db import SessionLocal

    def _scope():
        db = SessionLocal()
        try:
            return tokens.access(db, token)[1]
        finally:
            db.close()
    if await run_in_threadpool(_scope) != "write":
        raise ops.ToolError("This connection can only read. Connect again and tick "
                        "\"Also let it make changes\" to use this.")


class _Caller:
    """Sends one op's REST request on this backend as the caller of the MCP tool."""

    def __init__(self, ctx: Context):
        sent = ctx.headers or {}
        self.headers = {name: sent[name] for name in _FORWARDED if sent.get(name)}
        if _bearer_of(ctx):
            # A connector token (claude.ai): it opens this in-process call only with the
            # per-process secret, never the REST API from outside (main._connector_bearer_auth).
            from backend.connector import tokens
            self.headers["authorization"] = sent["authorization"]
            self.headers[tokens.INTERNAL_HEADER] = tokens.INTERNAL_KEY
        # The dashboard address as this request saw it, for links; "" when not known.
        host = sent.get("x-forwarded-host") or sent.get("host")
        self.origin = f"{sent.get('x-forwarded-proto') or 'http'}://{host}" if host else ""

    async def __call__(self, method: str, path: str, *, params=None, body=None) -> httpx.Response:
        from backend.main import app  # at call time: backend.main imports this module
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://jobnavigator") as client:
            return await client.request(method, path, params=params, json=body, headers=self.headers)


async def _log_call(tool: str, agent, names: list, errors: int, chars: int, started: float) -> None:
    """One activity row per MCP call: which ops ran, and what the reply cost."""
    from fastapi.concurrency import run_in_threadpool
    from backend.activity import log_activity
    details = {"agent": agent, "ops": names, "errors": errors, "chars_out": chars,
               "ms": round((time.monotonic() - started) * 1000)}
    message = f"{tool}: {', '.join(map(str, names))}" + (f" ({errors} failed)" if errors else "")
    await run_in_threadpool(log_activity, "mcp", message[:500], None, details)


class _Tool(_SdkTool):
    """`read`, `execute` or an op under its own name. The arguments arrive as the client sent them."""

    async def run(self, arguments, context, convert_result=False):
        arguments, started = arguments or {}, time.monotonic()
        agent = arguments.get("agent") if isinstance(arguments.get("agent"), str) else None
        names, errors, text = [self.name], 1, ""
        try:
            if self.name in ("read", "execute"):
                done = await ops.run_batch(_Caller(context), arguments.get("calls"), write=self.name == "execute",
                                           agent=agent, may_write=lambda: _require_write(context))
                names, errors = [row["op"] for row in done], sum("error" in row for row in done)
                text = json.dumps(done, ensure_ascii=False, separators=(",", ":"))
            else:
                op = ops.find(self.name)
                if op.write:
                    await _require_write(context)
                text, errors = await ops.run_op(_Caller(context), op, arguments), 0
        except ops.ToolError as exc:
            text = str(exc)
            raise ToolError(text) from exc
        except Exception as exc:
            raise UnexpectedToolError(f"Error executing tool {self.name}") from exc
        finally:
            await _log_call(self.name, agent, names, errors, len(text), started)
        return self.fn_metadata.convert_result(text) if convert_result else text


async def _placeholder(ctx: Context) -> str:
    """Never called: _Tool.run does the work. It gives the SDK its call plumbing."""
    raise ToolError("not callable")


def _register() -> None:
    # structured_output=False: the reply is JSON text, sent one time.
    template = _SdkTool.from_function(_placeholder, name="placeholder", structured_output=False)
    registered = server._tool_manager._tools   # the SDK takes a function only; these have a JSON schema

    def add(name, description, schema, write):
        registered[name] = _Tool(
            fn=template.fn, name=name, description=description, parameters=schema,
            fn_metadata=template.fn_metadata, is_async=True, context_kwarg=template.context_kwarg,
            annotations=ToolAnnotations(readOnlyHint=not write, destructiveHint=False,
                                        idempotentHint=not write, openWorldHint=write))

    read_text, execute_text = ops.descriptions()
    add("read", read_text, ops.READ_SCHEMA, False)
    add("execute", execute_text, ops.EXECUTE_SCHEMA, True)
    for op in (*ops.OPS.values(), *ops.ALIASES.values()):
        add(op.name, op.description, op.schema, op.write)


_register()


# ── ASGI endpoint ────────────────────────────────────────────────────────────

class _Endpoint:
    """The ASGI app behind the `/api/mcp` route.

    The SDK's session manager starts one time per instance, and the app lifespan starts
    more than one time in a test run. `run()` therefore builds a new HTTP app for each
    lifespan, and this object stays the stable route target.
    """

    def __init__(self):
        self._app = None

    async def __call__(self, scope, receive, send):
        if self._app is None:  # the app lifespan did not start (some test clients)
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"MCP server is not started"})
            return
        await self._app(scope, receive, send)

    @asynccontextmanager
    async def run(self):
        app = server.streamable_http_app(
            streamable_http_path=PATH, stateless_http=True, json_response=True,
            # The SDK's Host and Origin allowlist guards servers that have no auth on
            # localhost. Here the auth middleware rejects each request without the
            # install password header, and the public host name is not known in advance.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        async with server.session_manager.run():
            self._app = app
            try:
                yield
            finally:
                self._app = None


endpoint = _Endpoint()
