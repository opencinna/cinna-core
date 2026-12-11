"""A fake GitHub (sign-in, refresh, installations, repositories) for tests.

    with fake_github(monkeypatch) as github:
        api = GitHubApi(client, headers, github)
        github.install("acme", repositories=["shop"])
        sign_in(db, api)
        ...
        assert github.count("refresh") == 1

``FakeGitHub`` answers as GitHub does: tokens rotate, pages are linked, a device
code is spent once. Steer one endpoint (``ENDPOINTS``) with :meth:`reply` (a
response or exception in place of GitHub's own) and :meth:`during` (something
that happens while the call is out). A request the fake doesn't expect fails the
test when the ``with`` ends, however the app took it; nothing reaches the network.

Row helpers stand in for the clock: nothing in the API can make a token expire.
"""
import asyncio
import inspect
import json
import re
import uuid
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlmodel import Session

from app.core.config import settings
from app.models import GitHubAccount, GitHubDeviceFlow
from app.services.github import coverage_service, device_flow_service, github_api

CLIENT_ID = "Iv-test-client"
API = f"{settings.API_V1_STR}/github"
ENDPOINTS = (
    "device_code", "poll", "refresh", "user", "installations", "repositories", "repository",
)

_INSTALLATION_REPOS = re.compile(r"/user/installations/(\d+)/repositories")
_REPOSITORY = re.compile(r"/repos/([^/]+)/([^/]+)")
_account = GitHubAccount.__table__  # type: ignore[attr-defined]
_flow = GitHubDeviceFlow.__table__  # type: ignore[attr-defined]


def utcnow() -> datetime:
    return datetime.now(UTC)


def github_json(body: Any, status: int = 200, **headers: str) -> httpx.Response:
    return github_raw(json.dumps(body).encode(), status, **headers)


def github_raw(body: bytes, status: int = 200, **headers: str) -> httpx.Response:
    # ``stream``: the app reads the raw body, which ``content=`` has consumed.
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))


@dataclass(frozen=True)
class Call:
    endpoint: str
    url: httpx.URL
    form: dict[str, str]
    token: str | None


Reply = httpx.Response | Exception | Callable[[Call], Any]


@dataclass
class FakeGitHub:
    """GitHub's side: one signed-in GitHub user and what the app reaches."""

    user: dict[str, Any] = field(
        default_factory=lambda: {"id": 583231, "login": "octo", "name": "Octo Cat"}
    )
    # What the person did with the code: "pending", "approved", or an error code.
    device_state: str = "pending"
    access_seconds: int | None = 8 * 3600
    # Raw, as GitHub lists them: put anything hostile in here.
    installations: list[dict[str, Any]] = field(default_factory=list)
    repositories: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    public_repositories: set[str] = field(default_factory=set)
    page_size: int = 100

    calls: list[Call] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    # Every token and device code ever given out.
    secrets: set[str] = field(default_factory=set)
    # Called with each request as it arrives.
    observer: Callable[[Call], None] | None = None

    access_token: str | None = None
    refresh_token: str | None = None
    device_code: str | None = None

    _replies: dict[str, deque[Reply]] = field(default_factory=lambda: defaultdict(deque))
    _during: dict[str, deque[Callable[[], Any]]] = field(
        default_factory=lambda: defaultdict(deque)
    )

    # ── Steering ────────────────────────────────────────────────────────────

    def install(
        self,
        owner: str,
        *,
        id: int | None = None,
        kind: str = "Organization",
        selection: str = "selected",
        repositories: list[str] | None = None,
        public: bool = False,
    ) -> int:
        """Install the app on ``owner``; returns the installation id."""
        installation_id = id or 7 + len(self.installations)
        self.installations.append(
            {
                "id": installation_id,
                "account": {"login": owner, "type": kind},
                "repository_selection": selection,
                "suspended_at": None,
            }
        )
        self.repositories[installation_id] = [
            {"full_name": f"{owner}/{name}", "private": not public}
            for name in repositories or []
        ]
        return installation_id

    def reply(self, endpoint: str, *replies: Reply) -> None:
        """The next answers of ``endpoint``, one call each; then GitHub's own."""
        assert endpoint in ENDPOINTS
        self._replies[endpoint].extend(replies)

    def during(self, endpoint: str, action: Callable[[], Any]) -> None:
        """Run ``action`` (blocking; may call the API) during the next call.

        GitHub has made up its answer by then, and the app hasn't got it yet.
        """
        assert endpoint in ENDPOINTS
        self._during[endpoint].append(action)

    def issue_tokens(self) -> dict[str, Any]:
        """A new pair, as GitHub's token endpoint answers; the old one is dead."""
        self.access_token = self.new_secret("ghu_")
        self.refresh_token = self.new_secret("ghr_")
        answer: dict[str, Any] = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_type": "bearer",
            "scope": "",
        }
        if self.access_seconds is not None:
            answer |= {
                "expires_in": self.access_seconds,
                "refresh_token_expires_in": 180 * 24 * 3600,
            }
        return answer

    def new_secret(self, prefix: str = "") -> str:
        secret = prefix + uuid.uuid4().hex
        self.secrets.add(secret)
        return secret

    # ── Looking ─────────────────────────────────────────────────────────────

    def count(self, *endpoints: str) -> int:
        """Calls to these endpoints; to all of them when none is named."""
        seen = Counter(call.endpoint for call in self.calls)
        return sum(seen[name] for name in endpoints or ENDPOINTS)

    def last(self, endpoint: str) -> Call:
        return [call for call in self.calls if call.endpoint == endpoint][-1]

    def assert_no_secret_in(self, text: str) -> None:
        # Not the text itself: the failure would print the secret's context.
        leaked = sum(secret in text for secret in self.secrets)
        assert not leaked, f"{leaked} token(s) or device code(s) leaked"

    # ── Answering ───────────────────────────────────────────────────────────

    async def handle(self, request: httpx.Request) -> httpx.Response:
        call = self._call(request)
        self.calls.append(call)
        if self.observer:
            self.observer(call)
        if self._replies[call.endpoint]:
            reply: Any = self._replies[call.endpoint].popleft()
            if callable(reply):
                reply = reply(call)
                if inspect.isawaitable(reply):
                    reply = await reply
        else:
            reply = getattr(self, f"_answer_{call.endpoint}")(call)
        if self._during[call.endpoint]:
            await asyncio.to_thread(self._during[call.endpoint].popleft())
        if isinstance(reply, Exception):
            raise reply
        return reply

    def _call(self, request: httpx.Request) -> Call:
        url, origin = request.url, f"{request.url.scheme}://{request.url.netloc.decode()}"
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        auth = request.headers.get("authorization")
        endpoint = None
        if origin == settings.GITHUB_WEB_URL and request.method == "POST":
            if url.path == "/login/device/code":
                endpoint = "device_code"
            elif url.path == "/login/oauth/access_token":
                endpoint = "refresh" if form.get("grant_type") == "refresh_token" else "poll"
            if form.get("client_id") != CLIENT_ID or auth or "client_secret" in form:
                endpoint = None
        elif origin == settings.GITHUB_API_URL and request.method == "GET":
            if url.path == "/user":
                endpoint = "user"
            elif url.path == "/user/installations":
                endpoint = "installations"
            elif _INSTALLATION_REPOS.fullmatch(url.path):
                endpoint = "repositories"
            elif _REPOSITORY.fullmatch(url.path):
                endpoint = "repository"
            if not auth or not auth.startswith("Bearer "):
                endpoint = None
        if any(secret in str(url) for secret in self.secrets):
            endpoint = None
        if endpoint is None:
            self.unexpected.append(f"{request.method} {origin}{url.path}")
            raise AssertionError(f"Unexpected request to GitHub: {self.unexpected[-1]}")
        return Call(endpoint, url, form, auth.removeprefix("Bearer ") if auth else None)

    def _answer_device_code(self, call: Call) -> httpx.Response:
        self.device_code, self.device_state = self.new_secret(), "pending"
        return github_json(
            {
                "device_code": self.device_code,
                "user_code": "ABCD-1234",
                "verification_uri": f"{settings.GITHUB_WEB_URL}/login/device",
                "expires_in": 900,
                "interval": 5,
            }
        )

    def _answer_poll(self, call: Call) -> httpx.Response:
        if not self.device_code or call.form.get("device_code") != self.device_code:
            return github_json({"error": "incorrect_device_code"})
        if self.device_state == "approved":
            self.device_code = None
            return github_json(self.issue_tokens())
        state = self.device_state
        return github_json({"error": "authorization_pending" if state == "pending" else state})

    def _answer_refresh(self, call: Call) -> httpx.Response:
        if not self.refresh_token or call.form.get("refresh_token") != self.refresh_token:
            return github_json({"error": "bad_refresh_token"})
        return github_json(self.issue_tokens())

    def _answer_user(self, call: Call) -> httpx.Response:
        return self._authenticated(call) or github_json(self.user)

    def _answer_installations(self, call: Call) -> httpx.Response:
        return self._authenticated(call) or self._page(
            call, "installations", self.installations
        )

    def _answer_repositories(self, call: Call) -> httpx.Response:
        match = _INSTALLATION_REPOS.fullmatch(call.url.path)
        assert match
        return self._authenticated(call) or self._page(
            call, "repositories", self.repositories.get(int(match[1]), [])
        )

    def _answer_repository(self, call: Call) -> httpx.Response:
        if refused := self._authenticated(call):
            return refused
        if call.url.path.removeprefix("/repos/").lower() in self.public_repositories:
            return github_json({"private": False})
        return github_json({"message": "Not Found"}, 404)

    def _authenticated(self, call: Call) -> httpx.Response | None:
        if self.access_token and call.token == self.access_token:
            return None
        return github_json({"message": "Bad credentials"}, 401)

    def _page(self, call: Call, key: str, items: list[Any]) -> httpx.Response:
        page = int(call.url.params.get("page", "1"))
        size = min(self.page_size, int(call.url.params.get("per_page", "30")))
        headers = {}
        if page * size < len(items):
            following = call.url.copy_merge_params({"page": str(page + 1)})
            headers["Link"] = f'<{following}>; rel="next", <{following}>; rel="last"'
        return github_json(
            {"total_count": len(items), key: items[(page - 1) * size : page * size]},
            **headers,
        )


def reset_github_state() -> None:
    """Forget what the process remembers of earlier tests (throttles, reads)."""
    coverage_service._failed_at.clear()
    coverage_service._reads.clear()
    device_flow_service._starts._hits.clear()


@contextmanager
def fake_github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    """GitHub switched on, and fake. ``monkeypatch`` restores it all."""
    github = FakeGitHub()
    monkeypatch.setattr(settings, "GITHUB_APP_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(settings, "GITHUB_APP_SLUG", "opencinna")
    monkeypatch.setattr(settings, "GITHUB_WEB_URL", "https://github.com")
    monkeypatch.setattr(settings, "GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setattr(github_api, "transport", httpx.MockTransport(github.handle))
    reset_github_state()
    yield github
    reset_github_state()
    assert github.unexpected == []


def set_coverage_budget(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """How long a route waits for a read of the installations."""
    defaults = coverage_service.GitHubCoverageService.refresh.__func__.__kwdefaults__
    monkeypatch.setitem(defaults, "budget_seconds", seconds)


# ── Our API, as one user ────────────────────────────────────────────────────


@dataclass
class GitHubApi:
    """The ``/github`` endpoints. Every answer is checked: not to be stored, and
    no token or device code in it."""

    client: TestClient
    headers: dict[str, str]
    github: FakeGitHub

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        r = self.client.request(method, f"{API}{path}", headers=self.headers, **kwargs)
        assert r.headers.get("cache-control") == "no-store", (method, path, r.status_code)
        self.github.assert_no_secret_in(f"{r.headers} {r.text}")
        return r

    def status(self) -> dict[str, Any]:
        r = self.call("GET", "/status")
        assert r.status_code == 200, r.text
        return r.json()

    def refresh(self) -> httpx.Response:
        return self.call("POST", "/refresh")

    def start(self) -> httpx.Response:
        return self.call("POST", "/device", json={})

    def poll(self, flow_id: str | uuid.UUID) -> httpx.Response:
        return self.call("GET", f"/device/{flow_id}")

    def cancel(self, flow_id: str | uuid.UUID) -> httpx.Response:
        return self.call("DELETE", f"/device/{flow_id}")

    def sign_out(self) -> httpx.Response:
        return self.call("DELETE", "/account")

    def repositories(self, **params: str) -> httpx.Response:
        return self.call("GET", "/repositories", params=params)


def start_sign_in(db: Session, api: GitHubApi) -> str:
    """Start a sign-in and make its first poll due; returns the flow id."""
    r = api.start()
    assert r.status_code == 200, r.text
    flow_id: str = r.json()["flow_id"]
    make_poll_due(db, flow_id)
    return flow_id


def sign_in(db: Session, api: GitHubApi) -> str:
    flow_id = start_sign_in(db, api)
    api.github.device_state = "approved"
    r = api.poll(flow_id)
    assert (r.status_code, r.json()) == (200, {"state": "connected"})
    return flow_id


# ── Rows ────────────────────────────────────────────────────────────────────


def edit_flow(db: Session, flow_id: str, **values: Any) -> None:
    result = db.execute(
        update(_flow).where(_flow.c.id == uuid.UUID(flow_id)).values(**values)
    )
    assert result.rowcount == 1  # type: ignore[attr-defined]
    db.commit()


def make_poll_due(db: Session, flow_id: str) -> None:
    edit_flow(db, flow_id, next_poll_at=utcnow() - timedelta(seconds=1))


def edit_account(db: Session, user_id: str, **values: Any) -> None:
    result = db.execute(
        update(_account).where(_account.c.user_id == uuid.UUID(user_id)).values(**values)
    )
    assert result.rowcount == 1  # type: ignore[attr-defined]
    db.commit()


def expire_access(db: Session, user_id: str, minutes_left: int = 9) -> None:
    edit_account(
        db, user_id, access_expires_at=utcnow() + timedelta(minutes=minutes_left)
    )


def age_coverage(db: Session, user_id: str, seconds: int = 11) -> None:
    edit_account(
        db, user_id, coverage_checked_at=utcnow() - timedelta(seconds=seconds)
    )


def github_rows(db: Session, user_id: str) -> tuple[Any, Any]:
    """The user's ``(account, device flow)`` rows as stored, or None."""
    key = uuid.UUID(user_id)
    rows = tuple(
        db.execute(select(table).where(table.c.user_id == key)).one_or_none()
        for table in (_account, _flow)
    )
    db.commit()
    return rows  # type: ignore[return-value]
