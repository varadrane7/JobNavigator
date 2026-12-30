"""Shared wire contract. Keep this module free of application dependencies."""

PROTOCOL_VERSION = 1
CLI_TIMEOUT = 300
AGY_TIMEOUT = 450
# Calls one runner executes at a time. The runner rejects the next call; the backend
# queues before it sends, so the wait is outside the HTTP and CLI timeouts.
RUNNER_SLOTS = 2
SERVICES = {
    "codex_cli": "codex-runner",
    "claude_code": "claude-runner",
    "antigravity_cli": "antigravity-runner",
}


class NonRetryableLLMError(RuntimeError):
    """A failure a retry cannot fix; the backend can use its fallback."""


class CLITimeoutError(NonRetryableLLMError):
    """A CLI exceeded its deadline; partial output is used for local cleanup only."""

    def __init__(self, message: str, stdout: bytes = b"", stderr: bytes = b""):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr

# GET /v1/models: how long a listing may wait behind running calls, then run.
MODELS_GATE_WAIT = 30
MODELS_TIMEOUT = 60
# A sign-in from the browser: how long the link stays open, then how long the CLI may take to
# print the link and to check the code.
LOGIN_TIMEOUT = 600
LOGIN_START_WAIT = 30
LOGIN_FINISH_WAIT = 60
# Providers whose CLI can list its models.
MODEL_LISTING = frozenset({"antigravity_cli"})
