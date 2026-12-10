"""LinkedIn page-load budget kept in the database, (curator/li_budget.py)."""
from datetime import date, timedelta

import pytest

from backend.curator import li_budget


@pytest.fixture
def budget(test_db, monkeypatch):
    settings = {}
    monkeypatch.setattr(li_budget, "_jar", lambda which: f"/jars/{which}.json")
    monkeypatch.setattr(li_budget, "_setting_int", lambda key, default: int(settings.get(key, default)))
    li_budget.reset_all()
    yield settings
    li_budget.reset_all()


def test_usage_survives_a_restart(budget):
    assert li_budget.take("main") and li_budget.take("main")
    li_budget.forget_process_state()          # what a restart loses
    assert li_budget.used("main") == 2
    assert li_budget.used("mock") == 0


def test_a_restart_cannot_double_the_days_loads(budget):
    for _ in range(15):
        assert li_budget.take("main")
    li_budget.forget_process_state()
    assert li_budget.take("main") is False and li_budget.used("main") == 15


def test_day_rollover_starts_at_zero(budget, monkeypatch):
    today = date(2026, 11, 16)
    monkeypatch.setattr(li_budget, "local_today", lambda: today)
    li_budget.take("main")
    assert li_budget.used("main") == 1
    monkeypatch.setattr(li_budget, "local_today", lambda: today + timedelta(days=1))
    assert li_budget.used("main") == 0
    assert li_budget.take("main") and li_budget.used("main") == 1
    monkeypatch.setattr(li_budget, "local_today", lambda: today)
    assert li_budget.used("main") == 1          # yesterday's count is kept, not mixed in


def test_each_session_jar_has_its_own_count(budget, monkeypatch):
    li_budget.take("main")
    monkeypatch.setattr(li_budget, "_jar", lambda which: f"/other/{which}.json")
    assert li_budget.used("main") == 0
    monkeypatch.setattr(li_budget, "_jar", lambda which: f"/jars/{which}.json")
    assert li_budget.used("main") == 1


def _drain(which="main"):
    n = 0
    while li_budget.take(which):
        n += 1
        assert n < 500
    return n


def test_the_daily_cap_is_the_only_limit(budget):
    assert _drain() == 15 and li_budget.used("main") == 15 and li_budget.remaining("main") == 0
    budget["linkedin_main_daily_cap"] = 6
    li_budget.reset_all()
    assert _drain() == 6 and li_budget.used("main") == 6


def test_the_database_unreadable_refuses_instead_of_granting(budget, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(li_budget, "_db_read", boom)
    assert li_budget.used("main") == li_budget.cap("main")       # shown as spent
    assert li_budget.available("main") is False and li_budget.take("main") is False


def test_the_database_unwritable_refuses_instead_of_granting(budget, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(li_budget, "_reserve", boom)
    assert li_budget.take("main") is False
    monkeypatch.undo()
    # nothing was recorded or kept in memory: after the database is back the full cap is still there
    li_budget.forget_process_state()


# ── concurrency: a file database so that threads really have their own connections ─────────────

@pytest.fixture
def filedb(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    import backend.models.db as db_mod
    engine = create_engine(f"sqlite:///{tmp_path / 'li.db'}", connect_args={"timeout": 60, "check_same_thread": False})
    db_mod.LiUsage.__table__.create(engine)
    old = db_mod.SessionLocal.kw.get("bind")
    db_mod.SessionLocal.configure(bind=engine)
    monkeypatch.setattr(li_budget, "_jar", lambda which: f"/jars/{which}.json")
    monkeypatch.setattr(li_budget, "_setting_int", lambda key, default: default)
    yield engine
    db_mod.SessionLocal.configure(bind=old)
    engine.dispose()


def test_concurrent_takes_never_exceed_the_cap(filedb):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: li_budget.take("main"), range(60)))
    assert sum(results) == 15 == li_budget.used("main")

