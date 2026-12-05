"""API schemas for delivering credentials to authenticated Desktop devices.

These are response/request shapes only (no tables). The per-item ``entry`` is
the cloud-shaped credentials.json entry produced by
``CredentialsService.prepare_credentials_for_environment``; it stays a free
dict because its ``credential_data`` differs per credential type and is
already filtered through ``AGENT_ENV_ALLOWED_FIELDS``.
"""

import uuid
from typing import Any, Literal

from pydantic import field_validator
from sqlmodel import Field, SQLModel

from app.models.credentials.credential import CredentialType, normalize_service_uri

DesktopCredentialRelation = Literal["owned", "shared"]
# ``app_disabled``: an ``oauth2_app`` credential whose OAuth Application an
# administrator disabled (checked before the other states).
DesktopOAuthStatus = Literal[
    "pending_authorization", "ready", "reauth_required", "app_disabled"
]

# Why a requested credential was not delivered. Per item, never batch-fatal.
DesktopCredentialRefusalReason = Literal[
    "not_found",
    "no_access",
    "not_local_category",
    "local_use_not_allowed",
    "unsupported_type",
    # Google OAuth types: not authorized yet (no token stored) /
    # Google rejected the grant, the owner must re-authorize /
    # expired token that could not be refreshed right now (transient).
    "pending_authorization",
    "reauthorization_required",
    "token_unavailable",
    # ``oauth2_app``: its OAuth Application is disabled by an administrator.
    "oauth_app_disabled",
    # Issued agent_api keys (only with ``include=agent_api_keys``). Each carries
    # the detailed ``key_status``.
    "key_revoked",  # revoked_by_issuer | producer_removed | issuer_removed
    "key_expired",  # expired
    "key_paused",  # api_disabled | external_access_paused (recovers by itself)
]


class DesktopAgentApiKeyFacts(SQLModel):
    """Non-secret facts of an issued agent_api key (D16). Null for non-keys.

    URLs are the PUBLIC origin (``settings.backend_base_url``), recomputed on
    every read. ``producer_agent_id`` / ``base_url`` / ``spec_url`` are null once
    the producer is removed; ``issuer_email`` once the issuer is removed.
    """

    producer_agent_id: uuid.UUID | None = None
    producer_name: str | None = None
    issuer_email: str | None = None
    base_url: str | None = None
    spec_url: str | None = None
    # ISO-8601 UTC, or null (never expires).
    expires_at: str | None = None


class DesktopFileFacts(SQLModel):
    """Non-secret facts of a ``file`` credential's stored content (never the content)."""

    filename: str
    # Decoded byte length and hex SHA-256, as computed by Core when stored.
    size: int
    sha256: str


class DesktopCredentialListItem(SQLModel):
    """Metadata of one credential the caller could attach locally. No secrets."""

    id: uuid.UUID
    name: str
    type: CredentialType
    notes: str | None = None
    service_uri: str | None = None
    status: str
    is_placeholder: bool
    relation: DesktopCredentialRelation
    # The caller's credentials-page category. Only "mine" is ever listed,
    # plus "automatic" for a share ``provision-local`` created for a skill
    # installed on a Desktop (``CredentialShare.source="skill_local_install"``).
    category: str
    owner_email: str | None = None
    local_use_allowed: bool
    revision: str
    # For an issued key: the key's expiry (ISO-8601 UTC) or null.
    expires_at: int | float | str | None = None
    user_workspace_id: uuid.UUID | None = None
    # Issued agent_api keys only (AgentApiKeyStatus value); null otherwise.
    # Unknown future values: treat as unavailable.
    key_status: str | None = None
    agent_api: DesktopAgentApiKeyFacts | None = None
    # OAuth types (Google and ``oauth2_app``) only; null otherwise. Derived
    # from the payload (and, for ``oauth2_app``, the app's enabled flag).
    oauth_status: DesktopOAuthStatus | None = None
    # The account the credential was authorized for. Null for non-OAuth
    # types, before authorization, and when ``local_use_allowed`` is false.
    granted_user_email: str | None = None
    # The granted account's display name; same nullability as the email.
    granted_user_name: str | None = None
    # ``oauth2_app`` only; null for every other type. ``oauth_app_id`` is null
    # while the record has no application (placeholder, CLI draft): Desktop
    # then sends one to the re-authorize call. ``oauth_app_name`` is null with it.
    oauth_app_id: uuid.UUID | None = None
    oauth_app_name: str | None = None
    # ``file`` credentials only: the stored file's {filename, size, sha256}. Null
    # for other types, an empty draft, and when ``local_use_allowed`` is false.
    file_facts: DesktopFileFacts | None = None


class DesktopCredentialList(SQLModel):
    items: list[DesktopCredentialListItem]


class DesktopCredentialMaterializeRequest(SQLModel):
    credential_ids: list[uuid.UUID] = Field(max_length=50)
    include_current_user: bool = False


class DesktopCredentialRefusal(SQLModel):
    id: uuid.UUID
    reason: DesktopCredentialRefusalReason
    # Set on every refusal of an issued key that was otherwise deliverable.
    key_status: str | None = None


class DesktopMaterializedCredential(SQLModel):
    id: uuid.UUID
    revision: str
    entry: dict[str, Any]
    service_account_file: dict[str, Any] | None = None
    # A ``file`` credential's content: ``{filename, content_base64}``; null for
    # every other type and for an empty draft. ``entry.credential_data`` carries
    # the metadata and Core's cloud ``file_path``.
    secret_file: dict[str, Any] | None = None
    # Always null: ssh_key credentials are never delivered to a device (the
    # private key never leaves Core). Kept so existing Desktop clients parse.
    ssh_key: None = None


class DesktopCredentialMaterializeResponse(SQLModel):
    items: list[DesktopMaterializedCredential]
    refused: list[DesktopCredentialRefusal]
    current_user: dict[str, Any] | None = None
    # Always null: issued keys bind identity to the key, connections are never
    # delivered to a device. Kept so existing Desktop clients parse.
    owner_identity: dict[str, Any] | None = None


class DesktopOAuthReauthorize(SQLModel):
    """Optional body of the re-authorize call: the OAuth Application to use
    for an ``oauth2_app`` credential that has none yet."""

    # A string so a malformed id reaches the service and answers the coded 422
    # ``oauth_app_not_found`` instead of a validation-error list.
    oauth_app_id: str | None = None


class DesktopOAuthCredentialCreate(SQLModel):
    """Create an OAuth credential (Google or ``oauth2_app``) from a Desktop
    client (then authorize it)."""

    type: CredentialType
    # The OAuth Application of an ``oauth2_app`` credential (required for that
    # type, ignored otherwise).
    oauth_app_id: uuid.UUID | None = None
    # Defaults to the type's display name ("Gmail", "Google Drive (read-only)",
    # ...) or, for ``oauth2_app``, the application's name.
    name: str | None = Field(default=None, min_length=1, max_length=255)
    # The slot the credential fills (``Credential.service_uri``). Absent, empty
    # or whitespace-only means none. A pending record is reused only when its
    # service_uri equals this one (null matches only null).
    service_uri: str | None = None

    @field_validator("service_uri", mode="before")
    @classmethod
    def _normalize_service_uri(cls, value: Any) -> Any:
        return normalize_service_uri(value)

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: Any) -> Any:
        # Whitespace-only (or empty) falls back to the type's default name.
        if isinstance(value, str):
            return value.strip() or None
        return value


class DesktopOAuthAuthorizeResponse(SQLModel):
    """Where to send the user's browser to authorize a credential."""

    credential_id: uuid.UUID
    authorization_url: str
    # Epoch seconds when the authorization state expires (the poll window).
    expires_at: int
    # The record's service_uri after create/reuse (null when it has none).
    # Its presence tells the client the server honours ``service_uri``.
    service_uri: str | None = None
