"""Keep the model catalog (`llm_models_list`) in step with what the subscription CLIs serve.

Claude Code has no listing command: its ids come from OpenRouter's public catalog plus the
CLI's own aliases, and are only ever added. Antigravity lists its models itself, so after a
successful listing the entries it no longer serves are removed, except those added by hand.

Every id offered is recorded in `llm_seeded_models`, the list the startup seeding uses, so a
model the user deleted stays deleted and startup never re-adds one removed here. The install's
list uses the install row; a member with its own Models section has a row of its own, since one
shared row would keep an id offered to the owner from ever reaching the member. A removed id is
also marked `sync-removed:<key>`: if Antigravity serves it again it comes back.

The provider and model settings themselves are never changed.
"""
import json
import logging

from backend.models.db import SessionLocal, Setting

logger = logging.getLogger("jobnavigator.model_sync")

SYNC_PROVIDERS = ("claude_code", "antigravity_cli")
_SLOTS = ("llm", "scoring_llm", "llm_fallback", "cv_tailor_llm", "cover_letter_llm", "autofill_llm", "email_llm",
          "curator_llm", "curator_fallback_llm")
_LIST, _SEEN = "llm_models_list", "llm_seeded_models"
_REMOVED = "sync-removed:"


def _key(m) -> str:
    return f'{m.get("provider")}|{m.get("model")}'


def _json_list(value) -> list:
    try:
        data = json.loads(value or "[]")
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def selected_models(db) -> list:
    """[(slot, provider, model)] the current account's model settings name."""
    from backend.accounts.settings import get_setting
    return [(slot, get_setting(db, f"{slot}_provider") or "", get_setting(db, f"{slot}_model") or "")
            for slot in _SLOTS]


def providers_in_use(db) -> list:
    """The syncable providers the current account's model settings use."""
    used = {provider for _slot, provider, _model in selected_models(db)}
    return [p for p in SYNC_PROVIDERS if p in used]


def apply_models(db, target, fetched: dict) -> dict:
    """Merge `fetched` ({provider: [model ids]}, each non-empty) into the list of `target`
    (None = the install, else a member id). Returns {"added": [...], "removed": [...]}. Commits."""
    from backend.accounts.settings import put_setting
    from backend.seed import DEFAULT_SETTINGS
    rows = {k: db.query(Setting).filter(Setting.key == k, Setting.account_id.is_(None) if target is None
                                        else Setting.account_id == target).first() for k in (_LIST, _SEEN)}
    seeded = DEFAULT_SETTINGS[_LIST][0]
    before = _json_list(rows[_LIST].value if rows[_LIST] is not None else seeded)
    current = [m for m in before if isinstance(m, dict)]
    stored = [k for k in _json_list(rows[_SEEN].value if rows[_SEEN] is not None else "[]") if isinstance(k, str)]
    seen = set(stored) | {_key(m) for m in _json_list(seeded)} | {_key(m) for m in current}
    have = {_key(m) for m in current}
    added, removed = [], []
    for provider, ids in fetched.items():
        for model in ids:
            entry = {"provider": provider, "model": model}
            key = _key(entry)
            if key not in have and (key not in seen or _REMOVED + key in seen):
                current.append(entry)
                have.add(key)
                added.append(entry)
            seen.add(key)
            seen.discard(_REMOVED + key)
        if provider == "antigravity_cli" and ids:
            gone = [m for m in current if m.get("provider") == provider
                    and m.get("model") not in ids and not m.get("custom")]
            current = [m for m in current if m not in gone]
            removed += [{"provider": provider, "model": m.get("model")} for m in gone]
            seen |= {_REMOVED + _key(m) for m in gone}
    if current != before:
        put_setting(db, _LIST, json.dumps(current), account_id=target)
    if seen != set(stored):
        put_setting(db, _SEEN, json.dumps(sorted(seen)), account_id=target)
    db.commit()
    return {"added": added, "removed": removed}


def _scope():
    """(write target, providers in use, login account) of the current account. SettingNotWritable
    when it inherits the owner's Models section."""
    from backend.accounts.credentials import own_login_account
    from backend.accounts.settings import write_targets
    db = SessionLocal()
    try:
        target = write_targets(db, [_LIST])[_LIST]
        return target, providers_in_use(db), own_login_account(db)
    finally:
        db.close()


def has_work() -> bool:
    """Whether the current account has a list of its own to sync and a provider to sync it with."""
    from backend.accounts.settings import SettingNotWritable
    try:
        return bool(_scope()[1])
    except SettingNotWritable:
        return False


async def sync_models() -> dict:
    """Sync the current account's catalog. A provider that cannot be listed is reported in
    `errors` and changes nothing. Raises SettingNotWritable for a member on 'inherit'."""
    from backend.api import routes_llm
    target, providers, login = _scope()
    fetched, errors = {}, {}
    for provider in providers:
        try:
            if provider == "antigravity_cli":
                models = await routes_llm.refresh_antigravity(login)
            else:
                models = await routes_llm.claude_code_catalog()
        except Exception as e:
            logger.warning("Model list of %s not refreshed: %s", provider, e)
            errors[provider] = str(e)[:300] or type(e).__name__
            continue
        ids = list(dict.fromkeys(m["id"] for m in models if m.get("id")))
        if ids:
            fetched[provider] = ids
        else:
            errors[provider] = "no models returned"
    result = {"providers": providers, "errors": errors, "added": [], "removed": [], "unserved": []}
    db = SessionLocal()
    try:
        if fetched:
            result.update(apply_models(db, target, fetched))
        served = fetched.get("antigravity_cli")
        if served:
            result["unserved"] = [{"setting": f"{slot}_model", "provider": provider, "model": model}
                                  for slot, provider, model in selected_models(db)
                                  if provider == "antigravity_cli" and model and model not in served]
    finally:
        db.close()
    for u in result["unserved"]:
        logger.warning("%s is set to %s, which Antigravity CLI no longer serves: pick another in "
                       "Settings › Models", u["setting"], u["model"])
    return result


def summary_text(result: dict) -> str:
    """The JobRun summary of one sync."""
    if not result["providers"]:
        return "No subscription CLI in use"
    parts = [f"{len(result['added'])} added", f"{len(result['removed'])} removed"]
    if result["unserved"]:
        parts.append("selected but no longer served: "
                     + ", ".join(sorted({u["model"] for u in result["unserved"]})))
    parts += [f"{p} failed: {e}" for p, e in result["errors"].items()]
    return "; ".join(parts)
