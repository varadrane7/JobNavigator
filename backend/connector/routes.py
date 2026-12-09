"""`/api/connector`: the connector tools' REST route for /api/mcp, and the Settings API.

The tools in connector/tools.py are served by the MCP server at /api/mcp (backend/mcp_server.py).
Like its other tools, each call there is one in-process request to this backend: here, to
`/api/connector/tools/<name>`. The auth middleware therefore lets it in and picks the account
exactly as for any REST call (install password, account token, browser session, or a connector
bearer token with the per-process secret), and a read-only connector token may send only the GET
of a read tool. A write tool is POSTed.
"""
import json
import logging
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from backend.accounts import auth as acct_auth
from backend.accounts.context import current_account
from backend.connector import oauth, tokens, tools
from backend.models.db import get_db

logger = logging.getLogger("jobnavigator.connector")
router = APIRouter(tags=["connector"])


def _run(db, name: str, args, can_write: bool) -> Response:
    """The tool's JSON text; a ToolError is a 422 whose detail is the message for the model."""
    try:
        text = tools.call(db, name, args, can_write)
    except tools.ToolError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        db.rollback()
        logger.exception("connector tool %s failed", name)
        raise HTTPException(status_code=500, detail=f"{name} failed inside JobNavigator; the error is in the backend log")
    return Response(content=text, media_type="application/json")


@router.get("/api/connector/tools/{name}", include_in_schema=False)
def run_read_tool(name: str, arguments: str = "", db: Session = Depends(get_db)):
    """A read tool; `arguments` is its JSON object of arguments."""
    try:
        args = json.loads(arguments) if arguments else {}
    except ValueError:
        raise HTTPException(status_code=422, detail="arguments must be a JSON object")
    return _run(db, name, args, can_write=False)


@router.post("/api/connector/tools/{name}", include_in_schema=False)
def run_tool(name: str, arguments: Optional[dict] = Body(None), db: Session = Depends(get_db)):
    """Any tool, write tools included; the body is its arguments."""
    return _run(db, name, arguments or {}, can_write=True)


# ── Settings API ─────────────────────────────────────────────────────────────

def _me(db) -> dict:
    accounts = acct_auth.cached_accounts(db)
    account = acct_auth._find(accounts, current_account.get())
    if account is None and len(accounts) == 1:
        account = accounts[0]
    if account is None:
        raise HTTPException(status_code=401, detail=acct_auth.ACCOUNT_REQUIRED)
    return account


@router.get("/api/connector", summary="Where MCP clients connect, and the tools they get")
def connector_info(request: Request, db: Session = Depends(get_db)):
    """The connector URL to paste into an MCP client, how many times this account revoked its connections, and the tool list."""
    account = _me(db)
    return {"url": oauth.resource_url(request), "revoked": tokens.epoch(db, account["id"]),
            "tools": [{"name": t.name, "title": t.title, "write": t.write, "description": t.description}
                      for t in tools.TOOLS]}


@router.post("/api/connector/token", summary="Make a connector token for an agent or script")
def connector_token(body: dict, request: Request, db: Session = Depends(get_db)):
    """Body `{scope: "read" | "write", label}`. Returns `{token, url, scope, expires_in}`: a bearer token for the caller's own account, valid a year, shown once. For clients that cannot sign in with OAuth (Claude Code, other agents); it opens the connector tools only."""
    account = _me(db)
    scope = (body or {}).get("scope") or "read"
    if scope not in tokens.SCOPES:
        raise HTTPException(status_code=422, detail="scope must be read or write")
    label = str((body or {}).get("label") or "token")[:80]
    logger.info("connector: %s made a %s token (%s)", account.get("name"), scope, label)
    return {"token": tokens.make_access(db, account, scope, label, ttl=tokens.STATIC_SECONDS),
            "url": oauth.resource_url(request), "scope": scope, "expires_in": tokens.STATIC_SECONDS}


@router.post("/api/connector/revoke", summary="Disconnect every MCP client of this account")
def connector_revoke(db: Session = Depends(get_db)):
    """Every connector token of the caller's account stops working at once: OAuth connections (claude.ai) and tokens made in Settings. Clients must connect again."""
    account = _me(db)
    return {"revoked": tokens.revoke_all(db, account["id"])}
