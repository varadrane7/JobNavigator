"""GET /setup-status: what the calling account still lacks before JobNavigator can work for it.

One source for the "Finish setup" card on Today and the connector's `setup_status` op. It answers
yes or no for each part, never a key, a login or an address.
"""
import os

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.models.db import Company, Resume, Search, get_db

router = APIRouter(prefix="/setup-status", tags=["settings"])


def ai_connected(db) -> bool:
    """The Primary provider has the key or login a call needs. A local server (Ollama, LM Studio)
    always has an address, so it counts as connected; nothing is called here."""
    from backend.accounts import credentials as C
    from backend.accounts.settings import PROVIDER_KEY_SETTINGS
    from backend.analyzer.llm_client import NonRetryableLLMError, resolve_llm_config
    from backend.api import routes_credentials as logins
    from backend.api.routes_llm import _resolve_key
    provider = resolve_llm_config("", db=db)["provider"]
    if provider in PROVIDER_KEY_SETTINGS:
        return bool(_resolve_key(db, provider))
    if provider == "claude_code":
        try:
            return bool(C.claude_code_token(db) or os.getenv(C.CLAUDE_TOKEN_ENV, ""))
        except NonRetryableLLMError:     # a member with its own Models section and no token
            return False
    member = C.own_login_account(db)     # None: the install's logins (the owner, or a member that inherits them)
    if provider == "codex_cli":
        return logins._codex_logged_in(C.codex_home(member) if member else os.path.expanduser(logins.DEFAULT_CODEX_HOME))
    if provider == "antigravity_cli":
        return logins._agy_logged_in(C.agy_home(member) if member else os.path.expanduser(logins.DEFAULT_AGY_HOME))
    return True


def _has_resume(db) -> bool:
    from backend.seed import is_sample_resume
    return any(not is_sample_resume(r) for r in db.query(Resume).filter(Resume.is_base == True).all())  # noqa: E712


def _has_profile(db) -> bool:
    """A name or an email, and some résumé content to write from."""
    from backend.accounts.owned import get_persona
    persona = get_persona(db, create=False)
    if persona is None:
        return False
    contact, content = persona.contact or {}, persona.resume_content or {}
    return bool(any(contact.get(k) for k in ("first_name", "last_name", "name", "email"))
                and (content.get("experience") or content.get("summary")))


def _has_search(db) -> bool:
    """A search the account added: the built-in extension searches come with every account."""
    from backend.scraper.search_modes import is_extension
    return any(not is_extension(mode) for (mode,) in db.query(Search.search_mode).all())


def _linkedin_signed_in() -> bool:
    from backend.api.routes_linkedin import session_status
    return session_status("main")["status"] == "ok"


@router.get("", summary="What this account still has to set up")
def setup_status(db: Session = Depends(get_db)):
    """`{complete, items: [{id, label, done, required, path, next}]}` for the caller's own account; `next` is the step to take and is null once done. `complete` looks at the required items only."""
    items = [
        ("ai_provider", "AI provider", True, ai_connected(db), "/settings#models",
         "Choose a provider in Settings › Models and add its key or login."),
        ("resume", "Résumé", True, _has_resume(db), "/resumes",
         "Add your résumé on the Résumés screen."),
        ("searches", "Searches", True, _has_search(db), "/searches",
         "Add a job search on the Searches screen, or ask your AI agent to add one."),
        ("profile", "Profile", False, _has_profile(db), "/persona",
         "Import your résumé on the Persona screen, or ask your AI agent to fill in the profile."),
        ("companies", "Companies", False, db.query(Company.id).first() is not None, "/companies",
         "Add companies to watch on the Companies screen, or ask your AI agent to add them."),
        ("linkedin", "LinkedIn session", False, _linkedin_signed_in(), "/settings#linkedin",
         "Sign in to LinkedIn in Settings › LinkedIn. Only LinkedIn Personal searches need it."),
    ]
    return {"complete": all(done for _id, _label, required, done, *_ in items if required),
            "items": [{"id": id_, "label": label, "done": done, "required": required, "path": path,
                       "next": None if done else step}
                      for id_, label, required, done, path, step in items]}
