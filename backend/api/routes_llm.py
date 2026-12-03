"""LLM helper endpoints — live model catalogs for the Settings model picker; OpenRouter's is public, OpenAI/Anthropic require a resolved API key, and results are cached ~1h per provider."""
import os
import re
import time
import logging
import httpx
from fastapi import APIRouter, HTTPException
from backend.models.db import SessionLocal
from backend.accounts.settings import get_setting

logger = logging.getLogger("jobnavigator.llm")
router = APIRouter(prefix="/llm", tags=["settings"])


@router.get("/runners")
def runner_status():
    """Container readiness only. Members never see other accounts' requirements."""
    from backend.runner_management import coordinator, enabled, account_providers
    from backend.accounts.settings import is_owner_caller
    from backend.cli_runner.protocol import SERVICES
    if not enabled():
        return {"enabled": False, "providers": []}
    with SessionLocal() as db:
        owner = is_owner_caller(db)
        visible = SERVICES.keys() if owner else account_providers(db)
    states = [dict(row) for row in coordinator.snapshot["providers"] if row["provider"] in visible]
    if coordinator.error or not states:
        states = [{"provider": provider, "state": "unknown", "required": True,
                   "message": "Waiting for runner manager; check the controller if this persists",
                   "downloaded_bytes": 0, "total_bytes": 0} for provider in visible]
    return {"enabled": True, "providers": states}


@router.post("/runners/retry", status_code=202)
def retry_runners():
    from backend.runner_management import coordinator, enabled
    from backend.accounts.settings import is_owner_caller
    with SessionLocal() as db:
        if not is_owner_caller(db):
            raise HTTPException(403, "Only the install owner can retry container provisioning")
    if not enabled():
        raise HTTPException(409, "Automatic runner management is disabled")
    coordinator.retry_requested = True
    coordinator.notify()
    return {"accepted": True}


_CACHE_TTL = 3600  # 1 hour
_cache = {}  # provider, (provider, key) for a keyed catalog, or (provider, login account) for a CLI's own -> {"at": float, "models": list}

def _resolve_key(db, provider: str) -> str:
    """The provider's API key (one per provider, so a key set while only Scoring used that
    provider counts too, R30 B4), else its env var. A member on its own Models section sees only
    its own key (get_setting never falls back to the owner's there, QA F5) and never the `.env`
    key, which is the owner's (R3-02)."""
    from backend.accounts.settings import PROVIDER_KEY_SETTINGS
    from backend.analyzer.llm_client import provider_api_key
    key = provider_api_key(db, provider)
    if key or provider not in PROVIDER_KEY_SETTINGS:
        return key
    from backend.accounts.credentials import own_login_account
    if own_login_account(db) is not None:
        return ""
    return os.getenv(PROVIDER_KEY_SETTINGS[provider].upper(), "")


def _builtin_models(provider: str) -> list:
    """The seeded default catalog entries for `provider`, shaped like a live catalog."""
    import json
    from backend.seed import DEFAULT_SETTINGS
    entries = json.loads(DEFAULT_SETTINGS["llm_models_list"][0])
    ids = sorted({e["model"] for e in entries if e.get("provider") == provider})
    return [{"id": m, "name": m} for m in ids]


async def _fetch_openrouter() -> list:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get("https://openrouter.ai/api/v1/models")
        resp.raise_for_status()
        data = resp.json().get("data", [])
    out = []
    for m in data:
        pricing = m.get("pricing") or {}
        out.append({
            "id": m.get("id"),
            "name": m.get("name") or m.get("id"),
            "context_length": m.get("context_length"),
            "prompt_price": pricing.get("prompt"),
            "completion_price": pricing.get("completion"),
        })
    return out


async def _fetch_openai(key: str) -> list:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get("https://api.openai.com/v1/models",
                                headers={"Authorization": f"Bearer {key}"})
        resp.raise_for_status()
        data = resp.json().get("data", [])
    out = []
    for m in data:
        mid = m.get("id", "")
        # Keep chat-capable families; skip embeddings/audio/image/moderation.
        if mid.startswith("gpt") or re.match(r"^(o\d|chatgpt)", mid):
            out.append({"id": mid, "name": mid})
    return out


async def _fetch_anthropic(key: str) -> list:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get("https://api.anthropic.com/v1/models?limit=1000",
                                headers={"x-api-key": key,
                                         "anthropic-version": "2023-06-01"})
        resp.raise_for_status()
        data = resp.json().get("data", [])
    return [{"id": m.get("id"), "name": m.get("display_name") or m.get("id")} for m in data]


async def _fetch_opencode_go(key: str) -> list:
    """OpenCode Go models from its OpenAI-compatible endpoint; the catalog is public, so a
    missing key still lists what exists."""
    from backend.analyzer.llm_client import OPENCODE_GO_BASE_URL
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{OPENCODE_GO_BASE_URL}/models", headers=headers)
        resp.raise_for_status()
        data = resp.json().get("data", [])
    return [{"id": m.get("id"), "name": m.get("id")} for m in data if m.get("id")]


# Claude Code's CLI takes any Claude id and has no listing command; these aliases resolve to
# the family's latest model.
CLAUDE_CODE_ALIASES = ("opus", "sonnet", "haiku", "fable")
_OPENROUTER_CLAUDE_RE = re.compile(r"anthropic/claude-(opus|sonnet|haiku|fable)-(\d+)(?:\.(\d+))?")


def _claude_code_base() -> list:
    """The built-in Claude Code list plus the aliases: what a subscription login always offers."""
    models = {m["id"]: m for m in _builtin_models("claude_code")}
    for alias in CLAUDE_CODE_ALIASES:
        models[alias] = {"id": alias, "name": f"{alias} (latest)"}
    return list(models.values())


def claude_ids_from_openrouter(models: list) -> list:
    """The Claude ids the CLI takes, read off OpenRouter's catalog: `anthropic/claude-x-y.z` is
    `claude-x-y-z`. Suffixed variants (`:free`, `-fast`) and families older than 4.6 (Haiku 4.5)
    are left out."""
    out = []
    for m in models:
        match = _OPENROUTER_CLAUDE_RE.fullmatch(m.get("id") or "")
        if not match:
            continue
        family, major, minor = match.group(1), int(match.group(2)), int(match.group(3) or 0)
        if (major, minor) < ((4, 5) if family == "haiku" else (4, 6)):
            continue
        out.append(f"claude-{family}-{match.group(2)}" + (f"-{match.group(3)}" if match.group(3) else ""))
    return out


async def claude_code_catalog() -> list:
    """Built-in list, aliases and the Claude ids of OpenRouter's public catalog (raises when down)."""
    models = {m["id"]: m for m in _claude_code_base()}
    for mid in claude_ids_from_openrouter(await _fetch_openrouter()):
        models.setdefault(mid, {"id": mid, "name": mid})
    return list(models.values())


async def _fetch_antigravity(account) -> list:
    from backend.analyzer import runner_client
    return await runner_client.list_models("antigravity_cli", account)


async def refresh_antigravity(account) -> list:
    """A fresh listing of what Antigravity serves `account`'s login (None = the install's); raises
    instead of answering from the cache."""
    models = sorted(await _fetch_antigravity(account), key=lambda m: m["id"])
    _cache[("antigravity_cli", account)] = {"at": time.time(), "models": models}
    return models


@router.post("/models/refresh")
async def refresh_models():
    """Sync the model catalog of the subscription CLIs this account uses now (the daily model sync
    does the same). 403 for a member that inherits the owner's Models section, 409 while one runs."""
    from backend.accounts.settings import SettingNotWritable, write_targets
    from backend.job_monitor import JobAlreadyRunningError, tracked_run
    from backend.model_sync import summary_text, sync_models
    with SessionLocal() as db:
        try:
            write_targets(db, ["llm_models_list"])
        except SettingNotWritable:
            raise HTTPException(403, "This account uses the owner's models; only the owner can refresh them")
    try:
        async with tracked_run("model_sync", "manual") as run:
            result = await sync_models()
            run.summary = summary_text(result)
            return result
    except JobAlreadyRunningError:
        raise HTTPException(409, "model_sync is already running")


@router.get("/efforts")
async def list_efforts():
    """Reasoning-effort values per provider for the Settings pickers; a provider not listed takes none."""
    from backend.analyzer.llm_client import REASONING_EFFORTS
    return {"efforts": {p: list(v) for p, v in REASONING_EFFORTS.items()}}


@router.get("/models")
async def list_models(provider: str = "openrouter"):
    """Live model catalog for a provider, cached ~1h; openrouter needs no key, openai/claude_api use a configured key or env fallback (400 if none, 502 if the provider rejects it); claude_code borrows the Anthropic key, and without one serves the built-in list, the CLI aliases and the Claude ids on OpenRouter; antigravity_cli asks the CLI itself, with the account's own login."""
    now = time.time()
    db = SessionLocal()
    key = ""
    login = None
    try:
        if provider == "openrouter":
            pass
        elif provider == "opencode_go":
            # Go's catalog is public: an empty key (none set, or a member on own without one)
            # still lists it; a key, when set, is the account's own (cached per key below).
            key = _resolve_key(db, "opencode_go")
        elif provider in ("openai", "claude_api", "claude_code"):
            # Claude Code (subscription) serves the same models as Claude API, so it
            # shares the Anthropic catalog — resolved via any configured Anthropic key.
            key_provider = "claude_api" if provider == "claude_code" else provider
            key = _resolve_key(db, key_provider)
            if not key and provider != "claude_code":
                label = "OpenAI" if provider == "openai" else "Anthropic"
                raise HTTPException(400, f"No {label} API key configured — set one in Settings first.")
        elif provider == "antigravity_cli":
            from backend.accounts.credentials import own_login_account
            login = own_login_account(db)
        else:
            raise HTTPException(400, f"Live model search is not supported for provider '{provider}'.")
    finally:
        db.close()

    # MT-15: a keyed catalog is cached per key, so an account with its own key never gets the
    # list another account's key fetched (an OpenAI org's catalog can differ).
    # (in memory only, like the key itself; never logged or returned)
    cache_key = (provider, key) if key else provider
    if provider == "antigravity_cli":   # per login: another account's may serve other models
        cache_key = (provider, login)
    hit = _cache.get(cache_key)
    if hit and (now - hit["at"]) < _CACHE_TTL:
        return {"models": hit["models"], "cached": True}
    if provider == "openrouter":
        fetch = _fetch_openrouter()
    elif provider == "opencode_go":
        fetch = _fetch_opencode_go(key)
    elif provider == "antigravity_cli":
        fetch = _fetch_antigravity(login)
    elif provider == "claude_code" and not key:
        fetch = claude_code_catalog()
    else:
        fetch = _fetch_openai(key) if provider == "openai" else _fetch_anthropic(key)

    from backend.cli_runner.protocol import NonRetryableLLMError
    try:
        models = await fetch
    except HTTPException:
        raise
    except NonRetryableLLMError as e:   # a runner's own message: not logged in, not ready, ...
        logger.warning("model fetch failed (%s): %s", provider, e)
        if hit:
            return {"models": hit["models"], "cached": True, "stale": True}
        raise HTTPException(502, str(e))
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403):
            raise HTTPException(502, "The provider rejected the configured API key.")
        logger.warning("model fetch failed (%s): %s", provider, e)
        if hit:
            return {"models": hit["models"], "cached": True, "stale": True}
        if provider == "claude_code" and not key:
            return {"models": _claude_code_base(), "cached": False, "builtin": True}
        raise HTTPException(502, "Could not reach the provider's model catalog.")
    except Exception as e:
        logger.warning("model fetch failed (%s): %s", provider, e)
        if hit:
            return {"models": hit["models"], "cached": True, "stale": True}
        if provider == "claude_code" and not key:
            return {"models": _claude_code_base(), "cached": False, "builtin": True}
        raise HTTPException(502, "Could not reach the provider's model catalog.")

    models = [m for m in models if m.get("id")]
    models.sort(key=lambda m: m["id"])
    _cache[cache_key] = {"at": now, "models": models}
    return {"models": models, "cached": False}
