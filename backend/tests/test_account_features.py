"""Per-account feature switches (backend/accounts/features.py): the owner makes a member
scraper-only; its screens are reported off and its per-account background jobs skip it."""
import pytest

from backend.tests.r4_support import ACT_AS, client  # noqa: F401 — fixture

ALL = ["emails", "gmail", "people", "telegram", "today"]


def _member(db, name="Member"):
    import backend.models.db as db_mod
    member = db_mod.Account(name=name, role="member", color=db_mod.ACCOUNT_COLORS[1])
    db.add(member)
    db.commit()
    return member


def _owner_id(db):
    import backend.models.db as db_mod
    return db.query(db_mod.Account).filter(db_mod.Account.role == "owner").one().id


def test_owner_switches_features_off_for_a_member(client, test_db):
    member = _member(test_db)
    r = client.patch(f"/api/accounts/{member.id}", json={"disabled_features": ALL})
    assert r.status_code == 200, r.text
    rows = {a["id"]: a for a in client.get("/api/accounts").json()["accounts"]}
    assert rows[str(member.id)]["disabled_features"] == ALL
    me = client.get("/api/auth/me", headers={ACT_AS: str(member.id)}).json()["account"]
    assert me["disabled_features"] == ALL
    assert client.get("/api/auth/me").json()["account"]["disabled_features"] == []
    # the map never shows up among the settings
    assert "account_disabled_features" not in client.get("/api/settings").json()
    assert client.patch(f"/api/accounts/{member.id}", json={"disabled_features": []}).status_code == 200
    assert client.get("/api/accounts").json()["accounts"][1]["disabled_features"] == []


def test_only_the_owner_sets_them_and_never_on_itself(client, test_db):
    member = _member(test_db)
    as_member = {ACT_AS: str(member.id)}
    assert client.patch(f"/api/accounts/{member.id}", json={"disabled_features": ["today"]},
                        headers=as_member).status_code == 403
    assert client.patch(f"/api/accounts/{_owner_id(test_db)}", json={"disabled_features": ["today"]}).status_code == 403
    assert client.patch(f"/api/accounts/{member.id}", json={"disabled_features": ["nope"]}).status_code == 422


@pytest.mark.asyncio
async def test_background_jobs_skip_a_switched_off_account(client, test_db):
    from backend.accounts import features
    from backend.accounts.background import for_each_account
    from backend.accounts.context import current_account
    member = _member(test_db)
    owner = _owner_id(test_db)
    features.set_disabled(test_db, member.id, ["today", "telegram"])
    test_db.commit()
    for label, expect in (("curate", [owner]), ("daily_digest", [owner]), ("network_scout", [owner, member.id]),
                          ("auto_reject", [owner, member.id])):
        seen = []

        async def body():
            seen.append(current_account.get())
        await for_each_account(label, body, [owner, member.id])
        assert seen == expect, label


def test_telegram_is_off_for_a_switched_off_account(client, test_db):
    from backend.accounts import features
    from backend.accounts.context import use_account
    from backend.models.db import Setting
    from backend.notifier import telegram
    test_db.add(Setting(key="telegram_enabled", value="true"))
    member = _member(test_db)
    features.set_disabled(test_db, member.id, ["telegram"])
    test_db.commit()
    with use_account(member.id):
        assert telegram._is_enabled() is False
    with use_account(_owner_id(test_db)):
        assert telegram._is_enabled() is True
