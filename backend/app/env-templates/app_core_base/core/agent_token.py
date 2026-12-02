"""
The env-core's agent auth token, read at use time.

The backend rotates the token on every configure (create/start/activate/
rebuild). When it delivers the token as a bind-mounted file (path in
``AGENT_AUTH_TOKEN_FILE``), a kept container sees the new value on the next
read without being recreated. Without that variable the token comes from the
``AGENT_AUTH_TOKEN`` env var, exactly as before.

Rules every reader follows:

- Call ``current_agent_token()`` per use; never cache it in a module constant.
- ``token_required()`` true and an empty token means fail closed: inbound
  requests get 503, HMAC verification is False, outbound callbacks are skipped.
- ``token_required()`` false (neither the file nor the env var configured) is
  the legacy dev mode in which inbound auth allows all.

Stdlib only: imported by the server, by the MCP bridge scripts and by the
``cinna_api`` SDK in workspace scripts.
"""

import logging
import os

logger = logging.getLogger(__name__)

TOKEN_FILE_ENV = "AGENT_AUTH_TOKEN_FILE"
TOKEN_ENV = "AGENT_AUTH_TOKEN"

# Last failure logged, so a missing file logs once rather than per request.
_last_logged_failure: str | None = None


def _token_file_path() -> str:
    return os.getenv(TOKEN_FILE_ENV, "").strip()


def file_mode() -> bool:
    """True when the token is delivered as a file (``AGENT_AUTH_TOKEN_FILE`` set)."""
    return bool(_token_file_path())


def _log_failure_once(message: str) -> None:
    global _last_logged_failure
    if message != _last_logged_failure:
        _last_logged_failure = message
        logger.error(message)


def _read_token_file(path: str) -> str:
    global _last_logged_failure
    try:
        with open(path, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError as exc:
        _log_failure_once(f"Agent auth token file {path} is unreadable: {exc.strerror or exc}")
        return ""
    if not token:
        _log_failure_once(f"Agent auth token file {path} is empty")
        return ""
    _last_logged_failure = None
    return token


def current_agent_token() -> str:
    """The token now: the file's content in file mode, else the env var. "" when absent."""
    path = _token_file_path()
    if path:
        return _read_token_file(path)
    return os.getenv(TOKEN_ENV, "")


def token_required() -> bool:
    """True when auth is configured at all, so an empty token must fail closed."""
    return file_mode() or bool(os.getenv(TOKEN_ENV))


def export_to_environ() -> None:
    """In file mode, mirror the current token into ``os.environ`` for child processes.

    Assigns only when the value changed, so a per-request call costs a file
    read and no environ write.
    """
    if not file_mode():
        return
    token = current_agent_token()
    if token and os.environ.get(TOKEN_ENV) != token:
        os.environ[TOKEN_ENV] = token
