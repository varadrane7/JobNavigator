"""Who opened a public résumé link (backend/public_links.py classify): bots and link previews (user agent, no
user agent, HEAD, an open right after the link is made or sent) and Varad himself (signed in, a manual owner
network, a learned one) are logged but never notified and never counted."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Response

from backend import public_links
from backend.accounts.settings import put_setting
from backend.models.db import Resume, TracerClickEvent, TracerLink

HUMAN_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Safari/605.1.15"


@pytest.fixture
def fake_pdf(monkeypatch):
    from backend.api import routes_resumes

    async def pdf(resume_id, template=None, format=None, db=None):
        return Response(content=b"%PDF-1.4 test", media_type="application/pdf",
                        headers={"Content-Disposition": 'attachment; filename="VaradRane_Resume.pdf"'})
    monkeypatch.setattr(routes_resumes, "export_pdf", pdf)


@pytest.fixture
def telegram(monkeypatch):
    from backend.notifier import telegram as tg
    posted = []

    async def send(chat_id, text, reply_markup=None, parse_mode="HTML", token=None):
        posted.append(text)
        return True
    monkeypatch.setattr(tg, "_send_message", send)
    monkeypatch.setattr(tg, "resolve_target", lambda: ("42", None))
    return posted


@pytest.fixture(autouse=True)
def _fresh_memory():
    public_links._learned_on.clear()
    public_links._sent_at.clear()
    yield
    public_links._learned_on.clear()
    public_links._sent_at.clear()


def _link(db, minutes_old=10):
    r = Resume(name="Backend", is_base=True, json_data={})
    db.add(r)
    db.commit()
    link, _ = public_links.for_resume(db, r, purpose="Stripe")
    link.created_at = datetime.now(timezone.utc) - timedelta(minutes=minutes_old)
    db.commit()
    return link


def _open(client, link, ua=HUMAN_UA, ip="203.0.113.9", method="GET"):
    headers = {"x-forwarded-for": ip}
    if ua is not None:
        headers["user-agent"] = ua
    return client.request(method, f"/r/{link.token}", headers=headers)


def _events(db):
    return db.query(TracerClickEvent).order_by(TracerClickEvent.clicked_at).all()


def _owner_ips(db, value):
    put_setting(db, public_links.OWNER_IPS_KEY, json.dumps(value), account_id=None)
    db.commit()


def test_a_stranger_is_announced_and_counted(api_client, test_db, fake_pdf, telegram):
    link = _link(test_db)
    assert _open(api_client, link).status_code == 200
    assert len(telegram) == 1
    ev = _events(test_db)[0]
    assert ev.is_likely_bot is False and ev.is_owner is False
    assert public_links.describe(test_db, link)["opens"] == 1


def test_an_owner_ipv4_open_is_logged_not_announced_or_counted(api_client, test_db, fake_pdf, telegram):
    _owner_ips(test_db, ["203.0.113.51"])
    link = _link(test_db)
    _open(api_client, link, ip="203.0.113.51")
    assert telegram == []
    ev = _events(test_db)[0]
    assert ev.is_owner is True
    assert public_links.describe(test_db, link)["opens"] == 0
    # the neighbour on the same /24 is not the owner (IPv4 matches exactly)
    _open(api_client, link, ip="203.0.113.52")
    assert len(telegram) == 1


def test_an_owner_ipv6_matches_by_its_64(api_client, test_db, fake_pdf, telegram):
    _owner_ips(test_db, ["2001:db8:4491:df00::/64"])
    link = _link(test_db)
    _open(api_client, link, ip="2001:db8:4491:df00:1234:5678:9abc:def0")
    assert telegram == [] and _events(test_db)[0].is_owner is True
    assert public_links.is_owner_ip(test_db, "2001:db8:4491:df00::1")
    assert not public_links.is_owner_ip(test_db, "2001:db8:4491:df01::1")
    # a single IPv6 address in the list widens to its /64
    _owner_ips(test_db, ["2001:db8:1:2::7"])
    assert public_links.is_owner_ip(test_db, "2001:db8:1:2:ffff::1")


def test_cf_connecting_ip_wins_over_forwarded_for(api_client, test_db, fake_pdf, telegram):
    _owner_ips(test_db, ["203.0.113.51"])
    link = _link(test_db)
    api_client.get(f"/r/{link.token}", headers={"user-agent": HUMAN_UA, "cf-connecting-ip": "203.0.113.51",
                                                "x-forwarded-for": "203.0.113.9"})
    assert telegram == [] and _events(test_db)[0].is_owner is True


def test_a_learned_network_is_the_owner(api_client, test_db, fake_pdf, telegram):
    now = datetime.now(timezone.utc)
    assert public_links.learn_owner_ip(test_db, "8.8.4.4", now)
    assert public_links.learn_owner_ip(test_db, "8.8.4.4", now) is False          # once a day
    assert public_links.learn_owner_ip(test_db, "2606:4700::1111", now)
    assert public_links.learn_owner_ip(test_db, "192.168.1.5", now) is False      # private: never
    learned = public_links.learned_owner_ips(test_db)
    assert set(learned) == {"8.8.4.4", "2606:4700::/64"}
    link = _link(test_db)
    _open(api_client, link, ip="8.8.4.4")
    _open(api_client, link, ip="2606:4700::abcd")
    assert telegram == [] and all(e.is_owner for e in _events(test_db))


def test_a_hand_typed_owner_list_is_read(test_db):
    put_setting(test_db, public_links.OWNER_IPS_KEY, "203.0.113.51, 2001:db8:4491:df00::/64", account_id=None)
    test_db.commit()
    assert public_links.is_owner_ip(test_db, "203.0.113.51")
    assert public_links.is_owner_ip(test_db, "2001:db8:4491:df00::9")


def test_learned_networks_are_pruned_after_30_days(test_db):
    old = datetime.now(timezone.utc) - timedelta(days=31)
    public_links.learn_owner_ip(test_db, "8.8.4.4", old)
    public_links.learn_owner_ip(test_db, "1.1.1.1")
    assert set(public_links.learned_owner_ips(test_db)) == {"1.1.1.1"}


@pytest.mark.parametrize("ua", [
    "Twitterbot/1.0", "Mozilla/5.0 (compatible; Applebot/0.1)", "Iframely/1.3.1", "Embedly/0.2",
    "vkShare; +http://vk.com/dev/Share", "redditbot/1.0", "Pinterest/0.2", "Google-PageRenderer",
    "Mozilla/5.0 ChatGPT-User/1.0", "GPTBot/1.1", "OAI-SearchBot/1.0", "ClaudeBot/1.0", "Claude-User/1.0",
    "anthropic-ai", "PerplexityBot/1.0", "python-requests/2.31", "python-httpx/0.27", "httpx",
    "Python/3.12 aiohttp/3.9", "Go-http-client/2.0", "node-fetch/1.0", "axios/1.6", "okhttp/4.12",
    "Java/17.0.2", "libwww-perl/6.72", "Mozilla/5.0 (compatible; BingPreview/1.0b)", "Mediapartners-Google",
])
def test_preview_and_ai_fetchers_are_bots(api_client, test_db, fake_pdf, telegram, ua):
    link = _link(test_db)
    _open(api_client, link, ua=ua)
    assert telegram == [] and _events(test_db)[0].is_likely_bot is True
    assert public_links.describe(test_db, link)["opens"] == 0


def test_no_user_agent_is_a_bot(api_client, test_db, fake_pdf, telegram):
    link = _link(test_db)
    _open(api_client, link, ua="")
    assert telegram == [] and _events(test_db)[0].is_likely_bot is True



def test_head_is_a_bot(api_client, test_db, fake_pdf, telegram):
    link = _link(test_db)
    assert _open(api_client, link, method="HEAD").status_code == 200
    assert telegram == [] and _events(test_db)[0].is_likely_bot is True


def test_an_open_right_after_the_link_is_made_is_a_preview(api_client, test_db, fake_pdf, telegram):
    link = _link(test_db, minutes_old=0)
    _open(api_client, link)
    assert telegram == [] and _events(test_db)[0].is_likely_bot is True
    link.created_at = datetime.now(timezone.utc) - timedelta(seconds=120)
    test_db.commit()
    _open(api_client, link, ip="198.51.100.7")
    assert len(telegram) == 1


async def test_an_open_right_after_the_app_sends_the_link_is_a_preview(api_client, test_db, fake_pdf, telegram):
    link = _link(test_db)
    public_links.note_sent(f"Here is my résumé: {public_links.url_of(test_db, link)} thanks")
    _open(api_client, link)
    assert telegram == [] and _events(test_db)[0].is_likely_bot is True
    public_links._sent_at[link.token] = datetime.now(timezone.utc) - timedelta(seconds=91)
    _open(api_client, link, ip="198.51.100.7")
    assert len(telegram) == 1


async def test_telegram_send_marks_the_link_sent(test_db, monkeypatch):
    from backend.notifier import telegram as tg
    monkeypatch.setattr(tg, "split_message", lambda text, mode: [])          # nothing goes out
    link = _link(test_db)
    await tg._send_message("42", f"open {public_links.url_of(test_db, link)}", token="t")
    assert link.token in public_links._sent_at


def test_the_signed_in_owner_is_the_owner(api_client, test_db, fake_pdf, telegram):
    link = _link(test_db)
    api_client.get(f"/r/{link.token}", headers={"user-agent": HUMAN_UA, "x-forwarded-for": "203.0.113.9"},
                   cookies={"jn_session": "x"})
    assert telegram == [] and _events(test_db)[0].is_owner is True


def test_resume_tracer_stats_skip_owner_and_bot_opens(api_client, test_db, fake_pdf, telegram):
    _owner_ips(test_db, ["203.0.113.51"])
    link = _link(test_db)
    _open(api_client, link, ip="203.0.113.51")
    _open(api_client, link, ua="GPTBot/1.1", ip="198.51.100.1")
    _open(api_client, link, ip="203.0.113.9")
    stats = api_client.get(f"/api/resumes/{link.resume_id}/tracer-stats").json()
    row = stats[0] if isinstance(stats, list) else stats["links"][0]
    assert row["clicks"] == 1


async def test_owner_requests_teach_the_network(monkeypatch, test_db):
    """The auth middleware hook: an owner request writes its network once a day."""
    from backend import main
    from starlette.requests import Request
    written = []
    monkeypatch.setattr(public_links, "learn_owner_ip", lambda db, ip, now=None: written.append(ip) or True)
    req = Request({"type": "http", "method": "GET", "path": "/api/jobs", "headers":
                   [(b"x-forwarded-for", b"203.0.113.51, 10.0.0.1")], "client": ("172.18.0.5", 1234)})
    await main._learn_owner_network(req)
    assert written == ["203.0.113.51"]
    public_links._learned_on["203.0.113.51"] = datetime.now(timezone.utc).date()
    await main._learn_owner_network(req)
    assert written == ["203.0.113.51"]                      # already today: no write, no threadpool
