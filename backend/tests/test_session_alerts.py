"""Lost sign-in alerts (notifier/session_alerts.py): one per outage, again after 12 h, one "back" message;
wired into the Gmail token refresh and the Antigravity calls."""
from datetime import datetime, timedelta, timezone

import pytest

from backend.accounts.settings import put_setting


@pytest.fixture
def sent(test_db, monkeypatch):
    from backend.notifier import session_alerts as sa
    from backend.notifier import telegram as tg
    sa.reset_cache()
    out = []

    async def _capture(chat_id, text, *a, **k):
        out.append(text)
        return True
    monkeypatch.setattr(tg, "_send_message", _capture)
    put_setting(test_db, "telegram_chat_id", "123")
    test_db.commit()
    yield out
    sa.reset_cache()


@pytest.mark.asyncio
async def test_one_alert_per_outage_again_after_12_hours_and_one_back_message(test_db, sent):
    from backend.notifier import session_alerts as sa
    t0 = datetime(2026, 12, 4, 8, tzinfo=timezone.utc)
    assert await sa.report_down("antigravity", "Antigravity CLI is not logged in", now=t0) is True
    assert await sa.report_down("antigravity", "still", now=t0 + timedelta(hours=3)) is False
    assert await sa.report_down("antigravity", "still", now=t0 + timedelta(hours=12, minutes=1)) is True
    assert len(sent) == 2 and "Signed out: Antigravity" in sent[0]
    assert "Settings › Models › Antigravity CLI login" in sent[0] and "docker" not in sent[0]
    assert await sa.report_up("antigravity") is True
    assert "Back: Antigravity" in sent[-1]
    assert await sa.report_up("antigravity") is False          # nothing more while it works
    assert len(sent) == 3


@pytest.mark.asyncio
async def test_the_state_survives_a_restart(test_db, sent):
    from backend.notifier import session_alerts as sa
    await sa.report_down("gmail", "invalid_grant")
    sa.reset_cache()                                             # a new process
    assert await sa.report_down("gmail", "invalid_grant") is False
    assert await sa.report_up("gmail") is True and len(sent) == 2


@pytest.mark.asyncio
async def test_the_switch_turns_them_off(test_db, sent):
    from backend.notifier import session_alerts as sa
    put_setting(test_db, "telegram_session_alerts", "false")
    test_db.commit()
    assert await sa.report_down("linkedin_main", "login wall") is False
    assert sent == []


def test_every_message_names_the_fix():
    from backend.notifier import session_alerts as sa
    assert "Reconnect" in sa.down_text("gmail") and "gmail_oauth_setup" in sa.down_text("gmail")
    assert "--session main" in sa.down_text("linkedin_main") and "--session mock" in sa.down_text("linkedin_mock")
    assert sa.looks_like_auth("LinkedIn security challenge detected (CAPTCHA or verification)")
    assert not sa.looks_like_auth("Timeout 30000ms exceeded")


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.text = str(body)

    def json(self):
        return self._body


@pytest.mark.asyncio
async def test_gmail_refused_token_alerts_and_a_working_refresh_says_back(test_db, sent, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    import httpx
    from backend.email_monitor import gmail_auth, gmail_client as gc
    answer = {"r": _Resp(400, {"error": "invalid_grant"})}
    c = MagicMock()
    c.post = AsyncMock(side_effect=lambda *a, **k: answer["r"])
    c.__aenter__ = AsyncMock(return_value=c)
    c.__aexit__ = AsyncMock(return_value=False)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: c)
    monkeypatch.setattr(gmail_auth, "client_config", lambda: ("id", "secret"))
    put_setting(test_db, "gmail_refresh_token", "tok")
    test_db.commit()
    assert await gc._get_access_token() == ""
    assert len(sent) == 1 and "Signed out: Gmail" in sent[0]
    # the next checks see the stored expired marker: no new alert inside 12 h
    assert await gc._get_access_token() == ""
    assert len(sent) == 1
    # reconnected: a new token refreshes
    put_setting(test_db, "gmail_refresh_token", "tok2")
    test_db.commit()
    answer["r"] = _Resp(200, {"access_token": "at"})
    assert await gc._get_access_token() == "at"
    assert "Back: Gmail" in sent[-1]
    monkeypatch.setattr(httpx, "AsyncClient", real)


@pytest.mark.asyncio
async def test_gmail_google_outage_is_not_a_sign_out(test_db, sent, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    import httpx
    from backend.email_monitor import gmail_auth, gmail_client as gc
    c = MagicMock()
    c.post = AsyncMock(return_value=_Resp(503, {"error": "backendError"}))
    c.__aenter__ = AsyncMock(return_value=c)
    c.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: c)
    monkeypatch.setattr(gmail_auth, "client_config", lambda: ("id", "secret"))
    put_setting(test_db, "gmail_refresh_token", "tok")
    test_db.commit()
    assert await gc._get_access_token() == ""
    assert sent == []


@pytest.mark.asyncio
async def test_antigravity_not_logged_in_alerts_and_recovers(test_db, sent, monkeypatch):
    from backend.analyzer import llm_client, runner_client
    from backend.cli_runner.protocol import NonRetryableLLMError
    state = {"fail": True}

    async def complete(*a, **k):
        if state["fail"]:
            raise NonRetryableLLMError("Antigravity CLI is not logged in — sign in at Settings › Models › "
                                       "Antigravity CLI login (auth required)")
        return {"text": "OK"}
    monkeypatch.setattr(runner_client, "complete", complete)
    with pytest.raises(NonRetryableLLMError):
        await llm_client._call_antigravity_cli("p", "s", "m", 10)
    assert len(sent) == 1 and "Signed out: Antigravity" in sent[0]
    state["fail"] = False
    assert (await llm_client._call_antigravity_cli("p", "s", "m", 10))["text"] == "OK"
    assert "Back: Antigravity" in sent[-1]


@pytest.mark.asyncio
async def test_antigravity_other_errors_do_not_alert(test_db, sent, monkeypatch):
    from backend.analyzer import llm_client, runner_client

    async def complete(*a, **k):
        raise RuntimeError("agy timed out")
    monkeypatch.setattr(runner_client, "complete", complete)
    with pytest.raises(RuntimeError):
        await llm_client._call_antigravity_cli("p", "s", "m", 10)
    assert sent == []
