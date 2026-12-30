"""Sign-in to the CLIs through a pseudo-terminal, with stand-ins that act like the real programs
(agy 1.5.22, claude 2.1.334, codex 0.156.1): what they print, and how they read the keyboard."""
import asyncio
import logging
import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

from backend.cli_runner import login as LG, paths
from backend.cli_runner.auth import ensure_token
from backend.cli_runner.protocol import NonRetryableLLMError
from backend.cli_runner.server import create_app

LINK = "https://accounts.google.com/o/oauth2/auth?" + "scope=" + "x" * 640 + "&state=st-secret"
CLAUDE_TOKEN = "sk-ant-oat01-" + "Ab_9-" * 18

AGY = r'''
import fcntl, os, struct, sys, termios, tty
home = os.environ["HOME"]
state = home + "/.gemini/antigravity-cli"
token = state + "/antigravity-oauth-token"
if sys.argv[1:] == ["models"]:
    if os.path.exists(token) and open(token).read() == "token-of-4/good-code":
        print("gemini-x\tGemini X"); sys.exit(0)
    print("Error: Please sign in to view available models."); sys.exit(1)
assert "DATABASE_URL" not in os.environ
os.makedirs(state + "/builtin"); os.makedirs(state + "/cache")
open(state + "/builtin/junk", "w").write("x"); open(state + "/settings.json", "w").write("{}")
open(state + "/cache/project.txt", "w").write("p1"); open(state + "/conversation_summaries.db", "w").write("x")
def out(s): os.write(1, s.encode())
tty.setraw(0)
columns = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))[1]
os.close(os.open("/dev/tty", os.O_RDWR))   # needs a controlling terminal, as the real one does
out("\x1b[2J Select login method:\r\n > 1. Google OAuth\n")
assert os.read(0, 100) == b"\r"
url = "%s"
out("\x1b]8;;https://antigravity.google/docs\x07docs\x1b]8;;\x07\r\n")
for i in range(0, len(url), columns - 2):
    out(" \x1b[34;4m\x1b]8;id=j1;" + url + "\x07" + url[i:i + columns - 2] + "\x1b[m\x1b]8;;\x07\r\n")
out(" paste the authorization code below:\r\n")
code = os.read(0, 4096).decode()
out(code)
assert os.read(0, 100) == b"\r"
if code == "4/good-code":
    open(token, "w").write("token-of-" + code)
else:
    out("\x1b[31mGot an error:\x1b[m token exchange failed: oauth2: \"invalid_grant\" \"Bad Request\"\r\n Press any key to go back.")
while True: os.read(0, 100)
''' % LINK

CLAUDE = r'''
import os, sys, tty
assert sys.argv[1:] == ["setup-token"]
tty.setraw(0)
u = "https://claude.ai/oauth/authorize?abc_DEF"
os.write(1, ("\x1b]8;id=1;" + u + "\x07" + u + "\x1b]8;;\x07\r\n Paste\x1b[8Gcode\x1b[13Ghere").encode())
code = os.read(0, 4096)
assert os.read(0, 100) == b"\r"
if code == b"good-code#state":
    os.write(1, b"\x1b[2GYour\x1b[7Gtoken:\r\n\r\n\x1b[33m%s\x1b[39m\r\n\r\nStore it securely.\r\n")
else:
    os.write(1, b"\x1b[4GOAuth error: That code wasn't accepted. It may be expired.\r\n\x1b[2GPress\x1b[8GEnter to retry")
    os.read(0, 100)
''' % CLAUDE_TOKEN

CODEX = r'''
import os, sys, time
assert sys.argv[1:] == ["login", "--device-auth"]
print("1. Open this link\n   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n2. Enter this one-time code\n   \x1b[94mVTZT-O70N0\x1b[0m\n", flush=True)
while not os.path.exists(os.environ["CODEX_HOME"] + "/../approve"): time.sleep(0.05)
open(os.environ["CODEX_HOME"] + "/auth.json", "w").write('{"tokens": {}}')
'''


@pytest.fixture
def cli(tmp_path, monkeypatch):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, source in (("agy", AGY), ("claude", CLAUDE), ("codex", CODEX)):
        (binaries / name).write_text(f"#!{sys.executable}\n{source}")
        (binaries / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{binaries}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DATABASE_URL", "must-not-reach-cli")
    monkeypatch.setattr(LG, "SETTLE", 0.05)
    return tmp_path


def _state(home):
    return home / ".gemini" / "antigravity-cli"


async def test_agy_link_is_whole_and_the_login_lands_in_the_owners_home(cli, caplog):
    caplog.set_level(logging.DEBUG)
    kept = _state(cli / "home")
    kept.mkdir(parents=True)
    (kept / "settings.json").write_text("deny list")
    (kept / "antigravity-oauth-token-unified").write_text("old login")
    logins = LG.Logins("antigravity_cli")
    started = await logins.start()
    assert started == {"url": LINK, "expires_in": LG.LOGIN_TIMEOUT}
    assert logins.active() == 1
    login = logins.open[None]
    assert await logins.finish(None, " 4/good-code\n") == {"signed_in": True, "note": ""}
    token = kept / "antigravity-oauth-token"
    assert token.read_text() == "token-of-4/good-code" and token.stat().st_mode & 0o777 == 0o600
    assert (kept / "settings.json").read_text() == "deny list"
    assert sorted(p.name for p in kept.iterdir()) == ["antigravity-oauth-token", "cache", "settings.json"]
    assert logins.active() == 0 and login.process.returncode is not None and not os.path.exists(login.home)
    for secret in ("st-secret", "good-code", "token-of"):
        assert secret not in caplog.text


async def test_two_accounts_sign_in_at_once_each_into_its_own_home(cli):
    a, b = uuid.uuid4(), uuid.uuid4()
    logins = LG.Logins("antigravity_cli")
    await asyncio.gather(logins.start(a), logins.start(b))
    assert logins.active() == 2
    with pytest.raises(NonRetryableLLMError, match="expired"):
        await logins.finish(None, "4/good-code")      # the install's login has no sign-in open
    await logins.finish(b, "4/good-code")
    assert paths.agy_token_files(paths.agy_home(b))
    assert not os.path.exists(paths.agy_home(a)) and not paths.agy_token_files(str(cli / "home"))
    assert list(logins.open) == [a]
    await logins._end(a, logins.open[a])


async def test_a_refused_code_keeps_the_login_in_use_and_says_so_plainly(cli):
    kept = _state(cli / "home")
    kept.mkdir(parents=True)
    (kept / "antigravity-oauth-token").write_text("in use")
    logins = LG.Logins("antigravity_cli")
    await logins.start()
    for bad in ("", "two words", "4/x\r\nrm"):          # never typed; the link stays good
        with pytest.raises(NonRetryableLLMError, match="That is not the code"):
            await logins.finish(None, bad)
    assert logins.active() == 1
    with pytest.raises(NonRetryableLLMError, match="^The code was not accepted. Get a new link and try again.$"):
        await logins.finish(None, "4/wrong-code")
    assert (kept / "antigravity-oauth-token").read_text() == "in use"
    assert logins.active() == 0


async def test_a_sign_in_ends_by_itself_and_a_new_one_replaces_it(cli, monkeypatch):
    logins = LG.Logins("antigravity_cli")
    await logins.start()
    first = logins.open[None]
    monkeypatch.setattr(LG, "LOGIN_TIMEOUT", 3)
    await logins.start()
    second = logins.open[None]
    assert first.closed and second is not first
    for _ in range(200):
        if not logins.active():
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    assert logins.active() == 0 and second.process.returncode is not None
    with pytest.raises(NonRetryableLLMError, match="expired. Get a new link"):
        await logins.finish(None, "4/good-code")


async def test_a_removed_account_gets_no_login(cli):
    account = uuid.uuid4()
    logins = LG.Logins("antigravity_cli")
    await logins.start(account)
    marker = paths.deletion_marker(paths.agy_home(account))
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    with pytest.raises(NonRetryableLLMError, match="removed"):
        await logins.finish(account, "4/good-code")
    assert not os.path.exists(paths.agy_home(account)) and logins.active() == 0


async def test_claude_code_hands_back_its_token(cli, caplog):
    caplog.set_level(logging.DEBUG)
    logins = LG.Logins("claude_code")
    assert (await logins.start())["url"] == "https://claude.ai/oauth/authorize?abc_DEF"
    assert await logins.finish(None, "good-code#state") == {"signed_in": True, "token": CLAUDE_TOKEN}
    await logins.start()
    with pytest.raises(NonRetryableLLMError, match="That is not the code"):
        await logins.finish(None, "good-code")        # half of it; the link stays good
    with pytest.raises(NonRetryableLLMError, match="not accepted"):
        await logins.finish(None, "wrong-code#state")
    assert CLAUDE_TOKEN not in caplog.text


async def test_codex_waits_for_its_website(cli):
    account = uuid.uuid4()
    logins = LG.Logins("codex_cli")
    started = await logins.start(account)
    assert (started["url"], started["user_code"]) == ("https://auth.openai.com/codex/device", "VTZT-O70N0")
    assert await logins.finish(account) == {"signed_in": False, "waiting": True}
    assert logins.active() == 1
    open(os.path.join(logins.open[account].home, "approve"), "w").close()
    assert await logins.finish(account) == {"signed_in": True}
    assert os.path.isfile(os.path.join(paths.codex_home(account), "auth.json"))


def test_runner_routes_check_the_caller_and_count_a_sign_in_as_active(cli, monkeypatch, tmp_path):
    monkeypatch.setenv("JN_RUNNER_TOKEN_FILE", str(tmp_path / "control" / "token"))
    headers = {"Authorization": f"Bearer {ensure_token()}"}
    body = {"protocol": 1, "provider": "antigravity_cli"}
    with TestClient(create_app("antigravity_cli")) as client:
        assert client.post("/v1/login", json=body).status_code == 401
        assert client.post("/v1/login/finish", json={**body, "code": "x"}).status_code == 401
        refused = client.post("/v1/login/finish", json={**body, "code": "secret", "home": "/"}, headers=headers)
        assert refused.status_code == 422 and "secret" not in refused.text
        assert client.post("/v1/login", json={**body, "provider": "codex_cli"}, headers=headers).status_code == 409
        started = client.post("/v1/login", json=body, headers=headers)
        assert started.status_code == 200 and started.json()["url"] == LINK
        assert client.get("/v1/status", headers=headers).json()["active_requests"] == 1
        done = client.post("/v1/login/finish", json={**body, "code": "4/good-code"}, headers=headers)
        assert done.json() == {"protocol": 1, "signed_in": True, "note": ""}
        assert client.get("/v1/status", headers=headers).json()["active_requests"] == 0
