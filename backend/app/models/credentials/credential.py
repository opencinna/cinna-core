import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, List, Optional
from sqlmodel import Field, Relationship, SQLModel, Column, Text
from sqlalchemy import Index, ForeignKeyConstraint, text
from sqlalchemy.dialects.postgresql import JSON as PG_JSON

from app.models.users.user import User
from app.models.users.user_group import UserGroupRef
from app.models.credentials.link_models import AgentCredentialLink

if TYPE_CHECKING:
    pass  # For future imports if needed


# Credential types enum
class CredentialType(str, Enum):
    EMAIL_IMAP = "email_imap"
    EMAIL_SMTP = "email_smtp"
    ODOO = "odoo"
    GMAIL_OAUTH = "gmail_oauth"
    GMAIL_OAUTH_READONLY = "gmail_oauth_readonly"
    GDRIVE_OAUTH = "gdrive_oauth"
    GDRIVE_OAUTH_READONLY = "gdrive_oauth_readonly"
    GCALENDAR_OAUTH = "gcalendar_oauth"
    GCALENDAR_OAUTH_READONLY = "gcalendar_oauth_readonly"
    GMEET_OAUTH = "gmeet_oauth"
    GMEET_OAUTH_READONLY = "gmeet_oauth_readonly"
    GTASKS_OAUTH = "gtasks_oauth"
    GOOGLE_SERVICE_ACCOUNT = "google_service_account"
    API_TOKEN = "api_token"
    SSH_KEY = "ssh_key"
    AGENT_API = "agent_api"
    # A connection to a remote MCP server — either another platform agent's
    # agent-to-agent connector or an arbitrary external MCP server. Unlike every
    # other credential type, this is never written to credentials.json; it is
    # collected into a per-mode MCP-server manifest and injected directly into the
    # SDK runtime config (see collect_mcp_provider_manifest).
    MCP_PROVIDER = "mcp_provider"
    # A secret file (a certificate, a keystore, a config file) uploaded whole.
    # The content lives only in the encrypted blob; the env writes it to
    # credentials/files/<id>/<filename> and credentials.json carries metadata
    # and file_path, never the content (see FileCredentialData).
    FILE = "file"
    # A credential authorized against an admin-registered OAuth Application
    # (``oauth_app``). The app is referenced by the ``oauth_app_id`` column, never
    # by the encrypted blob, which holds only the per-user grant.
    OAUTH2_APP = "oauth2_app"


def normalize_service_uri(value: Any) -> Any:
    """Strip a ``service_uri`` (slot id); empty or whitespace-only becomes None.

    The column is free-form text: the slot matchers compare it by equality, so
    the only rule is that surrounding whitespace never counts and an empty
    value means "no slot".
    """
    if isinstance(value, str):
        return value.strip() or None
    return value


# Shared properties for credentials
class CredentialBase(SQLModel):
    name: str = Field(min_length=1, max_length=255)
    type: CredentialType
    notes: str | None = Field(default=None)
    allow_local_use: bool = Field(default=False)
    allow_sharing: bool = Field(default=False)  # Whether this credential can be shared with other users
    allow_template_sharing: bool = Field(default=False)  # Whether this credential can be shared as a template (non-private fields are copied as defaults; the installer must supply the private ones)
    # Owner consent for recipients to embed this credential as publisher-provided
    # in their own bundles/skills (agent_api connections only, see
    # credential_reuse_policy). Requires allow_sharing; turning sharing off clears it.
    allow_bundle_reuse: bool = Field(default=False)
    # Non-secret audience/slot id (I4). When set, the bundle publisher stamps
    # the same value on the linked spec credential AND every per-user token for
    # the same slot; their names and token values differ. Steers the install-time
    # auto-prefill matcher (top-precedence tier) without carrying any authority
    # itself — plaintext, never encrypted, never redacted. NULL = legacy behavior.
    service_uri: str | None = Field(default=None, sa_type=Text)
    # Per-mode applicability for MCP_PROVIDER credentials. These live on the
    # credential row (not inside the encrypted blob) so the per-mode MCP manifest
    # collector can filter cheaply without decrypting, and so they appear plainly
    # in the credential detail UI. Only meaningful for MCP_PROVIDER rows; ignored
    # for all other types. Default true so a freshly connected provider is active.
    mcp_mode_conversation: bool = Field(default=True)
    mcp_mode_building: bool = Field(default=True)
    # The consumer agent an *agent2agent* MCP_PROVIDER credential is bound to (the
    # pair's consumer side). Set ONLY by MCPProviderService.connect_to_agent for
    # auth_mode=="agent2agent" (and bound on first link for floating connections).
    # NULL for every other credential type and for external/manual mcp_provider
    # credentials. First-class column (not in the encrypted blob) so it is directly
    # queryable: drives one-per-pair enforcement (Fix 5), unlink-on-disconnect
    # detection (Fix 4), and consumer-agent display (Fix 2). The FK + index +
    # ON DELETE SET NULL live on the Credential table model below.
    mcp_consumer_agent_id: uuid.UUID | None = Field(default=None)
    # The auth mode of an MCP_PROVIDER credential, mirrored out of the encrypted
    # blob into a cheap, non-secret column: "agent2agent" for an auto-managed
    # platform agent-to-agent connection, or "none"/"fixed_token"/"oauth_dcr" for
    # a manually-managed external MCP server. NULL for every other credential type.
    # First-class column so the UI tab classifier can tell automatic (agent2agent)
    # from manual (external) without decrypting: only agent2agent rows are
    # "Automatic Credentials"; external ones are ordinary "My Credentials".
    mcp_auth_mode: str | None = Field(default=None)


# Type-specific credential data models (for validation)
class EmailImapData(SQLModel):
    host: str
    port: int
    login: str
    password: str
    is_ssl: bool = True


class EmailSmtpData(SQLModel):
    host: str
    port: int
    username: str
    password: str
    from_email: str
    use_tls: bool = True
    use_ssl: bool = False


class OdooData(SQLModel):
    url: str
    database_name: str
    login: str
    api_token: str


class GmailOAuthData(SQLModel):
    access_token: str
    refresh_token: str | None = None
    token_type: str = "Bearer"
    expires_at: int | None = None
    scope: str | None = None


class ApiTokenParam(SQLModel):
    key: str  # ^[a-z][a-z0-9_]{0,39}$, unique within the credential
    value: str = ""  # at most 4096 chars
    secret: bool = False


class ApiTokenData(SQLModel):
    """Reference shape of stored ``api_token`` data (not used for validation).

    Validation and derivation live in
    ``app.services.credentials.api_token_auth``.
    """

    api_token_type: str = "bearer"  # "bearer" | "custom" | "basic" | "query"
    api_token_template: str = "Authorization: Bearer {TOKEN}"  # custom only
    api_token: str
    basic_username: str | None = None  # basic only; "{param.<key>}" or a literal
    query_param_name: str | None = None  # query only; ^[A-Za-z0-9_.\-]{1,64}$
    params: list[ApiTokenParam] = []  # at most 20
    # Server-owned, written by slot prefill:
    # [{key, label, description?, required, secret, placeholder?}]
    declared_fields: list[dict] | None = None


class GoogleServiceAccountData(SQLModel):
    type: str  # must be "service_account"
    project_id: str
    private_key_id: str
    private_key: str
    client_email: str
    client_id: str | None = None
    auth_uri: str | None = None
    token_uri: str | None = None
    auth_provider_x509_cert_url: str | None = None
    client_x509_cert_url: str | None = None
    universe_domain: str | None = None


class SSHKeyCredentialData(SQLModel):
    """
    Normalised shape of an ssh_key credential's encrypted blob.

    Only `public_key`, `private_key`, `fingerprint`, and `key_type` are required.
    `passphrase` is optional (MVP: rejected on import — see error-handling docs).
    `host_aliases` is optional (defaults to all hosts via `*`).
    """
    public_key: str
    private_key: str
    fingerprint: str
    key_type: str  # "rsa" | "ed25519" | "ecdsa" | "dss"
    passphrase: str | None = None
    host_aliases: list[str] | None = None


class FileCredentialData(SQLModel):
    """
    Normalised shape of a ``file`` credential's encrypted blob (documentation only;
    ``credential_data`` stays a ``dict`` in the API models).

    ``filename`` is a basename (``^[A-Za-z0-9._-]{1,128}$``, not ``.``/``..``),
    ``content_base64`` is the canonical base64 of 1 byte to 1 MiB of content.
    ``size`` and ``sha256`` (hex) are computed by the server on every write that
    carries content and describe the stored bytes; client-sent values are dropped.
    """
    filename: str
    content_base64: str
    mime_type: str | None = None
    size: int | None = None
    sha256: str | None = None


class MCPProviderData(SQLModel):
    """
    Normalised shape of an ``mcp_provider`` credential's encrypted blob.

    Connects a consumer agent's SDK to a remote MCP server. Created by the
    "Connect MCP Provider" helper, never hand-edited. The whole blob is encrypted
    at rest; ``token`` / ``oauth_client_secret`` / ``oauth_refresh_token`` are the
    secrets and are never written to any container artifact other than the
    per-mode MCP manifest (and the backend-only OAuth secrets never leave the
    backend at all).

    OAuth/DCR fields are stored here in Phase 1–3 but the live DCR + refresh
    machinery that populates / rotates them is Phase 5.
    """
    # The MCP server URL the consumer's SDK connects to. For agent2agent this is
    # {MCP_SERVER_BASE_URL}/{connector_id}/mcp; for external it is user-entered.
    endpoint_url: str
    # "streamable-http" (default) or "sse".
    transport: str = "streamable-http"
    # "agent2agent" | "fixed_token" | "oauth_dcr" | "none".
    auth_mode: str = "agent2agent"
    # Display name / SDK server key seed.
    label: str | None = None
    # (agent2agent only) producer agent UUID — UI display + back-reference.
    target_agent_id: str | None = None
    # (agent2agent only) producer mcp_connector UUID.
    target_connector_id: str | None = None
    # Bearer token sent as ``Authorization: Bearer …``. For agent2agent this is
    # the producer's direct token; for fixed_token it's the user-entered token;
    # for oauth_dcr it's the current (refreshed) access token. None for "none".
    token: str | None = None
    # ── oauth_dcr only (Phase 5 populates these) ──────────────────────────────
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None  # backend-only, never whitelisted
    oauth_refresh_token: str | None = None  # backend-only, never whitelisted
    oauth_token_expires_at: int | None = None  # unix ts; drives pre-stream refresh
    oauth_authorization_server: str | None = None  # AS metadata base URL
    oauth_scope: str | None = None
    oauth_resource: str | None = None  # RFC 8707 resource param (the endpoint URL)


# Properties to receive on credential creation
class CredentialCreate(CredentialBase):
    # credential_data will contain the type-specific data (EmailImapData, OdooData, or GmailOAuthData)
    # Optional to allow creating credentials with just name and type, then filling details later
    credential_data: dict | None = None
    user_workspace_id: uuid.UUID | None = None
    template_private_fields: list[str] | None = None


# Properties to receive on credential update
class CredentialUpdate(SQLModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    notes: str | None = None
    credential_data: dict | None = None
    allow_local_use: bool | None = None
    allow_sharing: bool | None = None  # Update sharing permission
    allow_template_sharing: bool | None = None  # Toggle template-sharing
    allow_bundle_reuse: bool | None = None  # Owner-only; requires allow_sharing and a re-usable type
    template_private_fields: list[str] | None = None  # Fields the installer must supply when installing a bundle that uses this credential as a template
    service_uri: str | None = None  # Editable non-secret audience/slot id (I4)
    # Per-mode toggles for MCP_PROVIDER credentials (ignored for other types).
    mcp_mode_conversation: bool | None = None
    mcp_mode_building: bool | None = None


# Database model
class Credential(CredentialBase, table=True):
    __table_args__ = (
        # Partial indexes for efficient querying
        Index(
            "ix_credential_allow_sharing",
            "allow_sharing",
            postgresql_where=text("allow_sharing = true"),
        ),
        Index(
            "ix_credential_placeholder",
            "is_placeholder",
            postgresql_where=text("is_placeholder = true"),
        ),
        # Partial index for the service_uri matcher tier — the vast majority of
        # rows have NULL service_uri, so a partial index stays small.
        Index(
            "ix_credential_service_uri",
            "service_uri",
            postgresql_where=text("service_uri IS NOT NULL"),
        ),
        # Named foreign key for placeholder_source_id
        ForeignKeyConstraint(
            ["placeholder_source_id"],
            ["credential.id"],
            name="fk_credential_placeholder_source",
            ondelete="SET NULL",
        ),
        # Agent2agent MCP consumer-pair binding. SET NULL (not CASCADE): deleting
        # the consumer agent should not silently delete the credential mid-flight;
        # the AgentCredentialLink already cascades and the now-NULL row is a
        # harmless orphan the owner can delete (Fix 4/5 cleanup paths handle the
        # active cases). Indexed for the one-per-pair / unlink-detection queries.
        ForeignKeyConstraint(
            ["mcp_consumer_agent_id"],
            ["agent.id"],
            name="fk_credential_mcp_consumer_agent_id",
            ondelete="SET NULL",
        ),
        Index(
            "ix_credential_mcp_consumer_agent_id",
            "mcp_consumer_agent_id",
        ),
        # oauth2_app credentials only. RESTRICT: an app still referenced by a
        # credential cannot be deleted (the service answers 409 oauth_app_in_use
        # first; the constraint is the backstop). Indexed for that count and
        # for the refresh sweep / resync lookups.
        ForeignKeyConstraint(
            ["oauth_app_id"],
            ["oauth_app.id"],
            name="fk_credential_oauth_app_id",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_credential_oauth_app_id",
            "oauth_app_id",
        ),
    )

    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # Store encrypted credential data as text
    encrypted_data: str = Field(sa_column=Column(Text, nullable=False))
    owner_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="CASCADE"
    )
    user_workspace_id: uuid.UUID | None = Field(
        default=None, foreign_key="user_workspace.id", ondelete="SET NULL"
    )

    # Names of credential_data fields that are private when this credential is
    # shared as a template. Stored as a JSON array of strings (empty means
    # "no fields are private", which is rare — a template that copies every
    # field is functionally a full share).
    template_private_fields: list[str] = Field(
        default_factory=list,
        sa_column=Column(PG_JSON, nullable=False, server_default="[]"),
    )

    # Placeholder fields (for clones when original credential is not shareable)
    is_placeholder: bool = Field(default=False)
    placeholder_source_id: uuid.UUID | None = Field(default=None)  # FK in __table_args__

    # The OAuth Application of an oauth2_app credential (NULL for every other
    # type and for template/bundle placeholders). The single source of truth:
    # the API accepts it inside credential_data, the service moves it here.
    oauth_app_id: uuid.UUID | None = Field(default=None)  # FK in __table_args__

    owner: User | None = Relationship(back_populates="credentials")
    agents: List["app.models.agents.agent.Agent"] = Relationship(
        back_populates="credentials", link_model=AgentCredentialLink
    )

    # Relationship to source (for placeholders)
    placeholder_source: Optional["Credential"] = Relationship(
        sa_relationship_kwargs={"remote_side": "Credential.id"}
    )


# Properties to return via API (without sensitive data)
class CredentialPublic(CredentialBase):
    id: uuid.UUID
    owner_id: uuid.UUID
    user_workspace_id: uuid.UUID | None
    share_count: int = 0  # Number of users this credential is shared with
    # Number of user groups this credential is shared with (owner rows only).
    group_share_count: int = 0
    is_shared: bool = False  # True if this credential is shared with the user (not owned)
    owner_email: str | None = None  # Email of the owner (only set for shared credentials)
    template_private_fields: list[str] = []
    # Placeholder fields for clones
    is_placeholder: bool = False
    placeholder_source_id: uuid.UUID | None = None
    status: str | None = None  # "complete" | "incomplete" for UI (computed field)
    # Tab discriminator computed via CredentialsService.classify_credential_category.
    # "mine" | "automatic" | "bundle". For owned rows this is "mine" or "automatic".
    category: str = "mine"
    # Count of agents linked to this credential via AgentCredentialLink.
    agent_usage_count: int = 0
    # True if the credential is used in ≥1 of the owner's bundles.
    used_in_bundle: bool = False
    # Issued agent_api key rows only: the key's AgentApiKeyStatus value
    # ("active", "revoked_by_issuer", ...). None for every other credential.
    agent_api_key_status: str | None = None
    # Agent API connection rows only: the owner-chosen scopes every call
    # through the connection holds. None for anything that is not a connection.
    agent_api_connection_scopes: list[str] | None = None
    # Shared rows only (set by the account CLI listing; the web routes keep
    # the defaults): the caller's access level, the direct share's source
    # ("direct", "bundle_install", ...; None for a group-only share) and the
    # groups through which the caller holds the credential.
    access_level: str | None = None
    share_source: str | None = None
    via_groups: list[UserGroupRef] = []
    # The owner allows re-use inside bundles and the credential qualifies.
    allow_bundle_reuse_effective: bool = False
    # oauth2_app rows only: the OAuth Application the credential authorizes
    # against. Not on CredentialBase so CredentialCreate gains no top-level field.
    oauth_app_id: uuid.UUID | None = None
    # OAuth types only (Google and oauth2_app, placeholders included): authorization
    # state from oauth_status(); None for every other type. Never token data.
    oauth_status: str | None = None


# Properties to return via API with decrypted data
class CredentialWithData(CredentialPublic):
    credential_data: dict


class CredentialsPublic(SQLModel):
    data: list[CredentialPublic]
    count: int


class CredentialBundleUsage(SQLModel):
    """One bundle that uses this credential.

    ``publisher_install_id`` is the publisher install's ``Agent.id`` —
    the frontend uses it to deep-link into the agent's Bundle tab where
    bundle settings live (the platform doesn't expose a standalone
    ``/bundles/{uuid}`` route).

    ``provided_by`` is the resolved provisioning mode for this credential
    in the bundle (``"user"`` | ``"publisher"`` | ``"template"``),
    computed via ``PublishService.resolve_provided_by``. The frontend
    uses it to split usages between the Sharing and Share-as-Template
    cards.
    """
    bundle_uuid: uuid.UUID
    bundle_id: str
    display_name: str
    publisher_install_id: uuid.UUID | None = None
    provided_by: str  # "user" | "publisher" | "template"
    # The bundle's publisher. Differs from the credential owner when a
    # recipient re-uses a shared connection in their own bundle.
    publisher_user_id: uuid.UUID | None = None
    publisher_display: str | None = None


class CredentialBundleUsages(SQLModel):
    data: list[CredentialBundleUsage]
    count: int


class CredentialSkillUsage(SQLModel):
    """One catalog skill package whose revisions provide this credential.

    ``revision_numbers`` lists the package revisions that freeze the
    credential as ``provided_by="publisher"``.
    """

    package_uuid: uuid.UUID
    package_id: str
    display_name: str
    revision_numbers: list[int] = []
    # The package's publisher (may be a re-sharer, not the owner).
    publisher_user_id: uuid.UUID | None = None
    publisher_display: str | None = None


class CredentialAffectedAgent(SQLModel):
    """An agent owned by the requester that links the credential."""

    id: uuid.UUID
    name: str
    ui_color_preset: str | None = None


class CredentialDeletionImpact(SQLModel):
    """Blast-radius classification for deleting a credential.

    ``tier`` grades the deletion impact:

    - ``0`` (self-only): the credential is only used by the requester's own
      agents; no direct shares, no publisher-provided (PBP) usage in a
      published bundle. Deletion is allowed.
    - ``1`` (direct shares): direct ``CredentialShare`` rows exist but the
      credential is not PBP in any published bundle. Deletion is allowed with
      a warning (recipients lose access immediately).
    - ``2`` (PBP in a published bundle, or in a published catalog skill, with
      ≥1 active foreign install, cloud or local): deleting breaks other
      users' installs.
      Blocked by default (HTTP 409); the owner may force the deletion via
      ``force=true``.

    ``bundle_usages`` is every bundle whose publisher install links this
    credential, in any provisioning mode (``publisher``/``template``/``user``).
    It is shown informationally so the UI can always tell the user the
    credential is part of a bundle, regardless of tier.

    ``bundle_pbp_usages`` is the PBP subset (``provided_by == "publisher"``)
    that drives the Tier-2 block and lets the UI deep-link to each affected
    bundle. ``active_install_count`` is the number of foreign installs
    (non-publisher) that link the credential.

    ``skill_pbp_usages`` is every catalog skill package of the requester whose
    revisions freeze this credential as ``provided_by="publisher"``.
    ``active_skill_install_count`` is the number of distinct foreign agents
    that link the credential and carry a catalog install of one of those
    **packages** — any revision of it, since upgrading away from the providing
    revision leaves the share and the link in place. Both together drive the
    skill half of Tier 2.
    """

    tier: int
    affected_own_agents: list[CredentialAffectedAgent] = []
    direct_share_count: int = 0
    # Group shares (``credential_group_share``) and the distinct active members
    # they reach. Group shares alone are enough for Tier 1.
    group_share_count: int = 0
    group_member_count: int = 0
    bundle_usages: list[CredentialBundleUsage] = []
    bundle_pbp_usages: list[CredentialBundleUsage] = []
    active_install_count: int = 0
    skill_pbp_usages: list[CredentialSkillUsage] = []
    active_skill_install_count: int = 0
    #: Shares provision-local made for people who installed one of the
    #: owner's skills on Cinna Desktop (``source="skill_local_install"``).
    local_install_share_count: int = 0
    #: Distinct people (not the owner) holding such a share and a recorded
    #: local install of a package in ``local_install_skill_usages``.
    active_local_skill_install_count: int = 0
    #: The subset of ``skill_pbp_usages`` someone installed locally with the
    #: credential shared to them.
    local_install_skill_usages: list[CredentialSkillUsage] = []


class AgentCredentialAccessTokenRequest(SQLModel):
    """Body of the agent-env on-demand access-token endpoint.

    ``min_ttl``: the caller needs the token valid for at least this many
    seconds; clamped server-side to ``[0, OAUTH_ON_DEMAND_MAX_MIN_TTL_SECONDS]``.
    ``known_expires_at``: expiry of the token the calling environment already
    holds. When the returned token's expiry differs (or this is omitted), the
    platform pushes the credential to the agent's running environments before
    responding.
    """

    min_ttl: int = 300
    known_expires_at: int | None = None


class AgentCredentialAccessTokenResponse(SQLModel):
    """A currently valid OAuth access token for a credential linked to the agent.

    Never carries the refresh token or refresh bookkeeping.
    """

    access_token: str
    token_type: str
    expires_at: int
    refreshed: bool
