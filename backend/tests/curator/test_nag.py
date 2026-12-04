"""Telegram message switches (the scorecard itself is tested in test_plan.py)."""


def test_each_telegram_kind_has_its_own_switch(test_db):
    from backend.models.db import Setting
    from backend.notifier import telegram as tg
    test_db.add(Setting(key="telegram_enabled", value="true"))
    test_db.add(Setting(key="telegram_job_alerts", value="false"))
    test_db.commit()
    assert tg.feature_on("telegram_job_alerts") is False
    assert tg.feature_on("telegram_nag") is True          # unset reads as on
    test_db.query(Setting).filter(Setting.key == "telegram_enabled").update({"value": "false"})
    test_db.commit()
    assert tg.feature_on("telegram_nag") is False         # the master switch wins
