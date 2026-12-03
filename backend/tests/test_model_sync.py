"""The model catalog sync: what is added, removed and left alone, per account."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import model_sync
from backend.accounts.context import unscoped, use_account
from backend.accounts.settings import SettingNotWritable, _account_row, install_row, put_setting
from backend.api import routes_llm
from backend.models.db import Account, SectionPolicy
from backend.seed import DEFAULT_SETTINGS, migrate_llm_settings
from backend.tests.r4_support import client, set_setting  # noqa: F401

AGY = "antigravity_cli"


@pytest.fixture
def accounts(test_db):
    a = test_db.query(Account).filter(Account.role == "owner").one()
    b = Account(name="Partner", role="member")
    test_db.add(b)
    test_db.commit()
    return a.id, b.id


def e(provider, model, **kw):
    return {"provider": provider, "model": model, **kw}


def saved(db, account=None):
    db.expire_all()
    row = install_row(db, "llm_models_list") if account is None else _account_row(db, account, "llm_models_list")
    return json.loads(row.value)


@pytest.fixture
def served(monkeypatch):
    state = {AGY: ["g-low", "g-high"], "claude_code": ["claude-opus-5", "opus", "claude-opus-9"], "logins": []}

    async def agy(provider, account_id=None):
        state["logins"].append(account_id)
        if isinstance(state[AGY], Exception):
            raise state[AGY]
        return [{"id": m, "name": m} for m in state[AGY]]

    async def claude():
        return [{"id": m, "name": m} for m in state["claude_code"]]

    monkeypatch.setattr("backend.analyzer.runner_client.list_models", agy)
    monkeypatch.setattr(routes_llm, "claude_code_catalog", claude)
    yield state
    routes_llm._cache.clear()


@pytest.fixture
def owner_list(test_db):
    for slot in model_sync._SLOTS:
        set_setting(test_db, f"{slot}_provider", "")
        set_setting(test_db, f"{slot}_model", "")
    set_setting(test_db, "llm_provider", AGY)
    set_setting(test_db, "llm_model", "g-old")
    set_setting(test_db, "llm_models_list", json.dumps([
        e(AGY, "g-old"), e(AGY, "mine", custom=True), e("openai", "x"), e("claude_code", "claude-opus-5")]))
    set_setting(test_db, "llm_seeded_models", "[]")
    return test_db


@pytest.mark.asyncio
async def test_antigravity_is_authoritative_and_custom_entries_stay(owner_list, served, caplog):
    result = await model_sync.sync_models()
    assert saved(owner_list) == [e(AGY, "mine", custom=True), e("openai", "x"), e("claude_code", "claude-opus-5"),
                                 e(AGY, "g-high"), e(AGY, "g-low")]
    assert result["removed"] == [e(AGY, "g-old")]
    # the selection is reported, never changed
    assert result["unserved"] == [{"setting": "llm_model", "provider": AGY, "model": "g-old"}]
    assert install_row(owner_list, "llm_model").value == "g-old"
    assert "g-old" in caplog.text
    assert "claude_code" not in result["providers"]   # not in use
    assert (await model_sync.sync_models())["added"] == []


@pytest.mark.asyncio
async def test_a_deleted_model_stays_deleted_and_a_removed_one_can_return(owner_list, served):
    await model_sync.sync_models()
    set_setting(owner_list, "llm_models_list",
                json.dumps([m for m in saved(owner_list) if m["model"] != "g-low"]))
    served[AGY] = ["g-low", "g-high", "g-old"]
    result = await model_sync.sync_models()
    assert result["added"] == [e(AGY, "g-old")]        # removed by the sync, served again
    set_setting(owner_list, "llm_models_list",
                json.dumps([m for m in saved(owner_list) if m["model"] != "g-old"]))
    assert (await model_sync.sync_models())["added"] == []   # now the user's own deletion


@pytest.mark.asyncio
async def test_startup_does_not_restore_what_the_sync_removed(owner_list, served):
    set_setting(owner_list, "llm_models_list", DEFAULT_SETTINGS["llm_models_list"][0])
    await model_sync.sync_models()
    with unscoped():
        migrate_llm_settings(owner_list)
    assert {m["model"] for m in saved(owner_list) if m["provider"] == AGY} == {"g-low", "g-high"}


@pytest.mark.parametrize("answer", [RuntimeError("agy models failed"), []])
@pytest.mark.asyncio
async def test_a_failed_or_empty_listing_changes_nothing(owner_list, served, answer):
    before = saved(owner_list)
    served[AGY] = answer
    result = await model_sync.sync_models()
    assert saved(owner_list) == before
    assert AGY in result["errors"] and result["unserved"] == []


@pytest.mark.asyncio
async def test_claude_only_adds(owner_list, served):
    set_setting(owner_list, "llm_provider", "claude_code")
    set_setting(owner_list, "llm_models_list", json.dumps([e("claude_code", "claude-gone")]))
    result = await model_sync.sync_models()
    assert saved(owner_list) == [e("claude_code", "claude-gone"), e("claude_code", "claude-opus-9")]
    assert result["removed"] == []


@pytest.mark.asyncio
async def test_a_curator_slot_counts_as_in_use(owner_list, served):
    set_setting(owner_list, "llm_provider", "openai")
    assert not model_sync.has_work()
    set_setting(owner_list, "curator_llm_provider", AGY)
    assert model_sync.has_work()
    assert (await model_sync.sync_models())["providers"] == [AGY]


@pytest.mark.asyncio
async def test_members_list_is_its_own(owner_list, accounts, served):
    a, b = accounts
    await model_sync.sync_models()                     # the owner was offered g-low, g-high
    owner_before = saved(owner_list)
    with use_account(b):
        assert not model_sync.has_work()               # inherits the owner's list
        with pytest.raises(SettingNotWritable):
            await model_sync.sync_models()
    owner_list.add(SectionPolicy(account_id=b, section="models", mode="own"))
    put_setting(owner_list, "llm_provider", AGY, account_id=b)
    put_setting(owner_list, "llm_models_list", json.dumps([e(AGY, "g-old")]), account_id=b)
    owner_list.commit()
    served[AGY] = ["g-high"]
    with use_account(b):
        result = await model_sync.sync_models()
    assert result["added"] == [e(AGY, "g-high")]
    assert saved(owner_list, b) == [e(AGY, "g-high")]
    assert saved(owner_list) == owner_before
    assert served["logins"][-1] == b
    # startup keeps what the sync removed from the member's list gone
    with unscoped():
        seen = set(json.loads(install_row(owner_list, "llm_seeded_models").value))
        install_row(owner_list, "llm_seeded_models").value = json.dumps(sorted(
            k for k in seen if not k.startswith(AGY)))
        put_setting(owner_list, "llm_seeded_models", json.dumps(sorted(
            f"{AGY}|{m['model']}" for m in json.loads(DEFAULT_SETTINGS["llm_models_list"][0])
            if m["provider"] == AGY)), account_id=b)
        owner_list.commit()
        migrate_llm_settings(owner_list)
    assert [m for m in saved(owner_list, b) if m["provider"] == AGY] == [e(AGY, "g-high")]


def test_refresh_endpoint(client, owner_list, accounts, served):
    r = client.post("/api/llm/models/refresh")
    assert r.status_code == 200 and r.json()["removed"] == [e(AGY, "g-old")]
    assert r.json()["unserved"][0]["model"] == "g-old"
    client.headers["X-Test-Act-As"] = str(accounts[1])
    assert client.post("/api/llm/models/refresh").status_code == 403


def test_daily_job_counts_from_the_last_run(monkeypatch):
    import backend.scheduler as S
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(S, "_last_scheduled_run", lambda job: now - timedelta(hours=2))
    assert S.next_model_sync_time(now) == now + timedelta(hours=22)
    monkeypatch.setattr(S, "_last_scheduled_run", lambda job: None)
    assert S.next_model_sync_time(now) == now + timedelta(minutes=5)


@pytest.mark.asyncio
async def test_scheduled_run_is_tracked_only_where_there_is_work(owner_list, accounts, served):
    import backend.scheduler as S
    from backend.models.db import JobRun
    await S.run_model_sync()
    with unscoped():
        runs = owner_list.query(JobRun).filter(JobRun.job_type == "model_sync").all()
    assert len(runs) == 1 and "g-old" in runs[0].result_summary
