"""Sign in to a CLI from the browser: the CLI's own login runs in a pseudo-terminal, its link goes
to the user, and the code the user pastes back is typed in.

The login runs in an empty HOME of its own, so the CLI always asks and the login in use stays until
the new one works. Only then are its files moved to the account's home. The link, the code and the
token never reach a log.
"""
import asyncio
import errno
import fcntl
import logging
import os
import re
import shutil
import signal
import struct
import tempfile
import termios
import uuid

from . import paths, runtime
from .protocol import (
    LOGIN_FINISH_WAIT, LOGIN_START_WAIT, LOGIN_TIMEOUT, CLITimeoutError, NonRetryableLLMError,
)

logger = logging.getLogger("jobnavigator.runner")

COMMANDS = {"antigravity_cli": ["agy"], "claude_code": ["claude", "setup-token"],
            "codex_cli": ["codex", "login", "--device-auth"]}
# Each open sign-in is one CLI process.
MAX_LOGINS = 4
# A TUI redraws the link and the result in pieces: how long to let the last piece arrive.
SETTLE = 1.0
KEEP_OUTPUT = 256 * 1024
EXPIRED = "The sign-in link has expired. Get a new link."

# The visible link wraps at the window edge; the OSC 8 hyperlink around it carries it whole.
_LINK_RE = re.compile(rb"\x1b\]8;[^;\x07\x1b]*;(https://[^\s\x07\x1b]+)(?:\x07|\x1b\\)")
_LINK_HOSTS = {"antigravity_cli": ("accounts.google.com",),
               "claude_code": ("claude.ai", "claude.com", "platform.claude.com", "console.anthropic.com")}
_CODEX_LINK_RE = re.compile(r"(https://auth\.openai\.com/\S+)\s")
_CODEX_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,6})\s")
_AGY_MENU = "Select login method"
_AGY_ERROR_RE = re.compile(r"Got an error:\s*(.+?)\s*(?:Press any key|$)", re.S)
_CLAUDE_TOKEN_RE = re.compile(r"sk-ant-oat\d\d-[A-Za-z0-9_-]{20,}")
_CLAUDE_ERROR_RE = re.compile(r"OAuth error:\s*(.+?)\s*(?:Press\s+Enter|$)", re.S)
# One word, no control characters: the code is typed into a terminal program.
_CODE_RE = re.compile(r"[A-Za-z0-9._~/+=%#-]{6,2048}")
# What agy writes for itself in its state dir; the account's own copies stay.
_AGY_SKIP = shutil.ignore_patterns("antigravity-oauth-token*", "settings.json", "conversation*", "brain",
                                   "log", "*.log", "crashes", "builtin", "presence", "annotations")


def _plain(output: bytes) -> str:
    """The text of terminal output. A cursor move stands for the gap between two words."""
    text = output.decode(errors="replace")
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[\d*[CG]", " ", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return re.sub(r"\x1b.", "", text)


def _hyperlink(provider, output: bytes) -> str:
    for match in _LINK_RE.finditer(output):
        url = match.group(1).decode(errors="replace")
        if url.split("/")[2] in _LINK_HOSTS[provider]:
            return url
    return ""


def _replace_file(source, target):
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".login-")   # mode 600
    try:
        with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
            shutil.copyfileobj(src, out)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


class Login:
    """One CLI login process, its terminal and its throwaway HOME."""

    def __init__(self, provider):
        self.provider = provider
        self.home = tempfile.mkdtemp(prefix="jobnavigator-login-")
        self.output = bytearray()
        self.process = None
        self.master = None
        self.timer = None
        self.finishing = False
        self.closed = False

    async def spawn(self):
        env = {**runtime._safe_env(), "HOME": self.home, "TERM": "xterm-256color"}
        if self.provider == "codex_cli":
            env["CODEX_HOME"] = os.path.join(self.home, ".codex")
            os.mkdir(env["CODEX_HOME"], 0o700)
        self.master, terminal = os.openpty()
        try:
            fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 400, 0, 0))
            os.set_blocking(self.master, False)
            asyncio.get_running_loop().add_reader(self.master, self._read)
            self.process = await asyncio.create_subprocess_exec(
                *COMMANDS[self.provider], stdin=terminal, stdout=terminal, stderr=terminal,
                env=env, cwd=self.home, start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        finally:
            os.close(terminal)

    def _read(self):
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno != errno.EIO:   # EIO: the CLI closed its terminal
                logger.warning("Sign-in terminal failed (%s)", type(exc).__name__)
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(self.master)
            return
        self.output += data
        del self.output[:-KEEP_OUTPUT]

    @property
    def running(self):
        return not self.closed and self.process is not None and self.process.returncode is None

    async def type(self, text):
        os.write(self.master, text.encode())
        await asyncio.sleep(0.3)   # the CLI must see a pasted text and the Enter after it as two inputs

    async def wait(self, look, seconds):
        """What look() finds within seconds, else None; also None soon after the CLI ended."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while loop.time() < deadline:
            running = self.running
            if not running:
                await asyncio.sleep(0.2)   # the last output may still be in the terminal
            if self.closed:
                return None
            if look():
                await asyncio.sleep(SETTLE)
                return None if self.closed else look()
            if not running:
                return None
            await asyncio.sleep(0.1)
        return None

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.timer is not None:
            self.timer.cancel()
        try:
            if self.process is not None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await self.process.wait()
        finally:
            if self.master is not None:
                asyncio.get_running_loop().remove_reader(self.master)
                os.close(self.master)
            self.output.clear()
            shutil.rmtree(self.home, ignore_errors=True)


class Logins:
    """The open sign-ins of one runner: at most one per account, each ended after LOGIN_TIMEOUT."""

    def __init__(self, provider):
        self.provider = provider
        self.open = {}

    def active(self):
        return len(self.open)

    async def _end(self, account, login):
        if self.open.get(account) is login:
            del self.open[account]
        await login.close()

    async def start(self, account_id=None) -> dict:
        """Open a sign-in for the account (None = the install's login); an earlier one ends."""
        account = uuid.UUID(str(account_id)) if account_id is not None else None
        with runtime._login_context(self.provider, account):
            while account in self.open:   # again after each wait: another start may have come in
                await self._end(account, self.open[account])
            if len(self.open) >= MAX_LOGINS:
                raise NonRetryableLLMError("Too many sign-ins are open. Try again in a few minutes.")
            login = self.open[account] = Login(self.provider)
            try:
                await login.spawn()
                login.timer = asyncio.get_running_loop().call_later(
                    LOGIN_TIMEOUT, lambda: asyncio.ensure_future(self._end(account, login)))
                link = await self._link(login)
            except FileNotFoundError:
                await self._end(account, login)
                raise NonRetryableLLMError("The CLI is not installed in this runner image") from None
            except BaseException:
                await self._end(account, login)
                raise
            if not link:
                await self._end(account, login)
                raise NonRetryableLLMError("The CLI did not give a sign-in link. Try again in a minute.")
            logger.info("Sign-in started (%s)", self.provider)
            return {**link, "expires_in": LOGIN_TIMEOUT}

    async def _link(self, login):
        if self.provider == "codex_cli":
            def look():
                text = _plain(bytes(login.output))
                url, code = _CODEX_LINK_RE.search(text), _CODEX_CODE_RE.search(text)
                return url and code and {"url": url.group(1), "user_code": code.group(1)}
            return await login.wait(look, LOGIN_START_WAIT)
        if self.provider == "antigravity_cli":
            if not await login.wait(lambda: _AGY_MENU in _plain(bytes(login.output)), LOGIN_START_WAIT):
                return None
            await login.type("\r")   # the first choice: Google OAuth
        url = await login.wait(lambda: _hyperlink(self.provider, bytes(login.output)), LOGIN_START_WAIT)
        return {"url": url} if url else None

    async def finish(self, account_id=None, code="") -> dict:
        """Type the code in and keep the login when it worked: {signed_in}, with the token for Claude
        Code (the app stores it) and waiting=True while Codex still waits for its website."""
        account = uuid.UUID(str(account_id)) if account_id is not None else None
        login = self.open.get(account)
        if login is None:
            raise NonRetryableLLMError(EXPIRED)
        if login.finishing:
            raise NonRetryableLLMError("This sign-in is being checked already")
        code = code.strip()
        # Claude Code's is code#state, and it refuses one half without ending.
        if self.provider != "codex_cli" and (not _CODE_RE.fullmatch(code)
                                             or (self.provider == "claude_code" and "#" not in code)):
            raise NonRetryableLLMError(
                "That is not the code. Copy the whole code from the sign-in page and paste it here.")
        login.finishing = True
        if self.provider != "codex_cli":
            login.timer.cancel()   # this ends the sign-in either way; the check has limits of its own
        waiting = False
        try:
            with runtime._login_context(self.provider, account):
                result = await getattr(self, f"_finish_{self.provider}")(login, account, code)
            waiting = bool(result.get("waiting"))
            if not waiting:
                logger.info("Sign-in finished (%s)", self.provider)
            return result
        finally:
            login.finishing = False
            if not waiting:
                await self._end(account, login)

    async def _submit(self, login, code, look):
        login.output.clear()
        await login.type(code)
        await login.type("\r")
        found = await login.wait(look, LOGIN_FINISH_WAIT)
        if not found:
            raise NonRetryableLLMError("The CLI did not finish the sign-in. Get a new link and try again.")
        return found

    def _refused(self, name, reason, code):
        reason = re.sub(r"https?://\S+", "", " ".join(reason.replace(code, "").split()))[:200]
        if "invalid_grant" in reason or "wasn't accepted" in reason:
            return NonRetryableLLMError("The code was not accepted. Get a new link and try again.")
        return NonRetryableLLMError(f"{name} could not sign in: {reason or 'no reason given'}")

    async def _finish_antigravity_cli(self, login, account, code):
        state = os.path.join(login.home, paths.AGY_STATE_SUBDIR)

        def look():
            if any(os.path.getsize(path) for path in paths.agy_token_files(login.home)):
                return "", True
            error = _AGY_ERROR_RE.search(_plain(bytes(login.output)))
            return error and (error.group(1), False)

        reason, signed_in = await self._submit(login, code, look)
        if not signed_in:
            raise self._refused("Antigravity", reason, code)
        note = ""
        try:
            await runtime._agy_models(home=login.home)
        except CLITimeoutError:
            note = "Signed in, but Antigravity did not list its models yet."
        except NonRetryableLLMError:
            raise NonRetryableLLMError(
                "Google accepted the code, but Antigravity is still signed out. Get a new link and try again.") from None
        except RuntimeError:
            note = "Signed in, but Antigravity did not list its models yet."
        home = paths.agy_home(account) if account is not None else os.path.expanduser("~")
        target = os.path.join(home, paths.AGY_STATE_SUBDIR)
        os.makedirs(target, mode=0o700, exist_ok=True)
        shutil.copytree(state, target, dirs_exist_ok=True, ignore=_AGY_SKIP)
        tokens = {os.path.basename(path): path for path in paths.agy_token_files(login.home)}
        for name, path in tokens.items():
            _replace_file(path, os.path.join(target, name))
        for path in paths.agy_token_files(home):   # a second token file of the login before this one
            if os.path.basename(path) not in tokens:
                os.remove(path)
        return {"signed_in": True, "note": note}

    async def _finish_claude_code(self, login, account, code):
        def look():
            text = _plain(bytes(login.output))
            token = _CLAUDE_TOKEN_RE.search(text)
            if token:
                return token.group(0), True
            error = _CLAUDE_ERROR_RE.search(text)
            return error and (error.group(1), False)

        found, signed_in = await self._submit(login, code, look)
        if not signed_in:
            raise self._refused("Claude Code", found, code)
        return {"signed_in": True, "token": found}

    async def _finish_codex_cli(self, login, account, code):
        """No code to type: the user enters Codex's own on the website, and the CLI then ends."""
        path = os.path.join(login.home, ".codex", "auth.json")
        if not await login.wait(lambda: not login.running, 5):
            if login.running:
                return {"signed_in": False, "waiting": True}
        if login.closed or not os.path.isfile(path):
            raise NonRetryableLLMError("Codex did not sign in. Get a new link and try again.")
        home = paths.codex_home(account) if account is not None else os.path.expanduser("~/.codex")
        _replace_file(path, os.path.join(home, "auth.json"))
        return {"signed_in": True}
