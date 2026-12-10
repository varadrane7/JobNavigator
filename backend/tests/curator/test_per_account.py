"""MT-22 · the curator settings sections: personal, model and infrastructure."""
from datetime import datetime, timedelta, timezone

import pytest

from backend.accounts.context import current_account, use_account
from backend.accounts.settings import get_setting, put_setting
from backend.models.db import Account, Job, SectionPolicy, SessionLocal, Setting


def test_curator_sections_split_personal_model_and_infrastructure():
    from backend.accounts import settings as S
    sec = S.SETTING_SECTIONS
    assert (sec["curator"]["scope"], sec["curator"]["default"]) == ("policy", "own")
    assert (sec["curator_llm"]["scope"], sec["curator_llm"]["default"]) == ("policy", "inherit")
    assert sec["curator_infra"]["scope"] == "owner_only"
    for key in ("nag_cron", "curate_embed_model", "curate_concurrency", "llm_local_base_url"):
        assert S.section_of(key) == "curator_infra"
    assert S.section_of("invites_daily_cap") == "curator" and S.section_of("curator_llm_api_key") == "curator_llm"


def test_member_curator_model_inherits_or_uses_its_own_key(test_db):
    owner = test_db.query(Account).filter(Account.role == "owner").one()
    member = Account(name="Partner", role="member", color="#2e9e6b")
    test_db.add(member)
    test_db.commit()
    put_setting(test_db, "curator_llm_provider", "claude_api")
    put_setting(test_db, "curator_llm_api_key", "owner-key")
    put_setting(test_db, "curator_llm_provider", "openrouter", account_id=member.id)
    put_setting(test_db, "curator_llm_api_key", "member-key", account_id=member.id)
    test_db.commit()
    with use_account(member.id):
        assert get_setting(test_db, "curator_llm_api_key") == "owner-key"        # inherit (default)
        test_db.add(SectionPolicy(account_id=member.id, section="curator_llm", mode="own"))
        test_db.commit()
        assert get_setting(test_db, "curator_llm_api_key") == "member-key"
        assert get_setting(test_db, "curator_llm_provider") == "openrouter"
