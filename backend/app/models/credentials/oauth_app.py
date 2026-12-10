"""OAuth Applications: admin-registered generic OAuth 2.0 providers.

An ``OAuthApp`` is the provider side of an ``oauth2_app`` credential: the
endpoints, the client registration and the non-secret parameters an agent needs
to call the provider's API. Superusers manage the registry
(``/admin/oauth-apps``); signed-in users only see the enabled apps through
``/oauth-apps`` (six fields) and pick one when they create a credential, whose
``credential.oauth_app_id`` column then points here (FK ON DELETE RESTRICT).

The client secret is stored Fernet-encrypted in ``client_secret_encrypted``
(``app.core.security.encrypt_field``) and is write-only: no response carries it,
admin responses expose only ``has_client_secret``.
"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit

import sqlalchemy as sa
from pydantic import field_validator
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Column, Field, SQLModel

from app.core.service_uri import validate_default_service_uri, validate_match_uris

OAuthAppAuthMethod = Literal["client_secret_post", "client_secret_basic", "none"]

AUTH_METHODS_REQUIRING_SECRET = frozenset({"client_secret_post", "client_secret_basic"})
DEFAULT_AUTH_METHOD: OAuthAppAuthMethod = "client_secret_basic"
AGENT_PARAMS_MAX_BYTES = 4096


def validate_http_url(value: str | None) -> str | None:
    """Strip an endpoint URL and require an http(s) scheme with a host.

    Stored verbatim otherwise: the browser-facing and backend-facing hosts of a
    provider may differ (e.g. ``localhost`` vs ``host.docker.internal``).
    """
    if value is None:
        return None
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("must be an http(s) URL")
    return value


def validate_optional_http_url(value: str | None) -> str | None:
    """Like :func:`validate_http_url`, but an empty string means "not set"."""
    if value is None or not value.strip():
        return None
    return validate_http_url(value)


def normalize_scopes(value: str | None) -> str | None:
    """Collapse any whitespace run in a space-separated scope list."""
    if value is None:
        return None
    return " ".join(value.split())


def validate_agent_params(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """A JSON object of at most ``AGENT_PARAMS_MAX_BYTES`` serialized."""
    if value is None:
        return None
    serialized = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if len(serialized.encode("utf-8")) > AGENT_PARAMS_MAX_BYTES:
        raise ValueError(f"must serialize to at most {AGENT_PARAMS_MAX_BYTES} bytes")
    return value


def auth_method_rule_violation(
    auth_method: str, use_pkce: bool, has_client_secret: bool
) -> str | None:
    """Return why the auth method / secret / PKCE combination is invalid, or None.

    ``none`` is a public client: it must use PKCE and must not hold a secret.
    ``client_secret_post`` / ``client_secret_basic`` need a secret.
    """
    if auth_method == "none":
        if not use_pkce:
            return "token_endpoint_auth_method 'none' requires use_pkce"
        if has_client_secret:
            return "token_endpoint_auth_method 'none' must not have a client secret"
        return None
    if auth_method in AUTH_METHODS_REQUIRING_SECRET and not has_client_secret:
        return f"token_endpoint_auth_method '{auth_method}' requires a client secret"
    return None


class OAuthApp(SQLModel, table=True):
    __tablename__ = "oauth_app"
    __table_args__ = (
        sa.Index("uq_oauth_app_default_service_uri", "default_service_uri", unique=True),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str = Field(max_length=255, unique=True)
    description: str | None = Field(default=None, sa_type=sa.Text)
    authorization_endpoint: str = Field(sa_type=sa.Text)
    token_endpoint: str = Field(sa_type=sa.Text)
    revocation_endpoint: str | None = Field(default=None, sa_type=sa.Text)
    userinfo_endpoint: str | None = Field(default=None, sa_type=sa.Text)
    api_base_url: str | None = Field(default=None, sa_type=sa.Text)
    # The provider's issuer identifier, as reported by discovery.
    issuer: str | None = Field(default=None, sa_type=sa.Text)
    # Service URIs this app serves (the match rule in
    # ``services/credentials/oauth_app_match.py``). Defaults to
    # ``[issuer, api_base_url]`` on create; admin-owned afterwards.
    match_uris: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    # The id a credential slot names to pick this app (exact match, first
    # tier of the match rule), e.g. ``com.showheroes.do``. Derived from the
    # endpoints on create (``app.core.service_uri.derive_default_service_uri``)
    # unless the admin sets it; admin-owned afterwards. Unique.
    default_service_uri: str = Field(sa_type=sa.Text)
    client_id: str = Field(max_length=512)
    client_secret_encrypted: str | None = Field(default=None, sa_type=sa.Text)
    scopes: str = Field(
        default="", sa_type=sa.Text, sa_column_kwargs={"server_default": ""}
    )
    # "client_secret_post" | "client_secret_basic" | "none"; VARCHAR, no PG enum.
    token_endpoint_auth_method: str = Field(
        default=DEFAULT_AUTH_METHOD,
        max_length=32,
        sa_column_kwargs={"server_default": DEFAULT_AUTH_METHOD},
    )
    agent_params: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    use_pkce: bool = Field(default=True, sa_column_kwargs={"server_default": sa.true()})
    enabled: bool = Field(default=True, sa_column_kwargs={"server_default": sa.true()})
    created_by_id: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", ondelete="SET NULL"
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=sa.DateTime(timezone=True),
        sa_column_kwargs={"server_default": sa.func.now()},
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=sa.DateTime(timezone=True),
        sa_column_kwargs={"server_default": sa.func.now()},
    )


class OAuthAppCreate(SQLModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    api_base_url: str | None = None
    issuer: str | None = None
    # None or [] = the defaults (``[issuer, api_base_url]``).
    match_uris: list[str] | None = None
    # None or "" = derived from issuer / api_base_url / match_uris.
    default_service_uri: str | None = None
    client_id: str = Field(min_length=1, max_length=512)
    # Write-only. Empty string is treated as "no secret".
    client_secret: str | None = None
    scopes: str = ""
    token_endpoint_auth_method: OAuthAppAuthMethod = DEFAULT_AUTH_METHOD
    agent_params: dict[str, Any] = Field(default_factory=dict)
    use_pkce: bool = True
    enabled: bool = True

    @field_validator("name", "client_id")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("authorization_endpoint", "token_endpoint")
    @classmethod
    def _required_url(cls, value: str) -> str:
        return validate_http_url(value)  # type: ignore[return-value]

    @field_validator(
        "revocation_endpoint", "userinfo_endpoint", "api_base_url", "issuer"
    )
    @classmethod
    def _optional_url(cls, value: str | None) -> str | None:
        return validate_optional_http_url(value)

    @field_validator("match_uris")
    @classmethod
    def _match_uris(cls, value: list[str] | None) -> list[str] | None:
        return validate_match_uris(value)

    @field_validator("default_service_uri")
    @classmethod
    def _default_service_uri(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return validate_default_service_uri(value)

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, value: str) -> str:
        return normalize_scopes(value) or ""

    @field_validator("agent_params")
    @classmethod
    def _agent_params(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_agent_params(value)  # type: ignore[return-value]


class OAuthAppUpdate(SQLModel):
    """PATCH body: every field optional; omitted means unchanged.

    ``client_secret``: omitted or ``null`` = unchanged, ``""`` = clear, any
    other value = replace. The auth-method / secret / PKCE rule is checked on
    the merged row by the service. Non-nullable fields refuse an explicit null.

    ``match_uris``: omitted or ``null`` = unchanged, ``[]`` = reset to the
    defaults (``[issuer, api_base_url]`` of the merged row), a list = replace.

    ``default_service_uri``: omitted or ``null`` = unchanged, ``""`` = 422, a
    value = replace (and rewrite the app's credentials that held the old one).
    Never re-derived when the endpoints change.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    revocation_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    api_base_url: str | None = None
    issuer: str | None = None
    match_uris: list[str] | None = None
    default_service_uri: str | None = None
    client_id: str | None = Field(default=None, min_length=1, max_length=512)
    client_secret: str | None = None
    scopes: str | None = None
    token_endpoint_auth_method: OAuthAppAuthMethod | None = None
    agent_params: dict[str, Any] | None = None
    use_pkce: bool | None = None
    enabled: bool | None = None

    @field_validator(
        "name",
        "authorization_endpoint",
        "token_endpoint",
        "client_id",
        "scopes",
        "token_endpoint_auth_method",
        "agent_params",
        "use_pkce",
        "enabled",
        mode="before",
    )
    @classmethod
    def _not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("must not be null")
        return value

    @field_validator("name", "client_id")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("authorization_endpoint", "token_endpoint")
    @classmethod
    def _required_url(cls, value: str) -> str:
        return validate_http_url(value)  # type: ignore[return-value]

    @field_validator(
        "revocation_endpoint", "userinfo_endpoint", "api_base_url", "issuer"
    )
    @classmethod
    def _optional_url(cls, value: str | None) -> str | None:
        return validate_optional_http_url(value)

    @field_validator("match_uris")
    @classmethod
    def _match_uris(cls, value: list[str] | None) -> list[str] | None:
        return validate_match_uris(value)

    @field_validator("default_service_uri")
    @classmethod
    def _default_service_uri(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("must not be blank")
        return validate_default_service_uri(value)

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, value: str) -> str:
        return normalize_scopes(value) or ""

    @field_validator("agent_params")
    @classmethod
    def _agent_params(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_agent_params(value)  # type: ignore[return-value]


class OAuthAppAdminPublic(SQLModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    api_base_url: str | None = None
    issuer: str | None = None
    match_uris: list[str] = Field(default_factory=list)
    default_service_uri: str
    client_id: str
    has_client_secret: bool
    scopes: str
    token_endpoint_auth_method: str
    agent_params: dict[str, Any]
    use_pkce: bool
    enabled: bool
    created_by_id: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    # Number of credentials (any owner) pointing at this app.
    credential_count: int = 0
    # The redirect URI the admin registers at the provider
    # (settings.credentials_oauth_redirect_uri).
    redirect_uri: str


class OAuthAppsAdminPublic(SQLModel):
    data: list[OAuthAppAdminPublic]
    count: int
    # Same value as each app's ``redirect_uri``; present even with no apps so
    # the create wizard can show it before the first app exists.
    redirect_uri: str


class OAuthAppPublic(SQLModel):
    """What a signed-in user sees of an enabled app (credential picker)."""

    id: uuid.UUID
    name: str
    description: str | None = None
    api_base_url: str | None = None
    match_uris: list[str] = Field(default_factory=list)
    default_service_uri: str


class OAuthAppsPublic(SQLModel):
    data: list[OAuthAppPublic]
    count: int


class OAuthAppRef(SQLModel):
    """An OAuth app matched to a credential slot (addons directory, install)."""

    id: uuid.UUID
    name: str


class OAuthAppDiscoverRequest(SQLModel):
    issuer_url: str

    @field_validator("issuer_url")
    @classmethod
    def _issuer_url(cls, value: str) -> str:
        return validate_http_url(value)  # type: ignore[return-value]


class OAuthAppDiscoverResponse(SQLModel):
    issuer: str | None = None
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    scopes_supported: list[str] | None = None
    token_endpoint_auth_methods_supported: list[str] | None = None
    code_challenge_methods_supported: list[str] | None = None
