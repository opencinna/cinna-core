"""
Fresh-read credentials accessor for agent scripts and the agent REST API SDK.

The platform syncs every credential linked to the agent into
``/app/workspace/credentials/credentials.json``. This accessor centralises
reading it — for a producer's ``agent_api`` handlers and for any workspace or
skill script.

CRITICAL: the file is read **fresh on every access**. The serving child is a
long-running process; if we cached the parsed credentials at import time we would
serve stale secrets across an OAuth refresh or a credential resync (the old
subprocess-per-request webapp model got freshness for free — this one must not
regress it).

Slots
-----
A skill finds its credential by **slot**: the credential's non-secret
``service_uri``, carried top-level on every real entry together with
``is_placeholder``. :meth:`_Credentials.require_slot` raises
:class:`CredentialMissing` with a message that names the slot and the fix, so a
script can fail in a way the agent can relay to the user verbatim.

OAuth access tokens
-------------------
:meth:`_Credentials.access_token` returns an OAuth access token (Google or an
OAuth Application credential) that is
valid for at least ``min_ttl`` seconds: the synced token when it has enough
life left, otherwise one fetched (and refreshed if needed) from the platform's
``POST /api/v1/agent/credentials/{id}/access-token``. Failures raise
:class:`CredentialRefreshError`, whose message is written for a person.

API tokens
----------
An ``api_token`` credential is delivered already derived: a header pair, or a
query pair for the ``query`` scheme, plus ``params`` (``{key: value}``) and
``secret_param_keys``. :meth:`_Credentials.api_token_auth` returns
``{"headers": {...}, "query": {...}}`` for any scheme;
:meth:`_Credentials.api_token_headers` returns the header pair and refuses a
``query`` credential; :meth:`_Credentials.credential_param` returns one extra
parameter. Their failures raise :class:`CredentialError` (a missing or
placeholder slot still raises :class:`CredentialMissing`).

Secret files
------------
A ``file`` credential's content is synced to
``credentials/files/<id>/<filename>``; its credentials.json entry carries only
``credential_data.file_path`` and metadata. :meth:`_Credentials.credential_file_path`
returns the absolute path and :meth:`_Credentials.credential_file_bytes` the
bytes. ``name`` is the slot (``service_uri``), else the credential id, else the
file's ``filename``, in that order. Failures raise :class:`CredentialMissing`
(``not_linked``, ``not_configured`` or ``file_missing``).

This module must stay importable with no network and without ``requests``:
:class:`AgentApiSession` is defined on first use; the token endpoint is called
with stdlib ``urllib``.
"""
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)


def _agent_token() -> str:
    """The agent auth token now (file-delivered tokens rotate in a kept container).

    This SDK also loads as the top-level ``cinna_api`` package in the agent_api
    child and in workspace scripts; both get ``PYTHONPATH=/app`` from the image,
    so ``core.agent_token`` resolves there. Without it, fall back to the env
    var, which env-core mirrors from the file before spawning children.
    """
    try:
        from core.agent_token import current_agent_token
    except ImportError:
        return os.getenv("AGENT_AUTH_TOKEN", "")
    return current_agent_token()


_CREDENTIALS_PATH = Path(
    os.getenv("CINNA_CREDENTIALS_PATH", "/app/workspace/credentials/credentials.json")
)

#: ``type`` markers of the synthetic entries the platform appends to
#: credentials.json. They are not credentials and never satisfy a slot.
#: Mirrors ``user_details_service.CURRENT_USER_TYPE`` and
#: ``agent_api_identity_service.OWNER_IDENTITY_TYPE`` (guarded by a unit test).
_CURRENT_USER_TYPE = "current_user"
_OWNER_IDENTITY_TYPE = "owner_identity_token"
_SYNTHETIC_TYPES = frozenset({_CURRENT_USER_TYPE, _OWNER_IDENTITY_TYPE})

_AGENT_API_TYPE = "agent_api"
_FILE_TYPE = "file"
_API_TOKEN_TYPE = "api_token"
_FILL_IN_FIX = "Fix: open the agent's Credentials tab and fill in the token."


def _uses_query_auth(data: dict) -> bool:
    """A delivered ``api_token`` payload that authenticates by query parameter.

    ``auth_scheme`` says so; a payload without one (an older platform) is a
    query credential only when it carries a query pair and no header.
    """
    scheme = data.get("auth_scheme")
    if scheme is not None:
        return scheme == "query"
    return bool(data.get("http_query_name")) and not data.get("http_header_name")


#: Human words for an issued agent_api key the platform synced token-less
#: (the entry's ``unavailable_reason``). Mirrors the Local Agent Kit hints.
_UNAVAILABLE_REASON_WORDS = {
    "key_revoked": "the key was revoked by its issuer or its producer is gone",
    "key_expired": "the key has expired",
    "key_paused": "the producer has paused API access",
    "oauth_app_disabled": "an administrator disabled this OAuth application",
}

_UNAVAILABLE_REASON_FIXES = {
    "key_revoked": "ask the producer's owner for a new key.",
    "key_expired": "ask the producer's owner for a new key.",
    "key_paused": "it works again by itself once the producer's owner resumes access.",
    "oauth_app_disabled": "it works again once an administrator enables the application.",
}


class CredentialMissing(Exception):
    """A slot the script needs has no usable credential.

    ``reason`` is ``"not_linked"`` (no credential with this slot is linked to
    the agent), ``"not_configured"`` (one is linked but not filled in yet), or,
    for an issued ``agent_api`` key the platform synced without its token,
    ``"key_revoked"``, ``"key_expired"`` or ``"key_paused"`` — then
    ``key_status`` carries the detailed status (e.g. ``"revoked_by_issuer"``).
    ``accepts_id`` marks a lookup that also accepted a credential id (see
    :meth:`_Credentials.agent_api_session`); the ``not_linked`` message then
    says so. ``"file_missing"`` is a secret-file lookup that found no file on
    disk, or (with ``candidate_ids`` set) more than one matching credential.
    ``str(exc)`` is stable and written for a person: relay it verbatim.
    """

    def __init__(
        self,
        slot: str,
        reason: str,
        key_status: str | None = None,
        accepts_id: bool = False,
        candidate_ids: tuple[str, ...] = (),
    ):
        # ``args`` must be the constructor arguments so the exception
        # round-trips through pickle; ``__str__`` builds the message.
        candidate_ids = tuple(candidate_ids)
        super().__init__(slot, reason, key_status, accepts_id, candidate_ids)
        self.slot = slot
        self.reason = reason
        self.key_status = key_status
        self.accepts_id = accepts_id
        self.candidate_ids = candidate_ids

    def __str__(self) -> str:
        if self.reason == "file_missing":
            if self.candidate_ids:
                return (
                    f"credential_missing: more than one secret file matches "
                    f"'{self.slot}' (credential ids: "
                    f"{', '.join(self.candidate_ids)}). Fix: pass one of these "
                    "credential ids instead."
                )
            return (
                f"credential_missing: the secret file for '{self.slot}' is not "
                "in the workspace. Fix: rebuild the environment so it receives "
                "secret files, or re-upload the file on the credential."
            )
        if self.reason in _UNAVAILABLE_REASON_WORDS:
            detail = f", {self.key_status}" if self.key_status else ""
            return (
                f"credential_unavailable: the credential for slot '{self.slot}' "
                f"is unavailable: {_UNAVAILABLE_REASON_WORDS[self.reason]} "
                f"({self.reason}{detail}). Fix: "
                f"{_UNAVAILABLE_REASON_FIXES[self.reason]}"
            )
        if self.reason not in ("not_linked", "not_configured"):
            detail = f", {self.key_status}" if self.key_status else ""
            return (
                f"credential_unavailable: the credential for slot '{self.slot}' "
                f"is unavailable ({self.reason}{detail})."
            )
        if self.reason == "not_configured":
            return (
                f"credential_missing: the credential for slot '{self.slot}' is "
                "linked but not filled in yet. Fix: open the agent's Credentials "
                "tab and complete it."
            )
        message = (
            f"credential_missing: no credential for slot '{self.slot}' is linked "
            "to this agent. Fix: open the agent's Credentials tab and link a "
            f"credential whose service URI (slot) is '{self.slot}'."
        )
        if self.accepts_id:
            message += (
                " An agent_api connection without a slot is reached by its "
                "credential id instead: agent_api_session('<credential id>'), "
                "with the id from credentials/README.md."
            )
        return message


class CredentialError(Exception):
    """A linked credential cannot be used the way the script asks.

    Raised by the ``api_token`` helpers: a ``query`` credential asked for a
    header, a missing extra parameter, a credential of another type, or one
    synced without a token value. ``str(exc)`` names the slot and keys only,
    never a value: relay it verbatim.
    """


_REFRESH_ERROR_MESSAGES = {
    "credential_not_linked": (
        "credential '{cid}' is not linked to this agent. Fix: open the agent's "
        "Credentials tab and link it."
    ),
    "not_refreshable": (
        "credential '{cid}' is not an OAuth credential, so it has no "
        "access token to fetch."
    ),
    "reauthorization_required": (
        "the OAuth provider no longer accepts the authorization for credential '{cid}'. "
        "Fix: ask the user to re-authorize this credential in the platform's "
        "credential settings."
    ),
    "provider_error": (
        "the OAuth provider could not issue a new access token for credential '{cid}' right "
        "now. Try again in a minute."
    ),
    "oauth_not_configured": (
        "Google OAuth is not configured on the platform, so the token for "
        "credential '{cid}' cannot be refreshed. Ask a platform administrator."
    ),
    "oauth_app_disabled": (
        "the OAuth application behind credential '{cid}' is disabled by an "
        "administrator, so no access token can be issued. Tell the user; it "
        "works again once an administrator re-enables the application."
    ),
    "refresh_in_progress": (
        "another refresh of credential '{cid}' is in progress and the synced "
        "token has expired. Try again in a few seconds."
    ),
    "unauthorized": (
        "the platform rejected this environment's credentials while fetching "
        "a token for credential '{cid}'. Fix: restart (or rebuild) the "
        "environment."
    ),
    "unavailable": (
        "the platform could not be reached to refresh credential '{cid}' and "
        "the synced token has expired. Try again shortly."
    ),
}

_TOKEN_REQUEST_TIMEOUT_SECONDS = 20
#: Mirrors the platform's ``OAUTH_ON_DEMAND_MAX_MIN_TTL_SECONDS`` default.
_MAX_MIN_TTL_SECONDS = 1800
_IN_PROGRESS_RETRY_DELAY_SECONDS = 1.5


class CapabilityRequestRateLimited(ValueError):
    """A capability request was refused because the caller hit the daily limit.

    ``retry_after`` is the number of seconds until another request is accepted
    (from the ``Retry-After`` header; None if the platform sent none).
    """

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


#: The platform-owned route on every agent_api proxy that takes capability
#: requests (``/_cinna/`` is reserved: a producer route under it is shadowed).
_CAPABILITY_REQUESTS_PATH = "/_cinna/improvement-requests"


def _response_detail(response: Any) -> str:
    """A short, human-readable ``detail`` from a platform error response."""
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001 — not JSON / not an object
        detail = None
    expected = None
    if isinstance(detail, dict) and isinstance(detail.get("errors"), list):
        # The 422 shape: {"message", "errors": [...], "expected": {...}}.
        expected = detail.get("expected")
        detail = detail["errors"]
    if isinstance(detail, list):
        parts = []
        for item in detail:
            if isinstance(item, dict):
                loc = ".".join(str(p) for p in item.get("loc") or ())
                parts.append(f"{loc}: {item.get('msg')}" if loc else str(item.get("msg")))
        detail = "; ".join(parts)
    if detail and expected:
        detail = f"{detail}. Expected body: {json.dumps(expected)}"
    return str(detail) if detail else f"HTTP {response.status_code}"


def _raise_for_capability_response(response: Any) -> None:
    """Map a capability-request response to the SDK's errors."""
    status = response.status_code
    if status == 429:
        raw = response.headers.get("Retry-After")
        try:
            retry_after = int(raw) if raw is not None else None
        except ValueError:
            retry_after = None
        raise CapabilityRequestRateLimited(
            f"capability request refused: {_response_detail(response)}", retry_after
        )
    if status in (401, 413, 422):
        raise ValueError(f"capability request refused: {_response_detail(response)}")
    response.raise_for_status()


class CredentialRefreshError(Exception):
    """An OAuth access token could not be obtained.

    ``code`` is one of ``credential_not_linked``, ``not_refreshable``,
    ``reauthorization_required``, ``provider_error``, ``refresh_in_progress``,
    ``oauth_not_configured``, ``oauth_app_disabled``, ``unauthorized`` or ``unavailable``. ``str(exc)`` is written for a person: relay it verbatim.
    """

    def __init__(self, code: str, credential_id: str):
        super().__init__(code, credential_id)
        self.code = code
        self.credential_id = credential_id

    def __str__(self) -> str:
        template = _REFRESH_ERROR_MESSAGES.get(
            self.code, "could not get an access token for credential '{cid}' ({code})."
        )
        return f"{self.code}: " + template.format(cid=self.credential_id, code=self.code)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """``(scheme, host, effective port)`` of an absolute URL, lowercased.

    ``None`` when the URL has no host or an unparseable port, which never
    equals any origin.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    scheme = parts.scheme.lower()
    if port is None:
        port = _DEFAULT_PORTS.get(scheme)
    return scheme, parts.hostname.lower(), port


_agent_api_session_class: type | None = None


def _get_agent_api_session_class() -> type:
    """Define :class:`AgentApiSession` on first use, so importing this module
    never imports ``requests``."""
    global _agent_api_session_class
    if _agent_api_session_class is not None:
        return _agent_api_session_class

    import requests
    from requests.structures import CaseInsensitiveDict

    class AgentApiSession(requests.Session):
        """A ``requests.Session`` pre-authorised for one ``agent_api`` connection.

        A relative ``url`` is joined onto :attr:`base_url` with exactly one
        ``/``; an absolute ``http(s)://`` URL is sent as given.

        Credentials only go to the producer. The ``Authorization`` and
        caller-identity headers are sent only when the request URL has the same
        origin as :attr:`base_url`: scheme, host and effective port, with scheme
        and host compared case-insensitively. A relative URL always gets them.
        An absolute URL to any other origin is sent without them. A header the
        caller passes explicitly for that one request is still sent. The
        session's own headers are never changed.

        Redirects follow the same rule: a redirect whose target origin is not
        :attr:`base_url`'s origin (a different host, scheme or port, so also a
        same-host http→https upgrade) loses both headers before it is sent.

        Only the verb methods (``get``, ``post``, ... and ``request``) are
        guarded. ``session.send(session.prepare_request(...))`` bypasses
        :meth:`request` and sends the session headers to any URL, so scripts
        should use the verb methods.
        """

        def __init__(
            self,
            base_url: str,
            spec_url: str | None,
            improvement_requests_url: str | None = None,
        ):
            super().__init__()
            self.base_url = base_url
            self.spec_url = spec_url
            self.improvement_requests_url = improvement_requests_url
            self._credential_header_names: list[str] = []

        def _capability_requests_url(self) -> str:
            return self.improvement_requests_url or (
                f"{self.base_url.rstrip('/')}{_CAPABILITY_REQUESTS_PATH}"
            )

        def capability_requests(self) -> list[dict]:
            """Your capability requests on this API, newest first.

            Each has ``id``, ``title``, ``status`` (``new``, ``in_progress``,
            ``completed``, ``declined``), ``resolution_note``, ``created_at``,
            ``status_changed_at`` and ``spec_version_seen``. Raises
            ``ValueError`` when the platform refuses (e.g. no caller identity).
            """
            response = self.get(self._capability_requests_url())
            _raise_for_capability_response(response)
            return list((response.json() or {}).get("data") or [])

        def file_capability_request(
            self,
            title: str,
            need: str,
            *,
            proposed_endpoint: dict | None = None,
            example_request: str | None = None,
            example_response: str | None = None,
            spec_version_seen: str | None = None,
        ) -> dict:
            """Ask the producer's owner for a capability this API lacks.

            Confirm the draft with the user before calling this. Returns the
            filed request (``id``, ``title``, ``status`` ...). Raises
            ``ValueError`` on 401 (no caller identity), 413 (too large) or 422
            (invalid fields), with the platform's detail, and
            :class:`CapabilityRequestRateLimited` (a ``ValueError``, with
            ``retry_after``) on 429.
            """
            payload: dict[str, Any] = {"title": title, "need": need}
            optional = {
                "proposed_endpoint": proposed_endpoint,
                "example_request": example_request,
                "example_response": example_response,
                "spec_version_seen": spec_version_seen,
            }
            payload.update({k: v for k, v in optional.items() if v is not None})
            response = self.post(self._capability_requests_url(), json=payload)
            _raise_for_capability_response(response)
            return response.json()

        def set_credential_header(self, name: str, value: str) -> None:
            """Set a session header sent only to :attr:`base_url`'s origin."""
            self.headers[name] = value
            self._credential_header_names.append(name)

        def request(self, method, url, *args, **kwargs):  # type: ignore[override]
            target = str(url)
            if not target.lower().startswith(("http://", "https://")):
                target = f"{self.base_url.rstrip('/')}/{target.lstrip('/')}"
            elif not self._is_producer_origin(target):
                # ``headers`` is the third positional after method and url.
                if len(args) > 2:
                    args = (*args[:2], self._without_credentials(args[2]), *args[3:])
                else:
                    kwargs["headers"] = self._without_credentials(
                        kwargs.get("headers")
                    )
            return super().request(method, target, *args, **kwargs)

        def _is_producer_origin(self, url: str) -> bool:
            origin = _origin(url)
            return origin is not None and origin == _origin(self.base_url)

        def _without_credentials(self, headers: Any) -> CaseInsensitiveDict:
            # requests drops a merged header whose per-request value is None.
            merged = CaseInsensitiveDict(headers or {})
            for name in self._credential_header_names:
                if name not in merged:
                    merged[name] = None
            return merged

        def rebuild_auth(self, prepared_request, response):  # type: ignore[override]
            # requests strips only ``Authorization``, and only on a host
            # change; the caller-identity header would otherwise follow a
            # redirect anywhere.
            super().rebuild_auth(prepared_request, response)
            if not self._is_producer_origin(str(prepared_request.url)):
                for name in self._credential_header_names:
                    if name in prepared_request.headers:
                        del prepared_request.headers[name]

    _agent_api_session_class = AgentApiSession
    return AgentApiSession


class _Credentials:
    """Typed accessor over credentials.json. Reads the file fresh on each call."""

    def _load(self) -> list[dict]:
        """Read + parse credentials.json. Returns [] when missing/unreadable."""
        try:
            if not _CREDENTIALS_PATH.is_file():
                return []
            with open(_CREDENTIALS_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
            # Tolerate a {"credentials": [...]} envelope just in case.
            if isinstance(data, dict) and isinstance(data.get("credentials"), list):
                return data["credentials"]
            logger.warning("credentials.json has unexpected shape: %s", type(data).__name__)
            return []
        except (OSError, json.JSONDecodeError) as e:
            logger.warning("Failed to read credentials.json: %s", e)
            return []

    def all(self) -> list[dict]:
        """Return every credential dict (read fresh)."""
        return self._load()

    def get(self, credential_id: str) -> dict | None:
        """
        Return the credential whose ``id`` (or ``name``) matches, or None.

        Reads the file fresh so a just-refreshed token is picked up.
        """
        for cred in self._load():
            if str(cred.get("id")) == str(credential_id) or cred.get("name") == credential_id:
                return cred
        return None

    def access_token(self, credential_id: str, *, min_ttl: int = 300) -> str:
        """
        Return an OAuth access token (Google or an OAuth Application) valid for at least ``min_ttl`` seconds.

        Uses the synced token when it has enough life left (no network);
        otherwise asks the platform, which refreshes it if needed. Call it again
        right before a long batch instead of holding one token. Never logs the
        token.

        Raises :class:`CredentialRefreshError` (relay ``str(exc)`` verbatim).
        """
        cid = str(credential_id)
        min_ttl = max(0, min(int(min_ttl), _MAX_MIN_TTL_SECONDS))
        entry = self.get(cid)
        if entry is None:
            raise CredentialRefreshError("credential_not_linked", cid)
        data = entry.get("credential_data") or {}
        local_token = data.get("access_token")
        expires_at = data.get("expires_at")
        remaining = (
            expires_at - time.time() if isinstance(expires_at, (int, float)) else None
        )
        if local_token and remaining is not None and remaining > min_ttl:
            return local_token

        real_id = str(entry.get("id") or cid)
        known_expires_at = (
            int(expires_at) if isinstance(expires_at, (int, float)) else None
        )
        try:
            try:
                return self._fetch_access_token(real_id, min_ttl, known_expires_at)
            except CredentialRefreshError as e:
                if e.code != "refresh_in_progress":
                    raise
                # Another worker is refreshing right now: one short retry.
                time.sleep(_IN_PROGRESS_RETRY_DELAY_SECONDS)
                return self._fetch_access_token(real_id, min_ttl, known_expires_at)
        except _PlatformUnavailable as e:
            if local_token and remaining is not None and remaining > 0:
                logger.warning(
                    "Could not refresh credential %s via the platform (%s); "
                    "using the synced token (%.0f s left)",
                    real_id, e, remaining,
                )
                return local_token
            raise CredentialRefreshError("unavailable", real_id) from None

    @staticmethod
    def _fetch_access_token(
        credential_id: str, min_ttl: int, known_expires_at: int | None
    ) -> str:
        """POST to the platform's access-token endpoint (env vars read now)."""
        backend_url = os.getenv("BACKEND_URL")
        auth_token = _agent_token()
        env_id = os.getenv("ENV_ID")
        if not (backend_url and auth_token and env_id):
            raise _PlatformUnavailable("platform connection settings are missing")

        url = (
            f"{backend_url.rstrip('/')}/api/v1/agent/credentials/"
            f"{credential_id}/access-token"
        )
        request = urllib.request.Request(
            url,
            data=json.dumps(
                {"min_ttl": int(min_ttl), "known_expires_at": known_expires_at}
            ).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {auth_token}",
                "X-Agent-Env-Id": env_id,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=_TOKEN_REQUEST_TIMEOUT_SECONDS
            ) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise CredentialRefreshError("unauthorized", credential_id) from None
            code = _error_code(e)
            if code is None:
                raise _PlatformUnavailable(f"HTTP {e.code}") from None
            raise CredentialRefreshError(code, credential_id) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise _PlatformUnavailable(type(e).__name__) from None

        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            raise _PlatformUnavailable("response had no access token")
        return token

    def by_type(self, credential_type: str) -> dict | None:
        """
        Return the first credential of the given ``type`` (e.g. "odoo",
        "email_imap"), or None. Reads the file fresh.
        """
        for cred in self._load():
            if cred.get("type") == credential_type:
                return cred
        return None

    def all_by_type(self, credential_type: str) -> list[dict]:
        """Return every credential of the given ``type`` (read fresh)."""
        return [c for c in self._load() if c.get("type") == credential_type]

    def by_slot(self, slot: str) -> dict | None:
        """
        Return a real credential whose ``service_uri`` equals ``slot``, or
        None. Prefer an available, filled credential over a token-less
        (``unavailable_reason``) one and over any remaining placeholder, so
        linking a replacement makes the slot usable immediately. Synthetic
        entries never match. Reads the file fresh.
        """
        return self._find_slot(self._load(), slot)

    def require_slot(self, slot: str) -> dict:
        """
        Return the credential for ``slot``, or raise :class:`CredentialMissing`:
        ``not_linked`` when none is linked, ``not_configured`` when the linked
        one is still a placeholder, or the entry's ``unavailable_reason``
        (``key_revoked`` / ``key_expired`` / ``key_paused``, with
        ``.key_status``) for an issued key synced without its token. Reads the
        file fresh.
        """
        return self._require_slot_in(self._load(), slot)

    def api_token_auth(self, slot: str) -> dict[str, dict[str, str]]:
        """
        Return ``{"headers": {name: value} | {}, "query": {name: value} | {}}``
        for the ``api_token`` credential of ``slot``, whatever its scheme:
        bearer, custom and basic fill ``headers``, query fills ``query``.
        Send both as they are. Raises :class:`CredentialMissing` for a missing
        or placeholder slot and :class:`CredentialError` for a credential of
        another type or one without a token value. Reads the file fresh.
        """
        data = self._api_token_data(slot)
        header, header_value = data.get("http_header_name"), data.get("http_header_value")
        query, query_value = data.get("http_query_name"), data.get("http_query_value")
        if header and header_value:
            return {"headers": {str(header): str(header_value)}, "query": {}}
        if query and query_value:
            return {"headers": {}, "query": {str(query): str(query_value)}}
        raise CredentialError(f"credential '{slot}' has no token value. {_FILL_IN_FIX}")

    def api_token_headers(self, slot: str) -> dict[str, str]:
        """
        Return ``{header name: header value}`` for the ``api_token`` credential
        of ``slot``. A ``query`` credential has no header and raises
        :class:`CredentialError` (use :meth:`api_token_auth`); this never
        returns an empty dict. Reads the file fresh.
        """
        data = self._api_token_data(slot)
        if _uses_query_auth(data):
            raise CredentialError(
                f"credential '{slot}' uses query auth; use api_token_auth()"
            )
        header, value = data.get("http_header_name"), data.get("http_header_value")
        if not header or not value:
            raise CredentialError(f"credential '{slot}' has no token value. {_FILL_IN_FIX}")
        return {str(header): str(value)}

    def credential_param(
        self, slot: str, key: str, required: bool = True
    ) -> str | None:
        """
        Return the extra parameter ``key`` of the credential for ``slot``
        (``credential_data.params``), or None when it is missing or empty and
        ``required`` is false. A required missing key raises
        :class:`CredentialError`. A missing or placeholder slot raises
        :class:`CredentialMissing`. Reads the file fresh.
        """
        data = self.require_slot(slot).get("credential_data")
        params = data.get("params") if isinstance(data, dict) else None
        value = params.get(key) if isinstance(params, dict) else None
        if value is None or value == "":
            if required:
                raise CredentialError(
                    f"credential '{slot}' has no parameter '{key}'. "
                    "Add it under Advanced parameters."
                )
            return None
        return str(value)

    def _api_token_data(self, slot: str) -> dict:
        """The delivered ``credential_data`` of the ``api_token`` credential for ``slot``."""
        entry = self.require_slot(slot)
        if entry.get("type") != _API_TOKEN_TYPE:
            raise CredentialError(
                f"credential '{slot}' is of type '{entry.get('type')}', "
                f"not '{_API_TOKEN_TYPE}'."
            )
        data = entry.get("credential_data")
        return data if isinstance(data, dict) else {}

    def agent_api_session(self, slot: str) -> Any:
        """
        Return an ``AgentApiSession`` (a ``requests.Session``) for the
        ``agent_api`` credential in ``slot`` (a connection or an issued key).
        ``slot`` may also be the credential's ``id``: a slot match wins, and
        the id is the way to reach a connection that has no slot (no
        ``service_uri``). The session carries
        ``Authorization: Bearer <token>`` plus the caller-identity header when
        the platform provided one (an issued key's identity is bound to the key;
        the producer ignores the header for it), and ``.base_url`` /
        ``.spec_url`` from the credential. ``capability_requests()`` and
        ``file_capability_request(...)`` talk to the platform's capability
        request route for this API.

        Raises :class:`CredentialMissing` like :meth:`require_slot` (including
        ``key_revoked`` / ``key_expired`` / ``key_paused``), and
        ``ValueError`` when the slot holds a credential of another type.
        """
        entries = self._load()
        entry = self._find_slot(entries, slot) or self._find_by_id(entries, slot)
        self._raise_if_unusable(entry, slot, accepts_id=True)
        if entry.get("type") != _AGENT_API_TYPE:
            raise ValueError(
                f"The credential for '{slot}' is of type "
                f"'{entry.get('type')}', not '{_AGENT_API_TYPE}'."
            )

        data = entry.get("credential_data") or {}
        session = _get_agent_api_session_class()(
            base_url=str(data.get("base_url") or ""),
            spec_url=data.get("spec_url"),
            improvement_requests_url=data.get("improvement_requests_url"),
        )
        session.set_credential_header(
            "Authorization", f"Bearer {data.get('token') or ''}"
        )

        identity = next(
            (e for e in entries if e.get("type") == _OWNER_IDENTITY_TYPE), None
        )
        if identity is not None:
            identity_data = identity.get("credential_data") or {}
            header, token = identity_data.get("header"), identity_data.get("token")
            if header and token:
                session.set_credential_header(header, token)
        return session

    def credential_file_path(self, name: str) -> str:
        """
        Return the absolute path of a ``file`` credential's synced file.

        ``name`` is matched against ``file`` credentials only: the slot
        (``service_uri``) first, then the credential ``id``, then
        ``credential_data.filename``; the first rule with any match decides.

        Raises :class:`CredentialMissing`: ``not_linked`` (nothing matches),
        ``not_configured`` (the match is a placeholder with no file yet), or
        ``file_missing`` (two usable matches, with ``.candidate_ids``; or the
        file is not on disk under ``credentials/files/``). Reads fresh.
        """
        return str(self._secret_file_path(self._load(), name))

    def credential_file_bytes(self, name: str) -> bytes:
        """
        Return the bytes of a ``file`` credential's synced file.

        Resolves ``name`` and raises exactly like :meth:`credential_file_path`.
        """
        path = self._secret_file_path(self._load(), name)
        try:
            return path.read_bytes()
        except OSError:
            raise CredentialMissing(name, "file_missing") from None

    @classmethod
    def _secret_file_path(cls, entries: list[dict], name: str) -> Path:
        """The on-disk path of the ``file`` credential ``name`` resolves to."""
        entry = cls._find_file_entry(entries, name)
        data = entry.get("credential_data")
        file_path = data.get("file_path") if isinstance(data, dict) else None
        if not isinstance(file_path, str) or not file_path:
            raise CredentialMissing(name, "file_missing")

        workspace_root = _CREDENTIALS_PATH.parent.parent
        try:
            files_root = (workspace_root / "credentials" / "files").resolve()
            path = (workspace_root / file_path).resolve()
        except (OSError, RuntimeError):
            raise CredentialMissing(name, "file_missing") from None
        if path == files_root or not path.is_relative_to(files_root):
            raise CredentialMissing(name, "file_missing")
        if not path.is_file():
            raise CredentialMissing(name, "file_missing")
        return path

    @classmethod
    def _find_file_entry(cls, entries: list[dict], name: str) -> dict:
        """The one usable ``file`` entry for ``name`` (slot, then id, then
        filename), or raise :class:`CredentialMissing`."""
        if not isinstance(name, str) or not name:
            raise CredentialMissing(str(name), "not_linked")
        candidates = [c for c in entries if c.get("type") == _FILE_TYPE]

        def filename_of(cred: dict) -> Any:
            data = cred.get("credential_data")
            return data.get("filename") if isinstance(data, dict) else None

        rules = (
            lambda c: c.get("service_uri") == name,
            lambda c: str(c.get("id")) == name,
            lambda c: filename_of(c) == name,
        )
        for matches in rules:
            group = [c for c in candidates if matches(c)]
            if not group:
                continue
            usable = [
                c for c in group
                if c.get("is_placeholder") is not True and not c.get("unavailable_reason")
            ]
            if len(usable) > 1:
                raise CredentialMissing(
                    name,
                    "file_missing",
                    candidate_ids=tuple(str(c.get("id")) for c in usable),
                )
            if usable:
                return usable[0]
            unavailable = next((c for c in group if c.get("unavailable_reason")), None)
            cls._raise_if_unusable(unavailable or group[0], name)
        raise CredentialMissing(name, "not_linked")

    @staticmethod
    def _find_slot(entries: list[dict], slot: str) -> dict | None:
        """The best entry for ``slot``: an available, filled one first, then an
        unavailable (token-less issued key) one, then a placeholder."""
        unavailable = None
        placeholder = None
        for cred in entries:
            if cred.get("type") in _SYNTHETIC_TYPES:
                continue
            if cred.get("service_uri") != slot:
                continue
            if cred.get("is_placeholder") is True:
                if placeholder is None:
                    placeholder = cred
            elif cred.get("unavailable_reason"):
                if unavailable is None:
                    unavailable = cred
            else:
                return cred
        return unavailable or placeholder

    @staticmethod
    def _find_by_id(entries: list[dict], credential_id: str) -> dict | None:
        """The real (non-synthetic) entry whose ``id`` is ``credential_id``."""
        for cred in entries:
            if cred.get("type") in _SYNTHETIC_TYPES:
                continue
            if cred.get("id") == credential_id:
                return cred
        return None

    @classmethod
    def _require_slot_in(cls, entries: list[dict], slot: str) -> dict:
        entry = cls._find_slot(entries, slot)
        cls._raise_if_unusable(entry, slot)
        return entry

    @staticmethod
    def _raise_if_unusable(
        entry: dict | None, slot: str, accepts_id: bool = False
    ) -> None:
        """Raise :class:`CredentialMissing` unless ``entry`` is filled and available."""
        if entry is None:
            raise CredentialMissing(slot, "not_linked", accepts_id=accepts_id)
        if entry.get("is_placeholder") is True:
            raise CredentialMissing(slot, "not_configured")
        if entry.get("unavailable_reason"):
            raise CredentialMissing(
                slot, str(entry["unavailable_reason"]), entry.get("key_status")
            )


class _PlatformUnavailable(Exception):
    """The platform endpoint could not be used (internal; never raised to callers)."""


def _error_code(error: "urllib.error.HTTPError") -> str | None:
    """``detail.code`` from a platform error response, or None."""
    try:
        payload = json.loads(error.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


# Singleton accessor — stateless (no caching), safe to import once.
credentials = _Credentials()
