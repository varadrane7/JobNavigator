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
    _owner_ips(test_db, ["203.0.113.7"])
    link = _link(test_db)
    _open(api_client, link, ip="203.0.113.7")
    assert telegram == []
    ev = _events(test_db)[0]
    assert ev.is_owner is True
    assert public_links.describe(test_db, link)["opens"] == 0
    # the neighbour on the same /24 is not the owner (IPv4 matches exactly)
    _open(api_client, link, ip="203.0.113.8")
    assert len(telegram) == 1


def test_an_owner_ipv6_matches_by_its_64(api_client, test_db, fake_pdf, telegram):
    _owner_ips(test_db, ["2001:db8:0:1::/64"])
    link = _link(test_db)
    _open(api_client, link, ip="2001:db8:0:1:1234:5678:9abc:def0")
    assert telegram == [] and _events(test_db)[0].is_owner is True
    assert public_links.is_owner_ip(test_db, "2001:db8:0:1::1")
    assert not public_links.is_owner_ip(test_db, "2001:db8:0:2::1")
    # a single IPv6 address in the list widens to its /64
    _owner_ips(test_db, ["2001:db8:1:2::7"])
    assert public_links.is_owner_ip(test_db, "2001:db8:1:2:ffff::1")


def test_cf_connecting_ip_wins_over_forwarded_for(api_client, test_db, fake_pdf, telegram):
    _owner_ips(test_db, ["203.0.113.7"])
    link = _link(test_db)
    api_client.get(f"/r/{link.token}", headers={"user-agent": HUMAN_UA, "cf-connecting-ip": "203.0.113.7",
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
    put_setting(test_db, public_links.OWNER_IPS_KEY, "203.0.113.7, 2001:db8::/64", account_id=None)
    test_db.commit()
    assert public_links.is_owner_ip(test_db, "203.0.113.7")
    assert public_links.is_owner_ip(test_db, "2001:db8::9")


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
    _owner_ips(test_db, ["203.0.113.7"])
    link = _link(test_db)
    _open(api_client, link, ip="203.0.113.7")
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
                   [(b"x-forwarded-for", b"8.8.8.8, 10.0.0.1")], "client": ("172.18.0.5", 1234)})
    await main._learn_owner_network(req)
    assert written == ["8.8.8.8"]
    public_links._learned_on["8.8.8.8"] = datetime.now(timezone.utc).date()
    await main._learn_owner_network(req)
    assert written == ["8.8.8.8"]                      # already today: no write, no threadpool



# ── What the notice says ─────────────────────────────────────────────────────

ARIN_GOOGLE = {"name": "GOOGLE", "entities": [
    {"roles": ["abuse"], "vcardArray": ["vcard", [["version", {}, "text", "4.0"], ["fn", {}, "text", "Abuse"]]]},
    {"roles": ["registrant"], "vcardArray": ["vcard", [["version", {}, "text", "4.0"],
                                                       ["fn", {}, "text", "Google LLC"]]],
     "entities": [{"roles": ["technical"], "vcardArray": ["vcard", [["fn", {}, "text", "Tech"]]]}]}]}


@pytest.fixture
def no_lookups(monkeypatch):
    """Network lookups answer from here, never the network."""
    seen = []

    async def network_of(ip):
        seen.append(ip)
        return {"org": "Stripe, Inc.", "host": "12-34.stripe.com", "cloud": False}
    monkeypatch.setattr(public_links, "network_of", network_of)
    return seen


def test_rdap_org_prefers_the_registrant_then_the_network_name():
    assert public_links.rdap_org(ARIN_GOOGLE) == "Google LLC"
    assert public_links.rdap_org({"name": "COMCAST-12", "entities": [
        {"roles": ["abuse"], "vcardArray": ["vcard", [["fn", {}, "text", "Abuse"]]]}]}) == "COMCAST-12"
    assert public_links.rdap_org({"entities": [{"roles": ["administrative"], "entities": [
        {"roles": ["registrant"], "vcardArray": ["vcard", [["fn", {}, "text", "Nested Org"]]]}]}]}) == "Nested Org"
    assert public_links.rdap_org(None) is None and public_links.rdap_org({}) is None


async def test_network_of_flags_cloud_and_never_raises(monkeypatch):
    async def rdap(ip):
        return "Amazon Technologies Inc."

    monkeypatch.setattr(public_links, "rdap_lookup", rdap)
    monkeypatch.setattr(public_links, "reverse_dns", lambda ip: _none())
    net = await public_links.network_of("8.8.8.8")
    assert net == {"org": "Amazon Technologies Inc.", "host": None, "cloud": True}

    async def comcast(ip):
        return "Comcast Cable Communications, LLC"
    monkeypatch.setattr(public_links, "rdap_lookup", comcast)
    assert (await public_links.network_of("8.8.8.8"))["cloud"] is False


async def _none():
    return None


async def test_lookups_skip_private_addresses_and_swallow_errors(monkeypatch):
    import httpx
    import socket
    calls = []

    class Boom:
        def __init__(self, *a, **k):
            calls.append(k)
            raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "AsyncClient", Boom)
    monkeypatch.setattr(socket, "gethostbyaddr", lambda ip: (_ for _ in ()).throw(socket.herror("no")))
    assert await public_links.rdap_lookup("10.0.0.1") is None and calls == []      # private: not looked up
    assert await public_links.rdap_lookup("8.8.8.8") is None and calls             # failure: None
    assert calls[0]["follow_redirects"] is True
    assert await public_links.reverse_dns("8.8.8.8") is None
    assert await public_links.reverse_dns(None) is None


async def test_rdap_lookup_reads_the_org(monkeypatch):
    import httpx

    def handler(request):
        assert str(request.url) == "https://rdap.org/ip/8.8.8.8"
        return httpx.Response(200, json=ARIN_GOOGLE)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(handler), **k))
    assert await public_links.rdap_lookup("8.8.8.8") == "Google LLC"


def test_the_notice_says_everything_it_can(api_client, test_db, fake_pdf, telegram, no_lookups):
    from backend.models.db import Job
    job = Job(external_id="x1", company="Stripe", title="Senior <Engineer>")
    test_db.add(job)
    test_db.commit()
    r = Resume(name="Full-stack & AI", is_base=True, json_data={})
    test_db.add(r)
    test_db.commit()
    link, _ = public_links.for_resume(test_db, r, job=job)
    link.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
    test_db.commit()
    chrome = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
    _open(api_client, link, ip="198.51.100.1")                   # visitor #1
    test_db.refresh(link)
    link.notified_at = None                                      # past the debounce
    test_db.commit()
    api_client.get(f"/r/{link.token}", headers={
        "user-agent": chrome, "cf-connecting-ip": "93.184.216.34", "referer": "https://www.linkedin.com/feed/",
        "cf-ipcity": "San Francisco", "cf-region": "California", "cf-ipcountry": "US",
        "cf-timezone": "America/Los_Angeles"})
    assert len(telegram) == 2
    assert no_lookups[-1] == "93.184.216.34"                     # the raw IP reaches the lookup only
    assert telegram[-1] == "\n".join([
        "📄 Your Full-stack &amp; AI resume was opened (link for Stripe)",
        "💼 Senior &lt;Engineer&gt; @ Stripe",
        "🌐 Network: Stripe, Inc. (host: 12-34.stripe.com)",
        "📍 San Francisco, California, US (America/Los_Angeles)",
        "💻 desktop · Chrome · macOS · via www.linkedin.com",
        "👥 Visitor #2 · 2 opens total",
    ])
    # no raw IP anywhere in the click log
    for ev in _events(test_db):
        assert "93.184.216.34" not in json.dumps({c.name: str(getattr(ev, c.name)) for c in ev.__table__.columns})


def test_the_notice_leaves_out_what_it_does_not_know(api_client, test_db, fake_pdf, telegram, monkeypatch):
    async def nothing(ip):
        return {"org": None, "host": None, "cloud": False}
    monkeypatch.setattr(public_links, "network_of", nothing)
    link = _link(test_db)
    api_client.get(f"/r/{link.token}", headers={"user-agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko Unknown/1",
                                                "x-forwarded-for": "203.0.113.9", "cf-ipcountry": "DE"})
    assert telegram == ["📄 Your Backend resume was opened (link for Stripe)\n📍 DE\n"
                        "💻 desktop · Linux\n👥 Visitor #1 · 1 open total"]


def test_a_cloud_network_is_flagged(test_db):
    link = _link(test_db)
    text = public_links.open_line(test_db, link, network={"org": "DigitalOcean, LLC", "host": None, "cloud": True})
    assert "🌐 Network: DigitalOcean, LLC (cloud/VPN — maybe a bot or recruiter tool)" in text


def test_a_second_open_before_the_task_runs_is_debounced(api_client, test_db, fake_pdf, telegram, no_lookups):
    link = _link(test_db)
    _open(api_client, link, ip="198.51.100.1")
    _open(api_client, link, ip="198.51.100.200")                 # new /24? no: same /24, and debounced anyway
    _open(api_client, link, ip="192.0.2.5")
    assert len(telegram) == 1



# ── Who the link was emailed to ──────────────────────────────────────────────

def _sent(db, link, to, minutes_ago, subject="Backend Engineer | Varad Rane", lead=None, body=None, status="done"):
    from backend.models.db import ActionItem
    url = f"https://jobs.example{public_links.PATH}{link.token}"
    item = ActionItem(kind="send_email", status=status, text="email",
                      draft={"to": to if isinstance(to, list) else [to], "subject": subject,
                             "body": body if body is not None else f"Hi,\n\nMy résumé: {url}\n\nVarad"},
                      lead_id=lead.id if lead is not None else None,
                      result=f"Sent: emailed {to}: {subject}" if status == "done" else None,
                      done_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    db.add(item)
    db.commit()
    return item


def _lead(db, name, company, email):
    from backend.models.db import Contact
    c = Contact(name=name, company=company, email=email)
    db.add(c)
    db.commit()
    return c


def test_the_notice_names_the_one_person_it_was_sent_to(test_db):
    link = _link(test_db)
    _lead(test_db, "Gabrielle <Jones>", "Selby & Jennings", "gabrielle.jones@selby.example")
    _sent(test_db, link, "Gabrielle.Jones@selby.example", 5, subject="Trading <Connectivity> Engineer")
    _sent(test_db, link, "Gabrielle.Jones@selby.example", 30)          # same person again: still one recipient
    text = public_links.open_line(test_db, link)
    sent = [l for l in text.splitlines() if l.startswith("📨")]
    assert len(sent) == 1
    assert sent[0].startswith("📨 Sent to Gabrielle &lt;Jones&gt; (Selby &amp; Jennings) at ")
    assert sent[0].endswith(' — "Trading &lt;Connectivity&gt; Engineer"')
    assert sent[0].split(" at ")[1].split(" — ")[0][-2:] in ("AM", "PM")
    info = public_links.describe(test_db, link)["sent_to"]
    assert [(s["to"], s["name"], s["company"]) for s in info] == [
        ("Gabrielle.Jones@selby.example", "Gabrielle <Jones>", "Selby & Jennings")]
    assert info[0]["subject"] == "Trading <Connectivity> Engineer" and isinstance(info[0]["sent_at"], str)


def test_several_recipients_are_counted_newest_first(test_db):
    link = _link(test_db)
    _lead(test_db, "Ann Lee", "Acme", "ann@acme.example")
    for i, addr in enumerate(["ann@acme.example", "bob@b.example", "cy@c.example", "dee@d.example"]):
        _sent(test_db, link, addr, 10 + i)
    text = public_links.open_line(test_db, link)
    block = text[text.index("📨"):].splitlines()
    assert block[0].startswith("📨 Sent to 4 people; most recent: Ann Lee (Acme) at ")
    rows = [l for l in block[1:] if l.lstrip().startswith("•")]
    assert len(rows) == 3
    assert "Ann Lee (Acme) · " in rows[0] and "bob@b.example · " in rows[1] and "cy@c.example" in rows[2]


def test_sends_after_the_open_other_links_and_unsent_drafts_do_not_count(test_db):
    link, other = _link(test_db), _link(test_db)
    _sent(test_db, link, "late@x.example", -5)                         # sent after the open
    _sent(test_db, other, "other@x.example", 5)                        # another link
    _sent(test_db, link, "draft@x.example", 5, status="open")          # never sent
    _sent(test_db, link, "longer@x.example", 5,
          body=f"https://jobs.example{public_links.PATH}{link.token}X")  # a longer token that starts the same
    assert public_links.sent_to(test_db, link) == []
    assert "📨" not in public_links.open_line(test_db, link)
    assert public_links.describe(test_db, link)["sent_to"] == []


def test_the_sent_lookup_never_breaks_the_notice(test_db, monkeypatch):
    link = _link(test_db)
    _sent(test_db, link, "a@x.example", 5)
    monkeypatch.setattr(public_links, "_TOKEN_IN_TEXT", None)            # anything inside blowing up
    assert public_links.sent_to(test_db, link) == []
    assert public_links.open_line(test_db, link).startswith("📄 Your")


def test_an_unreviewed_ai_copy_is_not_the_one_a_job_gets(test_db):
    from backend.models.db import Job
    job = Job(title="Backend Engineer", company="Stripe", external_id="pl-1", content_hash="pl-1", url="https://x.test/1")
    base = Resume(name="Backend", is_base=True, json_data={})
    test_db.add_all([job, base])
    test_db.commit()
    copy = Resume(name="Backend → Stripe", is_base=False, parent_id=base.id, job_id=job.id,
                  json_data={"_tailor_mode": "rewrite"})
    test_db.add(copy)
    test_db.commit()
    assert public_links.resume_for_job(test_db, job).id == base.id
    copy.json_data = {"_tailor_mode": "rewrite", "_tailor_reviewed": True}
    test_db.commit()
    assert public_links.resume_for_job(test_db, job).id == copy.id
