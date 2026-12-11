"""The HTTP calls to GitHub. No database, and nothing secret in a log or error.

Every failure to get a usable answer is :class:`GitHubUnreachable`. Tokens and
device codes are ``SecretStr`` so that no repr (a traceback's locals, Sentry)
shows one.
"""
import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import SplitResult, quote, urlsplit

import httpx
from pydantic import SecretStr

from app.core.config import settings
from app.services.credentials.oauth_provider import request_capped
from app.services.github.errors import (
    GitHubInstallationUnavailable,
    GitHubTokenRefused,
    GitHubUnreachable,
)

logger = logging.getLogger(__name__)

# Test seam: an ``httpx.MockTransport`` set here answers every call to GitHub.
transport: httpx.AsyncBaseTransport | None = None

# One call, all told: connecting, waiting, the body.
CALL_TIMEOUT_SECONDS = 20.0
MAX_PAGES = 50
_PAGE_SIZE = 100
_LOGIN_ANSWER_MAX_BYTES = 64 * 1024
_API_ANSWER_MAX_BYTES = 8 * 1024 * 1024

_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_TOKEN_RE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]{1,4096}")
_USER_CODE_RE = re.compile(r"[A-Za-z0-9-]{4,32}")
# Enterprise-managed logins hold an underscore.
_LOGIN_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
_REPO_PART_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_ERROR_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
_UNPRINTABLE_RE = re.compile(r'["\\\x00-\x1f\x7f-\x9f\ud800-\udfff]')


@dataclass(frozen=True)
class DeviceCode:
    device_code: SecretStr
    user_code: str = field(repr=False)
    verification_uri: str
    expires_in: int
    interval: int


@dataclass(frozen=True)
class TokenPair:
    access_token: SecretStr
    access_expires_at: datetime | None
    refresh_token: SecretStr | None
    refresh_expires_at: datetime | None


@dataclass(frozen=True)
class LoginAnswer:
    """An answer of ``/login/oauth/access_token``: a token pair or an error code."""

    pair: TokenPair | None
    # "" when GitHub named none, "unknown" when it is not a plain code.
    error: str
    interval: int | None = None


@dataclass(frozen=True)
class GitHubUser:
    id: int
    login: str
    name: str


@dataclass(frozen=True)
class Repository:
    owner: str
    name: str
    private: bool

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class AppInstallation:
    id: int
    owner: str
    owner_type: str  # "User" | "Organization"
    selection: str  # "all" | "selected"


# ── URLs ────────────────────────────────────────────────────────────────────


def web_url() -> str:
    return settings.GITHUB_WEB_URL.rstrip("/")


def api_url() -> str:
    return settings.GITHUB_API_URL.rstrip("/")


def _origin(parts: SplitResult) -> tuple[str, str | None, int | None]:
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, parts.hostname, port


def _same_origin(url: str, base: str) -> bool:
    """Whether ``url`` is on ``base``'s origin, with no user name in it."""
    if len(url) > 2048 or not url.isascii() or not url.isprintable() or "\\" in url:
        return False
    try:
        parts = urlsplit(url)
        return "@" not in parts.netloc and _origin(parts) == _origin(urlsplit(base))
    except ValueError:
        return False


def install_url() -> str:
    """Where the app is installed on another owner."""
    slug = quote(settings.GITHUB_APP_SLUG, safe="")
    return f"{web_url()}/apps/{slug}/installations/new"


def manage_url(installation: AppInstallation) -> str:
    """Where an installation's repositories are chosen."""
    if installation.owner_type == "Organization":
        owner = quote(installation.owner, safe="")
        return f"{web_url()}/organizations/{owner}/settings/installations/{installation.id}"
    return f"{web_url()}/settings/installations/{installation.id}"


def _next_link(header: str | None) -> tuple[str | None, bool]:
    """``(url, refused)``: the ``Link: …; rel="next"`` URL, only on the API's own
    origin. ``refused``: there is one, elsewhere, and it is not followed."""
    for part in (header or "").split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="?next"?', part)
        if match:
            url = match.group(1)
            if _same_origin(url, api_url()):
                return url, False
            return None, True
    return None, False


# ── Transport ───────────────────────────────────────────────────────────────


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        timeout=CALL_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "Cinna"},
    )


def _unreachable(what: str, reason: object) -> GitHubUnreachable:
    """``what`` and ``reason`` are ours: a fixed label, a status or a class name."""
    logger.warning("GitHub call failed: %s (%s)", what, reason)
    return GitHubUnreachable()


def _refused(what: str) -> GitHubTokenRefused:
    logger.warning("GitHub call refused the token: %s", what)
    return GitHubTokenRefused()


async def _send(
    client: httpx.AsyncClient,
    what: str,
    method: str,
    url: str,
    *,
    max_bytes: int,
    headers: dict[str, str],
    data: dict[str, str] | None = None,
) -> httpx.Response:
    try:
        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
            return await request_capped(
                client, method, url, max_bytes=max_bytes, headers=headers, data=data
            )
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
        raise _unreachable(what, type(exc).__name__) from None


def _json(what: str, response: httpx.Response) -> Any:
    try:
        return json.loads(response.content)
    except (ValueError, RecursionError):
        raise _unreachable(what, "unreadable") from None


async def _post_login(what: str, path: str, params: dict[str, SecretStr | str]) -> dict[str, Any]:
    async with _client() as client:
        response = await _send(
            client,
            what,
            "POST",
            f"{web_url()}{path}",
            max_bytes=_LOGIN_ANSWER_MAX_BYTES,
            headers={"Accept": "application/json"},
            data={
                key: value.get_secret_value() if isinstance(value, SecretStr) else value
                for key, value in params.items()
            },
        )
    # 4xx may carry an OAuth error code; a rate limit or a redirect carries none.
    status = response.status_code
    if status >= 500 or status in (403, 429) or 300 <= status < 400:
        raise _unreachable(what, status)
    body = _json(what, response)
    if not isinstance(body, dict):
        raise _unreachable(what, "unreadable")
    return body


async def _get_api(
    client: httpx.AsyncClient, what: str, url: str, token: SecretStr
) -> httpx.Response:
    """One authenticated read. The token only ever goes to the API's origin."""
    if not _same_origin(url, api_url()):
        raise _unreachable(what, "foreign origin")
    return await _send(
        client,
        what,
        "GET",
        url,
        max_bytes=_API_ANSWER_MAX_BYTES,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token.get_secret_value()}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )


async def _get_page(
    client: httpx.AsyncClient,
    what: str,
    url: str,
    token: SecretStr,
    *,
    skip_unavailable: bool = False,
) -> tuple[Any, str | None, bool]:
    """``(body, next_url, next_refused)``.

    Raises:
        GitHubTokenRefused: 401, the token itself is not accepted.
        GitHubInstallationUnavailable: only with ``skip_unavailable``: 404, or 403
            with an ``X-GitHub-SSO`` header. Other 403s (a rate limit) are not.
    """
    response = await _get_api(client, what, url, token)
    if response.status_code == 401:
        raise _refused(what)
    if skip_unavailable and (
        response.status_code == 404
        or (response.status_code == 403 and "x-github-sso" in response.headers)
    ):
        raise GitHubInstallationUnavailable()
    if response.status_code != 200:
        raise _unreachable(what, response.status_code)
    next_url, refused = _next_link(response.headers.get("link"))
    return _json(what, response), next_url, refused


# ── Signing in ──────────────────────────────────────────────────────────────


def _int(value: Any, low: int, high: int) -> int | None:
    """``value`` clamped into range; None when it is no positive whole number."""
    if type(value) is not int or value <= 0:
        return None
    return min(max(value, low), high)


async def request_device_code() -> DeviceCode:
    what = "device code"
    body = await _post_login(
        what, "/login/device/code", {"client_id": settings.GITHUB_APP_CLIENT_ID}
    )
    code, user_code, uri = (
        body.get(key) for key in ("device_code", "user_code", "verification_uri")
    )
    if (
        not isinstance(code, str)
        or not _TOKEN_RE.fullmatch(code)
        or not isinstance(user_code, str)
        or not _USER_CODE_RE.fullmatch(user_code)
    ):
        raise _unreachable(what, _error_code(body) or "unreadable")
    if not isinstance(uri, str) or not _same_origin(uri, web_url()):
        raise _unreachable(what, "foreign verification_uri")
    return DeviceCode(
        device_code=SecretStr(code),
        user_code=user_code,
        verification_uri=uri,
        expires_in=_int(body.get("expires_in"), 1, 3600) or 900,
        interval=_int(body.get("interval"), 1, 300) or 5,
    )


async def poll_device_token(device_code: SecretStr, now: datetime) -> LoginAnswer:
    body = await _post_login(
        "device poll",
        "/login/oauth/access_token",
        {
            "client_id": settings.GITHUB_APP_CLIENT_ID,
            "device_code": device_code,
            "grant_type": _DEVICE_GRANT,
        },
    )
    return _login_answer(body, now)


async def refresh_tokens(refresh_token: SecretStr, now: datetime) -> LoginAnswer:
    """Spends ``refresh_token`` and the access token beside it."""
    body = await _post_login(
        "token refresh",
        "/login/oauth/access_token",
        {
            "client_id": settings.GITHUB_APP_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
    return _login_answer(body, now)


def _error_code(body: dict[str, Any]) -> str:
    error = body.get("error")
    if error is None:
        return ""
    if isinstance(error, str) and _ERROR_CODE_RE.fullmatch(error):
        return error
    return "unknown"


def _login_answer(body: dict[str, Any], now: datetime) -> LoginAnswer:
    return LoginAnswer(
        pair=_token_pair(body, now),
        error=_error_code(body),
        interval=_int(body.get("interval"), 1, 300),
    )


def _token_pair(body: dict[str, Any], now: datetime) -> TokenPair | None:
    access, refresh = body.get("access_token"), body.get("refresh_token")
    if not isinstance(access, str) or not _TOKEN_RE.fullmatch(access):
        return None
    if refresh is not None and (
        not isinstance(refresh, str) or not _TOKEN_RE.fullmatch(refresh)
    ):
        return None
    year = 365 * 24 * 3600

    def expiry(key: str) -> datetime | None:
        seconds = _int(body.get(key), 1, 10 * year)
        return now + timedelta(seconds=seconds) if seconds else None

    return TokenPair(
        access_token=SecretStr(access),
        access_expires_at=expiry("expires_in"),
        refresh_token=SecretStr(refresh) if refresh else None,
        refresh_expires_at=expiry("refresh_token_expires_in") if refresh else None,
    )


# ── Reading ─────────────────────────────────────────────────────────────────


def _whole(value: Any) -> int | None:
    """A GitHub id: a positive whole number that fits a bigint."""
    return value if type(value) is int and 0 < value < 2**63 else None


async def get_user(token: SecretStr) -> GitHubUser:
    what = "user"
    async with _client() as client:
        body, _, _ = await _get_page(client, what, f"{api_url()}/user", token)
    if not isinstance(body, dict):
        raise _unreachable(what, "unreadable")
    user_id, login, name = _whole(body.get("id")), body.get("login"), body.get("name")
    if user_id is None or not isinstance(login, str) or not _LOGIN_RE.fullmatch(login):
        raise _unreachable(what, "unreadable")
    plain = _UNPRINTABLE_RE.sub("", name).strip()[:200] if isinstance(name, str) else ""
    return GitHubUser(id=user_id, login=login, name=plain or login)


async def list_installations(token: SecretStr) -> list[AppInstallation]:
    """The app's installations the user can see, without suspended ones."""
    found: list[AppInstallation] = []
    url = f"{api_url()}/user/installations?per_page={_PAGE_SIZE}"
    async with _client() as client:
        for _ in range(MAX_PAGES):
            body, next_url, _ = await _get_page(client, "installations", url, token)
            for raw in _items(body, "installations"):
                account = raw.get("account")
                if not isinstance(account, dict) or raw.get("suspended_at") is not None:
                    continue
                installation_id, owner = _whole(raw.get("id")), account.get("login")
                if (
                    installation_id is None
                    or not isinstance(owner, str)
                    or not _LOGIN_RE.fullmatch(owner)
                ):
                    continue
                is_org = account.get("type") == "Organization"
                # Only "all" is all; anything GitHub adds later counts as selected.
                everything = raw.get("repository_selection") == "all"
                found.append(
                    AppInstallation(
                        id=installation_id,
                        owner=owner,
                        owner_type="Organization" if is_org else "User",
                        selection="all" if everything else "selected",
                    )
                )
            if next_url is None:
                break
            url = next_url
    return found


async def list_installation_repositories(
    token: SecretStr, installation_id: int, limit: int | None = None
) -> tuple[list[Repository], bool]:
    """``(repositories, more)``; ``more``: some were left out.

    Raises:
        GitHubInstallationUnavailable: this installation cannot be read by the user.
    """
    found: list[Repository] = []
    next_url: str | None = None
    refused = False
    url = (
        f"{api_url()}/user/installations/{installation_id}/repositories"
        f"?per_page={_PAGE_SIZE}"
    )
    async with _client() as client:
        for _ in range(MAX_PAGES):
            body, next_url, refused = await _get_page(
                client, "installation repositories", url, token, skip_unavailable=True
            )
            for raw in _items(body, "repositories"):
                full_name = raw.get("full_name")
                owner, _, name = (
                    full_name.partition("/") if isinstance(full_name, str) else ("", "", "")
                )
                if is_repository_name(owner, name):
                    # Visibility GitHub did not name counts as private.
                    found.append(Repository(owner, name, raw.get("private") is not False))
            if next_url is None or (limit is not None and len(found) >= limit):
                break
            url = next_url
    if limit is not None and len(found) > limit:
        return found[:limit], True
    return found, next_url is not None or refused


async def is_public(token: SecretStr, owner: str, name: str) -> bool:
    """Whether a repository is public; one GitHub hides (404) is not."""
    what = "repository"
    if not is_repository_name(owner, name):
        raise _unreachable(what, "unreadable name")
    async with _client() as client:
        response = await _get_api(
            client, what, f"{api_url()}/repos/{owner}/{name}", token
        )
    if response.status_code == 404:
        return False
    if response.status_code == 401:
        raise _refused(what)
    if response.status_code != 200:
        raise _unreachable(what, response.status_code)
    body = _json(what, response)
    private = body.get("private") if isinstance(body, dict) else None
    if not isinstance(private, bool):
        raise _unreachable(what, "unreadable")
    return not private


def is_repository_name(owner: str, name: str) -> bool:
    return all(
        _REPO_PART_RE.fullmatch(part) and part not in (".", "..") for part in (owner, name)
    )


def _items(body: Any, key: str) -> list[dict[str, Any]]:
    items = body.get(key) if isinstance(body, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
