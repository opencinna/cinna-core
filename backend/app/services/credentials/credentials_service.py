"""
Credentials Service - Business logic for credential operations.
"""
import uuid
import json
import copy
import base64
import binascii
import hashlib
import math
import logging
import re
from collections.abc import Collection
from urllib.parse import urlsplit, urlunsplit
from sqlmodel import Session, col, select
from sqlalchemy import func as func_sql
from app.core.config import settings
from app.core.security import encrypt_field, decrypt_field
from app.core.ssh_key_utils import (
    calculate_fingerprint,
    detect_key_type,
    generate_ed25519_key_pair,
    generate_rsa_key_pair,
    is_private_key_encrypted,
    validate_key_pair,
)
from app.models import Credential, Agent, AgentApiTokenKind, AgentEnvironment, AgentCredentialLink, CredentialCreate, CredentialUpdate, CredentialType, User
from app.models.credentials.oauth_app import OAuthApp
from app.services.credentials import api_token_auth
from app.services.plugins.plugin_mcp_credentials import (
    is_plugin_sign_in,
    plugin_sign_in_ids,
)
from app.models.improvement.agent_improvement_request import (
    CAPABILITY_TITLE_MAX_CHARS,
    CAPABILITY_TITLE_MIN_CHARS,
    MAX_COMMENT_CHARS,
)
from app.models.credentials.credential_share import (
    SHARE_SOURCE_SKILL_LOCAL_INSTALL,
    CredentialShare,
)

logger = logging.getLogger(__name__)

#: The platform route on every agent_api proxy that takes capability requests
#: (``agent_api_public.consumer_create_capability_request``).
AGENT_API_CAPABILITY_REQUESTS_PATH = "/_cinna/improvement-requests"

# Legal characters in an SSH `Host` pattern. Matches OpenSSH host pattern syntax
# (alnum, dot, hyphen, underscore, wildcards `*` / `?`, bracket groups). Rejects
# whitespace, newlines, and control chars — a defence-in-depth layer that
# prevents a malicious `host_aliases` value from injecting arbitrary SSH config
# directives into the generated `~/.ssh/config` (e.g., an alias containing a
# newline could add an `IdentityFile /etc/shadow` line).
_SSH_HOST_ALIAS_RE = re.compile(r"^[A-Za-z0-9_.\-*?\[\]]+$")


# ``file`` credentials (a secret file uploaded whole). D4: 1 MiB per file;
# D11: 10 MiB of decoded content per agent across its linked file credentials.
FILE_CREDENTIAL_MAX_BYTES = 1_048_576
FILE_CREDENTIALS_AGENT_TOTAL_MAX_BYTES = 10_485_760
# Longest strict base64 string whose decoded length can still be <= the cap;
# checked before decoding so an oversized upload is refused without a decode.
_FILE_CREDENTIAL_MAX_BASE64_CHARS = 4 * math.ceil(FILE_CREDENTIAL_MAX_BYTES / 3) + 4
_FILE_CREDENTIAL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# Keys a metadata-only edit (no ``content_base64``) may carry. ``size`` and
# ``sha256`` are tolerated because the edit form round-trips ``with-data``;
# their posted values are ignored, the stored ones always win (D1).
_FILE_CREDENTIAL_METADATA_KEYS = frozenset({"filename", "mime_type", "size", "sha256"})


class FileCredentialError(Exception):
    """A ``file`` credential payload was refused (D4).

    ``code`` is one of ``file_too_large``, ``invalid_filename``,
    ``invalid_file_content``, ``invalid_file_credential``; the routes answer
    422 with ``detail=<code>``. Never carries any of the content.
    """

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class FileCredentialsTotalError(ValueError):
    """Linking or replacing a ``file`` credential would take one or more agents
    over ``FILE_CREDENTIALS_AGENT_TOTAL_MAX_BYTES`` (D11).

    A ``ValueError`` whose ``str`` is the user-facing message, so a route that
    only catches ``ValueError`` still refuses with the message. The routes
    answer 400 with ``detail={"code": code, "message": message}``.
    """

    code = "file_credentials_total_too_large"

    def __init__(self, message: str, over_agent_ids: list[uuid.UUID]) -> None:
        self.message = message
        self.over_agent_ids = over_agent_ids
        super().__init__(message)


class CredentialInUseError(Exception):
    """Raised when a credential cannot be deleted because doing so would
    break other users' bundle installs (Tier 2 deletion impact).

    The route maps this to HTTP 409 and serialises ``impact`` into the
    response ``detail`` so the frontend can render the affected bundles
    and install counts. The owner can override the block by passing
    ``force=True`` to :meth:`CredentialsService.delete_credential`.
    """

    def __init__(self, impact: "CredentialDeletionImpact") -> None:
        self.impact = impact
        super().__init__(
            "Credential is provided by the publisher in a published bundle "
            "with active installs and cannot be deleted without force."
        )


class CredentialsService:
    """
    Service for managing credentials and syncing them to agent environments.

    Responsibilities:
    - Prepare credentials data for agents (with decryption)
    - Redact sensitive fields for agent prompts
    - Format credentials for different environments
    """

    # Fields to redact in credentials (by credential type) - for README/prompt display
    SENSITIVE_FIELDS = {
        "email_imap": ["password"],
        "email_smtp": ["password"],
        "odoo": ["api_token"],
        "gmail_oauth": ["access_token", "refresh_token"],
        "gmail_oauth_readonly": ["access_token", "refresh_token"],
        "gdrive_oauth": ["access_token", "refresh_token"],
        "gdrive_oauth_readonly": ["access_token", "refresh_token"],
        "gcalendar_oauth": ["access_token", "refresh_token"],
        "gcalendar_oauth_readonly": ["access_token", "refresh_token"],
        "gmeet_oauth": ["access_token", "refresh_token"],
        "gmeet_oauth_readonly": ["access_token", "refresh_token"],
        "gtasks_oauth": ["access_token", "refresh_token"],
        "oauth2_app": ["access_token", "refresh_token"],
        # api_token: secret param values (params[k] for k in secret_param_keys)
        # are redacted too, in redact_credential_data.
        "api_token": ["http_header_value", "http_query_value"],
        "google_service_account": ["private_key", "private_key_id"],
        # ssh_key: belt-and-suspenders — these fields are already stripped by the
        # AGENT_ENV_ALLOWED_FIELDS whitelist below, but redaction protects us if a
        # future change accidentally leaks them into the README render.
        "ssh_key": ["private_key", "passphrase"],
        # agent_api: the proxy token is the secret; base_url/spec_url are safe to
        # show in clear (the consumer agent needs to know where to call).
        "agent_api": ["token"],
        # mcp_provider: the bearer token + backend-only OAuth secrets are redacted
        # in any README/prompt render. endpoint_url / label / auth_mode / transport
        # are shown in clear.
        "mcp_provider": ["token", "oauth_client_secret", "oauth_refresh_token"],
        # file: the content travels only in the sibling `secret_files` payload;
        # the whitelist already drops it, this guards the README render.
        "file": ["content_base64"],
    }

    # WHITELIST: Fields that ARE allowed to be exposed to agent environment
    # Security: Only explicitly listed fields are transferred. Any field not listed is excluded.
    # This prevents accidental exposure of new sensitive fields (refresh_token, client_secret, etc.)
    AGENT_ENV_ALLOWED_FIELDS = {
        # Non-OAuth credentials: Need all functional fields for agent to use them
        "email_imap": ["host", "port", "login", "password", "is_ssl"],
        "email_smtp": ["host", "port", "username", "password", "from_email", "use_tls", "use_ssl"],
        "odoo": ["url", "database_name", "login", "api_token"],
        # service_uri is a non-secret audience/slot identifier (a Credential column,
        # not a credential_data field). It is injected into the api_token data in
        # get_agent_credentials_with_data so scripts can read the slot id alongside
        # the ready-to-use header pair. Every entry, whatever its type, also
        # carries a TOP-LEVEL service_uri (and is_placeholder) outside
        # credential_data, which this whitelist never filters; this in-data copy
        # stays for scripts written against it. The rest is the derived payload
        # of api_token_auth.derive (declared_fields and the raw stored inputs
        # are never delivered).
        "api_token": [
            "http_header_name",
            "http_header_value",
            "http_query_name",
            "http_query_value",
            "auth_scheme",
            "service_uri",
            "params",
            "secret_param_keys",
        ],
        "google_service_account": ["file_path", "project_id", "client_email"],

        # OAuth credentials: Only expose access token and metadata
        # refresh_token and client_secret are NEVER included (backend handles token refresh)
        "gmail_oauth": [
            "access_token",      # Required for API calls
            "token_type",        # Usually "Bearer"
            "expires_at",        # Token expiration timestamp
            "scope",             # Granted scopes
            "granted_user_email", # User's email (for display/logging)
            "granted_user_name"   # User's name (for display/logging)
        ],
        "gmail_oauth_readonly": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gdrive_oauth": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gdrive_oauth_readonly": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gcalendar_oauth": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gcalendar_oauth_readonly": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gmeet_oauth": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gmeet_oauth_readonly": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        "gtasks_oauth": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name"
        ],
        # oauth2_app: tokens, scope and identity are copied at grant time (the
        # blob); api_base_url, agent_params and oauth_app_name are resolved
        # from the OAuth Application at materialization (never stored).
        "oauth2_app": [
            "access_token",
            "token_type",
            "expires_at",
            "scope",
            "granted_user_email",
            "granted_user_name",
            "api_base_url",
            "agent_params",
            "oauth_app_name",
            "identity",
        ],

        # ssh_key: Only public metadata reaches credentials.json. The private key
        # and passphrase travel on the sibling `ssh_keys` bundle (written directly
        # into ~/.ssh/ inside the container) and MUST NEVER be whitelisted here.
        "ssh_key": ["public_key", "fingerprint", "key_type", "host_aliases"],

        # agent_api: the consumer agent's scripts need base_url + token to call the
        # producer's proxy, plus spec_url to fetch the contract. producer_agent_id
        # and label are informational. The token is redacted in the README render
        # (SENSITIVE_FIELDS) but IS synced to credentials.json so scripts can use it.
        # improvement_requests_url is derived at env prep (never stored): the
        # platform route where the caller files capability requests.
        "agent_api": [
            "base_url",
            "spec_url",
            "token",
            "label",
            "producer_agent_id",
            "improvement_requests_url",
        ],
        # mcp_provider: NEVER written to credentials.json. An MCP provider is
        # materialised into the per-mode SDK MCP config via
        # collect_mcp_provider_manifest, not as a credential file. An empty
        # whitelist guarantees the credential (token + endpoint) never lands in
        # credentials.json or its README render.
        "mcp_provider": [],
        # file: metadata and the path the env wrote the file to. The content
        # (content_base64) travels only in the sibling `secret_files` payload,
        # written to credentials/files/<id>/<filename>, and MUST NEVER be
        # whitelisted here.
        "file": ["filename", "mime_type", "size", "sha256", "file_path"],
    }

    @staticmethod
    def decrypt_credential_data(session: Session, credential: Credential) -> dict:
        """Decrypt and return the credential's stored data as a dict."""
        decrypted_json = decrypt_field(credential.encrypted_data)
        return json.loads(decrypted_json)

    @staticmethod
    def get_agent_credentials_with_data(
        session: Session,
        agent_id: uuid.UUID
    ) -> list[dict]:
        """
        Get all credentials for an agent with decrypted data.

        Args:
            session: Database session
            agent_id: Agent ID

        Returns:
            List of credential dictionaries with decrypted data:
            [
                {
                    "id": "uuid",
                    "name": "Gmail Account",
                    "type": "gmail_oauth",
                    "notes": "Personal email",
                    "service_uri": "erp-public-api" | None,
                    "is_placeholder": False,
                    "credential_data": {...}  # Decrypted
                },
                ...
            ]

        ``service_uri`` (the slot a skill finds its credential by) and
        ``is_placeholder`` (linked but not filled in yet) are top-level,
        type-agnostic and non-secret. They sit outside ``credential_data`` on
        purpose, so the ``AGENT_ENV_ALLOWED_FIELDS`` whitelist and the
        ``SENSITIVE_FIELDS`` redaction — both of which act on
        ``credential_data`` only — can never drop or mask them.
        """
        # Get credentials for agent
        credentials = CredentialsService.get_agent_credentials(session=session, agent_id=agent_id)

        return [
            CredentialsService.credential_to_env_dict(
                cred,
                CredentialsService.decrypt_credential_data(session=session, credential=cred),
            )
            for cred in credentials
        ]

    @staticmethod
    def credential_to_env_dict(credential: Credential, credential_data: dict) -> dict:
        """Shape one credential + its decrypted data as an env-bound entry.

        The single source of the pre-whitelist entry shape consumed by
        ``prepare_credentials_for_environment`` — used by cloud env sync
        (``get_agent_credentials_with_data``) and by Desktop delivery alike.
        """
        # Process API Token credentials to generate HTTP header fields
        if credential.type.value == "api_token":
            credential_data = CredentialsService._process_api_token_credential(credential_data)
            # service_uri lives on the Credential row (a non-secret slot id), not
            # in credential_data. Surface it alongside the header pair so it syncs
            # to the agent env like any other whitelisted api_token field.
            if credential.service_uri:
                credential_data["service_uri"] = credential.service_uri

        return {
            "id": str(credential.id),
            "name": credential.name,
            "type": credential.type.value,
            "notes": credential.notes,
            "service_uri": credential.service_uri,
            "is_placeholder": bool(credential.is_placeholder),
            "credential_data": credential_data,
        }

    # Internal marker set on issued-key entries by _shape_agent_api_keys_for_env
    # so the README can describe them; stripped before anything is emitted.
    _ISSUED_KEY_MARKER = "_agent_api_issued_key"

    # Non-secret fields a token-less (unavailable) issued-key entry keeps.
    UNAVAILABLE_AGENT_API_KEY_FIELDS = ("base_url", "spec_url", "label", "producer_agent_id")

    @staticmethod
    def _shape_agent_api_keys_for_env(
        session: Session,
        credentials: list[dict],
        env_owner_id: uuid.UUID | None,
        for_desktop: bool,
    ) -> list[dict]:
        """Decide which ``agent_api`` credentials reach an env / device, and how.

        - **Connections** are kept only when bound to a ``kind="connection"``
          token whose producer still exists (``agent_id`` not NULL).
        - **Issued keys** are kept only when the credential's owner, the key's
          recipient and ``env_owner_id`` are the same person (a key is never
          written where someone else's agent runs). An active key ships as is; a
          non-active one ships **token-less** with ``unavailable_reason`` and
          ``key_status`` (plan D21) and only the non-secret
          ``UNAVAILABLE_AGENT_API_KEY_FIELDS``.
        - ``for_desktop``: key URLs are recomputed from the public origin
          (``AgentApiTokenService.build_base_url``, D18); with no producer left
          the stored URLs are kept.
        - Orphans (no bound token) are dropped.

        FAILS CLOSED: ``token`` is a whitelisted ``agent_api`` field, so if the
        lookup fails every ``agent_api`` credential is dropped.
        """
        agent_api_ids = [
            uuid.UUID(cred["id"])
            for cred in credentials
            if cred.get("type") == "agent_api" and cred.get("id")
        ]
        if not agent_api_ids:
            return credentials

        from app.models import AgentApiToken
        from app.services.agent_api.agent_api_key_status import (
            AgentApiKeyStatus,
            key_states_by_credential,
            unavailable_reason_for,
        )
        from app.services.agent_api.agent_api_token_service import (
            AgentApiTokenService,
        )

        try:
            token_rows = session.exec(
                select(
                    AgentApiToken.credential_id,
                    AgentApiToken.kind,
                    AgentApiToken.agent_id,
                ).where(AgentApiToken.credential_id.in_(agent_api_ids))
            ).all()
            owners = dict(
                session.exec(
                    select(Credential.id, Credential.owner_id).where(
                        Credential.id.in_(agent_api_ids)
                    )
                ).all()
            )
            key_states = key_states_by_credential(session, agent_api_ids)
        except Exception:
            logger.exception(
                "Failed to resolve agent_api tokens; dropping ALL agent_api "
                "credentials from this sync (fail closed — `token` is whitelisted)"
            )
            return [cred for cred in credentials if cred.get("type") != "agent_api"]

        live_connection_ids = {
            str(cred_id)
            for cred_id, kind, agent_id in token_rows
            if cred_id is not None
            and kind == AgentApiTokenKind.CONNECTION.value
            and agent_id is not None
        }

        shaped: list[dict] = []
        dropped = 0
        for cred in credentials:
            if cred.get("type") != "agent_api":
                shaped.append(cred)
                continue
            if cred.get("id") in live_connection_ids:
                shaped.append(cred)
                continue
            cred_uuid = uuid.UUID(cred["id"])
            state = key_states.get(cred_uuid)
            if (
                state is None
                or env_owner_id is None
                or owners.get(cred_uuid) != env_owner_id
                or state.token.subject_user_id != env_owner_id
            ):
                dropped += 1
                continue

            data = dict(cred.get("credential_data") or {})
            if for_desktop and state.token.agent_id is not None:
                data["base_url"] = AgentApiTokenService.build_base_url(
                    state.token.agent_id
                )
                data["spec_url"] = AgentApiTokenService.build_spec_url(
                    state.token.agent_id
                )
            entry = {**cred, CredentialsService._ISSUED_KEY_MARKER: True}
            if state.status != AgentApiKeyStatus.ACTIVE:
                data = {
                    field: data[field]
                    for field in CredentialsService.UNAVAILABLE_AGENT_API_KEY_FIELDS
                    if field in data
                }
                entry["unavailable_reason"] = unavailable_reason_for(state.status)
                entry["key_status"] = state.status.value
            entry["credential_data"] = data
            shaped.append(entry)

        if dropped:
            logger.info(
                "Excluding %d agent_api credential(s) from %s credential sync "
                "(orphaned, dead connection, or an issued key not owned by the "
                "env owner)",
                dropped,
                "desktop" if for_desktop else "env",
            )
        return shaped

    @staticmethod
    def _process_api_token_credential(credential_data: dict) -> dict:
        """
        Derive the env-bound payload of an ``api_token`` credential.

        A thin wrapper over ``api_token_auth.derive``: stored inputs
        (``api_token``, ``api_token_type``, ``api_token_template``,
        ``basic_username``, ``query_param_name``, ``params``) become
        ``http_header_name`` / ``http_header_value``, ``http_query_name`` /
        ``http_query_value``, ``auth_scheme``, ``params`` (``{key: value}``)
        and ``secret_param_keys``. Bearer and custom header pairs are
        unchanged from the pre-params derivation; ``service_uri`` is added by
        ``credential_to_env_dict``.
        """
        return api_token_auth.derive(credential_data)

    @staticmethod
    def validate_service_account_json(credential_data: dict) -> None:
        """
        Validate that credential_data is a valid Google Service Account JSON key.

        Args:
            credential_data: Dictionary from the parsed JSON key file

        Raises:
            ValueError: If validation fails
        """
        if not credential_data:
            raise ValueError("Service account JSON data is required")

        sa_type = credential_data.get("type")
        if sa_type != "service_account":
            raise ValueError(
                f"Invalid service account JSON: 'type' field must be 'service_account', "
                f"got '{sa_type}'"
            )

        required_fields = ["project_id", "private_key_id", "private_key", "client_email"]
        missing = [f for f in required_fields if not credential_data.get(f)]
        if missing:
            raise ValueError(
                f"Invalid service account JSON: missing required fields: {', '.join(missing)}"
            )

    # ------------------------------------------------------------------ #
    # SSH Key credential helpers                                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def process_ssh_key_credential_input(
        raw_data: dict,
        credential_name: str | None = None,
    ) -> dict:
        """
        Process an ssh_key credential's create/update payload into the normalized
        blob stored (Fernet-encrypted) in `Credential.encrypted_data`.

        Accepts two modes:
          - `mode=generate`: server generates the key pair. `key_type` defaults to
            `rsa` (4096-bit). `ed25519` also supported.
          - `mode=import`: client supplies `public_key` + `private_key`, plus
            optional `passphrase` and `host_aliases`.

        Args:
            raw_data: The `credential_data` dict from the API request.
            credential_name: Optional label used as the public key comment when
                generating.

        Returns:
            Normalized blob: {
                "public_key": str,
                "private_key": str,
                "passphrase": str | None,
                "fingerprint": str,
                "key_type": str,
                "host_aliases": list[str] | None,
            }

        Raises:
            ValueError: On malformed input. Message starts with the offending field
                name so the route can surface inline errors.
        """
        if not raw_data or not isinstance(raw_data, dict):
            raise ValueError("credential_data is required for ssh_key credentials")

        mode = raw_data.get("mode")
        if mode not in ("generate", "import"):
            raise ValueError(
                "credential_data.mode must be 'generate' or 'import' for ssh_key credentials"
            )

        host_aliases = raw_data.get("host_aliases") or None
        if host_aliases is not None:
            if not isinstance(host_aliases, list) or not all(
                isinstance(a, str) and a.strip() for a in host_aliases
            ):
                raise ValueError(
                    "credential_data.host_aliases must be a list of non-empty strings"
                )
            # Normalise — trim, validate against SSH-host-pattern regex (defence
            # in depth against ssh_config injection), and deduplicate while
            # preserving order.
            seen = set()
            deduped = []
            for alias in host_aliases:
                trimmed = alias.strip()
                if not trimmed:
                    continue
                if not _SSH_HOST_ALIAS_RE.match(trimmed):
                    raise ValueError(
                        f"Invalid host alias {trimmed!r}: only alphanumerics, "
                        "'.', '-', '_', and wildcards '*?[]' are allowed."
                    )
                if trimmed not in seen:
                    seen.add(trimmed)
                    deduped.append(trimmed)
            host_aliases = deduped or None

        if mode == "generate":
            return CredentialsService._generate_ssh_key_pair(
                key_type=(raw_data.get("key_type") or "rsa").lower(),
                name=credential_name or "cinna-agent-key",
                host_aliases=host_aliases,
            )

        return CredentialsService._import_ssh_key_pair(
            public_key=raw_data.get("public_key", ""),
            private_key=raw_data.get("private_key", ""),
            passphrase=raw_data.get("passphrase"),
            host_aliases=host_aliases,
        )

    @staticmethod
    def _generate_ssh_key_pair(
        key_type: str,
        name: str,
        host_aliases: list[str] | None,
    ) -> dict:
        """Generate a fresh SSH key pair and return the normalized credential blob."""
        if key_type == "ed25519":
            public_key, private_key = generate_ed25519_key_pair(name)
        elif key_type == "rsa":
            public_key, private_key = generate_rsa_key_pair(name)
        else:
            raise ValueError(
                "credential_data.key_type must be 'rsa' or 'ed25519' for generate mode"
            )

        fingerprint = calculate_fingerprint(public_key)
        return {
            "public_key": public_key,
            "private_key": private_key,
            "passphrase": None,
            "fingerprint": fingerprint,
            "key_type": detect_key_type(public_key),
            "host_aliases": host_aliases,
        }

    @staticmethod
    def _import_ssh_key_pair(
        public_key: str,
        private_key: str,
        passphrase: str | None,
        host_aliases: list[str] | None,
    ) -> dict:
        """Validate and normalise an imported SSH key pair."""
        public_key = (public_key or "").strip()
        private_key = (private_key or "").strip()

        if not public_key:
            raise ValueError("public_key is required when mode='import'")
        if not private_key:
            raise ValueError("private_key is required when mode='import'")

        # Structural validation (prefix + PEM markers). Raises ValueError with a
        # field-specific message that the route surfaces as 422 detail.
        validate_key_pair(public_key, private_key)

        # MVP: reject passphrase-encrypted private keys. Plan's Error Handling
        # table: "Encrypted private keys are not yet supported — please export
        # without passphrase or generate a new key."
        if passphrase or is_private_key_encrypted(private_key):
            raise ValueError(
                "Encrypted private keys are not yet supported — please export "
                "without passphrase or generate a new key."
            )

        fingerprint = calculate_fingerprint(public_key)
        return {
            "public_key": public_key,
            "private_key": private_key,
            "passphrase": None,  # MVP: never persist a passphrase
            "fingerprint": fingerprint,
            "key_type": detect_key_type(public_key),
            "host_aliases": host_aliases,
        }

    @staticmethod
    def prepare_ssh_key_update_data(
        session: Session,
        credential: Credential,
        raw_data: dict,
        credential_name: str | None,
    ) -> dict:
        """
        Normalise `credential_data` for an ssh_key credential update.

        Two update paths are supported:
          1. Key rotation / re-import — `mode` is present in `raw_data`; delegates
             to `process_ssh_key_credential_input` (same path used on create).
          2. Metadata-only update — `mode` absent; the only editable field is
             `host_aliases`. Other keys (e.g., `public_key`, `private_key`) are
             rejected with 422 so callers can't sneak in key material without
             the rotation flow.

        The existing blob is decrypted and merged with the allowed metadata
        updates so immutable fields (public_key, private_key, fingerprint,
        key_type) are preserved verbatim.

        Args:
            session: Database session (used only for decryption of the existing
                blob).
            credential: The Credential row being updated.
            raw_data: `credential_data` dict from the API request.
            credential_name: Name on the CredentialUpdate, or falls back to the
                existing credential's name when generating a fresh key.

        Returns:
            A dict ready to be Fernet-encrypted and stored.

        Raises:
            ValueError: On malformed input or disallowed fields. The route maps
                these to HTTP 422.
        """
        if "mode" in raw_data:
            return CredentialsService.process_ssh_key_credential_input(
                raw_data,
                credential_name=credential_name or credential.name,
            )

        allowed = {"host_aliases"}
        unknown = set(raw_data.keys()) - allowed
        if unknown:
            raise ValueError(
                "credential_data may only update host_aliases for ssh_key "
                f"credentials (got: {sorted(unknown)}). To rotate or re-import "
                "the key, include `mode='generate'` or `mode='import'`."
            )

        # Reuse the input processor's host_aliases validation + normalisation by
        # routing through a minimal stub. We cannot call
        # process_ssh_key_credential_input directly (it requires `mode`), so
        # inline the normalisation here — kept in lockstep with the create path.
        aliases = raw_data.get("host_aliases")
        normalised_aliases: list[str] | None = None
        if aliases is not None:
            if not isinstance(aliases, list) or not all(
                isinstance(a, str) and a.strip() for a in aliases
            ):
                raise ValueError(
                    "host_aliases must be a list of non-empty strings"
                )
            seen: set[str] = set()
            for alias in aliases:
                trimmed = alias.strip()
                if not trimmed:
                    continue
                if not _SSH_HOST_ALIAS_RE.match(trimmed):
                    raise ValueError(
                        f"Invalid host alias {trimmed!r}: only alphanumerics, "
                        "'.', '-', '_', and wildcards '*?[]' are allowed."
                    )
                if trimmed not in seen:
                    seen.add(trimmed)
                    normalised_aliases = normalised_aliases or []
                    normalised_aliases.append(trimmed)

        existing = CredentialsService.decrypt_credential_data(
            session=session, credential=credential
        )
        if "host_aliases" in raw_data:
            existing["host_aliases"] = normalised_aliases
        return existing

    @staticmethod
    def _process_ssh_key_for_env(credential_data: dict) -> dict:
        """
        Convert the full SSH key blob into the metadata that is safe to expose
        inside `credentials.json`.

        NEVER includes `private_key` or `passphrase` — those live only on the
        sibling `ssh_keys` bundle written directly into `~/.ssh/` by the agent env.
        """
        return {
            "public_key": credential_data.get("public_key", ""),
            "fingerprint": credential_data.get("fingerprint", ""),
            "key_type": credential_data.get("key_type", ""),
            "host_aliases": credential_data.get("host_aliases") or ["*"],
        }

    @staticmethod
    def _process_service_account_credential(credential_data: dict, credential_id: str) -> dict:
        """
        Process Google Service Account credential for agent environment.

        Converts the full SA JSON into a reference dict with file_path and metadata.
        The actual JSON file is written separately by the agent environment.

        Args:
            credential_data: Full service account JSON data
            credential_id: Credential UUID string

        Returns:
            Dict with file_path, project_id, and client_email
        """
        return {
            "file_path": f"credentials/{credential_id}.json",
            "project_id": credential_data.get("project_id", ""),
            "client_email": credential_data.get("client_email", ""),
        }

    @staticmethod
    def _process_file_credential_for_env(credential_data: dict, credential_id: str) -> dict:
        """The ``credentials.json`` shape of a ``file`` credential: metadata and
        ``file_path``, never the content (written separately from ``secret_files``)."""
        filename = credential_data.get("filename", "")
        return {
            "filename": filename,
            "mime_type": credential_data.get("mime_type"),
            "size": credential_data.get("size"),
            "sha256": credential_data.get("sha256"),
            "file_path": f"credentials/files/{credential_id}/{filename}",
        }

    @staticmethod
    def _rewrite_agent_api_urls_for_env(credential_data: dict) -> dict:
        """
        Rewrite agent_api proxy URLs to the container-reachable backend origin.

        The stored credential holds the PUBLIC proxy URL (built from
        ``FRONTEND_HOST`` by ``AgentApiTokenService.build_base_url``) so the UI
        can show a human-clickable address. But a consumer agent reads
        ``base_url`` from ``credentials.json`` and calls it from INSIDE its
        Docker container, where the public host (e.g. ``http://localhost:5173``
        in local dev, or the public domain in prod) is not the backend:
        ``localhost`` is the container itself, and the public domain may not be
        resolvable/routable from the agent network.

        The container reaches the backend on the internal Docker network at
        ``settings.AGENT_ENV_BACKEND_URL`` (the same value injected as
        ``BACKEND_URL`` into the env's ``.env``). This must be an ORIGIN
        (scheme://host[:port]); we swap only the scheme+host (netloc),
        preserving the ``/api/v1/agent-api/{id}[/openapi.json]`` path, so the
        rewrite is correct regardless of which public host minted the URL.

        If the setting is misconfigured (no host), we leave the stored URL
        untouched and warn rather than emit a broken ``:///...`` URL.
        """
        rewritten = copy.deepcopy(credential_data)
        internal = urlsplit(settings.AGENT_ENV_BACKEND_URL.rstrip("/"))
        if not internal.netloc:
            logger.warning(
                "AGENT_ENV_BACKEND_URL (%r) has no host; skipping agent_api URL rewrite",
                settings.AGENT_ENV_BACKEND_URL,
            )
            return rewritten
        for field in ("base_url", "spec_url"):
            value = rewritten.get(field)
            if not value:
                continue
            parts = urlsplit(value)
            rewritten[field] = urlunsplit(
                (internal.scheme, internal.netloc, parts.path, parts.query, parts.fragment)
            )
        return rewritten

    @staticmethod
    def agent_api_env_urls(
        credential_data: dict, *, rewrite_origin: bool, usable: bool
    ) -> dict:
        """``base_url``/``spec_url`` as the env sees them, plus the derived
        ``improvement_requests_url``.

        The single source of the agent_api URL shape an env receives: used by
        ``prepare_credentials_for_environment`` and by the account CLI's
        connections listing, so both report the same URLs.

        - ``rewrite_origin``: swap the origin for ``AGENT_ENV_BACKEND_URL``
          (cloud envs; a Desktop keeps the public origin).
        - ``usable``: only a usable entry gets ``improvement_requests_url``,
          derived after the rewrite so it carries the same origin.

        Returns a new dict; the input is never mutated.
        """
        if rewrite_origin and credential_data:
            data = CredentialsService._rewrite_agent_api_urls_for_env(credential_data)
        else:
            data = dict(credential_data)
        if usable and data.get("base_url"):
            data["improvement_requests_url"] = (
                str(data["base_url"]).rstrip("/") + AGENT_API_CAPABILITY_REQUESTS_PATH
            )
        return data

    @staticmethod
    def filter_credential_data_for_agent_env(credential_type: str, credential_data: dict) -> dict:
        """
        Filter credential data using WHITELIST approach before exposing to agent environment.

        Security: Only explicitly allowed fields are included. Any field not in the whitelist
        is excluded, preventing accidental exposure of sensitive data (refresh tokens,
        client secrets, etc.).

        Whitelist rationale:
        - OAuth credentials: Only access_token + metadata (no refresh_token or client_secret)
        - Non-OAuth credentials: Only functional fields needed by agent
        - Unknown credential types: Empty dict (fail-safe)

        Args:
            credential_type: Type of credential
            credential_data: Original credential data

        Returns:
            New dict containing ONLY whitelisted fields that exist in original data
        """
        # Get allowed fields for this credential type
        allowed_fields = CredentialsService.AGENT_ENV_ALLOWED_FIELDS.get(credential_type, [])

        if not allowed_fields:
            logger.warning(
                f"No allowed fields defined for credential type '{credential_type}'. "
                f"Credential will be empty in agent environment. "
                f"Add this type to AGENT_ENV_ALLOWED_FIELDS if it should be accessible."
            )
            return {}

        # Build new dict with ONLY whitelisted fields
        filtered = {}
        for field in allowed_fields:
            if field in credential_data:
                filtered[field] = credential_data[field]
                logger.debug(f"Including '{field}' in {credential_type} for agent env")
            else:
                logger.debug(f"Field '{field}' not found in {credential_type} data (expected for whitelist)")

        # Log any fields that were excluded
        excluded_fields = set(credential_data.keys()) - set(filtered.keys())
        if excluded_fields:
            logger.info(
                f"Excluded {len(excluded_fields)} field(s) from {credential_type} "
                f"before agent env sync: {sorted(excluded_fields)}"
            )

        return filtered

    @staticmethod
    def redact_credential_data(credential_type: str, credential_data: dict) -> dict:
        """
        Redact sensitive fields from credential data for use in agent prompts.

        Only redacts fields that have actual values. Empty/null fields are safe to show
        since they indicate missing data that the user needs to configure.

        Args:
            credential_type: Type of credential (email_imap, odoo, gmail_oauth)
            credential_data: Original credential data

        Returns:
            Redacted copy of credential data with sensitive fields replaced by "***REDACTED***"
            (only if they have actual values)
        """
        # Create a deep copy to avoid modifying original
        redacted = copy.deepcopy(credential_data)

        # Get sensitive fields for this credential type
        sensitive_fields = CredentialsService.SENSITIVE_FIELDS.get(credential_type, [])

        # Redact each sensitive field ONLY if it has a non-empty value
        for field in sensitive_fields:
            if field in redacted and redacted[field]:
                # Only redact if the field has an actual value (not empty string, not None)
                redacted[field] = "***REDACTED***"

        # api_token: secret param values are masked; non-secret params stay in
        # clear so the agent knows them.
        if credential_type == "api_token" and isinstance(redacted.get("params"), dict):
            secret_keys = redacted.get("secret_param_keys") or []
            for key in secret_keys:
                if redacted["params"].get(key):
                    redacted["params"][key] = "***REDACTED***"

        return redacted

    @staticmethod
    def _google_oauth_token_note_lines() -> list[str]:
        """README note for a Google OAuth credential block (how tokens stay fresh)."""
        return [
            "**Note**: The synced access token is checked before every agent turn, on "
            "environment start and about every 10 minutes while the environment runs, and "
            "refreshed whenever it is close to expiry. "
            "Get it through `credentials.access_token(...)`, which asks the platform for a "
            "fresh one when it has less than `min_ttl` seconds left; call it again before a "
            "long batch instead of reusing one token. If it raises `CredentialRefreshError` "
            "with code `reauthorization_required`, tell the user to re-authorize this "
            "credential in the platform.",
            "",
            "If `credentials.access_token` raises `AttributeError`, this environment was "
            "built before the helper existed and needs a rebuild; until then use the HTTP "
            "call in \"OAuth access tokens without Python\" below.",
        ]

    @staticmethod
    def _oauth_app_readme_lines(cred: dict, cred_name: str, cred_id: str) -> list[str]:
        """README usage block of an ``oauth2_app`` credential."""
        data = cred.get("credential_data") or {}
        provider = data.get("oauth_app_name") or "OAuth application"
        lines = [
            f"### OAuth Application Credential ({provider}): {cred_name}",
            f"**ID**: `{cred_id}`",
            "",
        ]
        if cred.get("unavailable_reason") == "oauth_app_disabled":
            lines.extend([
                "**Unavailable**: an administrator disabled this OAuth application, so "
                "no access token is synced and `credentials.access_token(...)` fails with "
                "`oauth_app_disabled`. Tell the user; it works again once the application "
                "is re-enabled.",
                "",
            ])
        lines.extend(CredentialsService._google_oauth_token_note_lines())
        lines.extend([
            "",
            "`identity` is the provider's userinfo for the account that granted access; "
            "`agent_params` are non-secret parameters set by the platform administrator "
            "(for example the database name); `api_base_url` is where the provider's API "
            "lives.",
            "",
            "```python",
            "import json",
            "import xmlrpc.client",
            "from core.cinna_api import credentials",
            "",
            "with open('credentials/credentials.json', 'r') as f:",
            "    creds = {c['id']: c['credential_data'] for c in json.load(f)}",
            "",
            f"cred_id = '{cred_id}'",
            "tok = credentials.access_token(cred_id, min_ttl=300)  # refreshes via the platform if needed",
            "c = creds[cred_id]",
            "",
            "# Example (an Odoo provider): XML-RPC with the access token as the password",
            "uid, db = int(c['identity']['sub']), c['agent_params']['db']",
            "xmlrpc.client.ServerProxy(f\"{c['api_base_url']}/xmlrpc/2/object\").execute_kw(",
            "    db, uid, tok, 'res.partner', 'search_read', [[]], {'fields': ['name'], 'limit': 5}",
            ")",
            "```",
            "",
        ])
        return lines

    @staticmethod
    def _google_oauth_http_fallback_lines() -> list[str]:
        """README section (once) with the raw HTTP access-token call for non-Python callers."""
        return [
            "### OAuth access tokens without Python",
            "",
            "Any process in the environment can fetch a valid access token for a linked "
            "OAuth credential (Google or an OAuth Application; replace `<id>` with the "
            "credential ID; the response "
            "JSON has `access_token`, `token_type`, `expires_at`, `refreshed`):",
            "",
            "```bash",
            'curl -s -X POST "$BACKEND_URL/api/v1/agent/credentials/<id>/access-token" \\',
            '  -H "Authorization: Bearer $AGENT_AUTH_TOKEN" \\',
            '  -H "X-Agent-Env-Id: $ENV_ID" \\',
            "  -H \"Content-Type: application/json\" \\",
            "  -d '{\"min_ttl\":300,\"known_expires_at\":<expires_at from credentials.json>}'",
            "```",
            "",
            "Send `known_expires_at` (the credential's `expires_at` from "
            "`credentials/credentials.json`): when the returned token matches it, the platform "
            "skips re-syncing the credentials file. Without it, every call re-syncs.",
            "",
            "Errors return `detail.code`: `credential_not_linked`, `not_refreshable`, "
            "`reauthorization_required`, `provider_error` (retry later), "
            "`refresh_in_progress` (HTTP 502 with `Retry-After: 1`; retry in a moment), "
            "`oauth_not_configured`, `oauth_app_disabled` (an administrator disabled the "
            "credential's OAuth application). HTTP 401/403 (no `detail.code`; the Python helper "
            "reports it as `unauthorized`) means the environment's platform token was "
            "rejected: restart or rebuild the environment. "
            "The `credentials.access_token(...)` Python helper needs an environment rebuild on "
            "older environments; this HTTP call works on any environment.",
            "",
        ]

    @staticmethod
    def _capability_requests_readme_lines(entry_ref: str) -> list[str]:
        """The "Capability requests" paragraph of an agent_api README entry.

        ``entry_ref`` is what ``agent_api_session`` takes for this entry: its
        slot (``service_uri``) or, for a connection without one, its id.
        """
        return [
            "**Capability requests.** When this API cannot do what the user "
            "needs, you can ask its owner to extend it. Draft the request, show "
            "the draft to the user and submit only after they confirm:",
            "",
            "```python",
            "from core.cinna_api import credentials",
            "",
            f"api = credentials.agent_api_session('{entry_ref}')",
            "api.file_capability_request(",
            "    'Short title', 'What you need and why',",
            "    proposed_endpoint={'method': 'GET', 'path': '/orders',",
            "        'params': [{'name': 'status', 'in': 'query', 'type': 'string', 'description': '...'}],",
            "        'response_fields': [{'name': 'total', 'type': 'number', 'description': '...'}]},",
            "    example_request='GET /orders?status=open',",
            "    example_response='{\"total\": 12}',",
            "    spec_version_seen='<the spec info.version>',",
            ")",
            "api.capability_requests()  # yours, with status and resolution_note",
            "```",
            "",
            "On an environment built before this helper the SDK call fails "
            "with `credential_missing`: rebuild the environment, or POST to "
            "`improvement_requests_url` as below.",
            "",
            "Raw HTTP: `POST` the same JSON body to the entry's "
            "`improvement_requests_url` with this entry's headers. Body keys: "
            f"`title` ({CAPABILITY_TITLE_MIN_CHARS}-{CAPABILITY_TITLE_MAX_CHARS} "
            f"chars), `need` (≤{MAX_COMMENT_CHARS}), and optional "
            "`proposed_endpoint` {`method`, `path`, `params`: "
            "[{`name`, `in`, `type`, `description`}], `response_fields`: "
            "[{`name`, `type`, `description`}]}, `example_request` and "
            "`example_response` (strings, not objects), `spec_version_seen`. "
            "Unknown keys are rejected (422). Once a request is `completed`, "
            "re-read the spec before using the new capability.",
            "",
        ]

    @staticmethod
    def _agent_api_unavailable_hint(reason: str) -> str:
        """What the user can do about an unavailable issued key (README)."""
        return {
            "key_revoked": (
                "The key was revoked or its producer / issuer is gone; ask the "
                "user to get a new key from the producer's owner."
            ),
            "key_expired": (
                "The key expired; ask the user to get a new key from the "
                "producer's owner."
            ),
            "key_paused": (
                "The producer's API is paused; it recovers by itself when the "
                "producer's owner turns it back on."
            ),
        }.get(reason, "")

    @staticmethod
    def generate_credentials_readme(
        credentials: list[dict], issued_key_ids: set[str] | None = None
    ) -> str:
        """
        Generate a README.md content for credentials with redacted sensitive data.

        ``issued_key_ids`` names the ``agent_api`` entries that are issued keys
        (Bearer only, identity bound to the key) rather than connections.

        This README will be included in the building agent prompt so the agent
        knows what credentials are available and how to use them, but doesn't
        see the actual sensitive values.

        Args:
            credentials: List of credentials with decrypted data

        Returns:
            Markdown content for credentials/README.md
        """
        if not credentials:
            return """# Credentials

No credentials are currently shared with this agent.

If you need credentials for integrations (email, APIs, databases), ask the user to share them with this agent.
"""

        # Build markdown content
        lines = [
            "# Credentials",
            "",
            "This agent has access to the following credentials for integrations and automation.",
            "",
            "## Important Security Rules",
            "",
            "1. **NEVER read credentials directly** from `credentials/credentials.json`",
            "2. **ALWAYS access credentials programmatically** in your scripts",
            "3. **NEVER log or output credential values** in messages or files",
            "4. **Use credentials ONLY** for their intended purpose",
            "",
            "## How to Access Credentials",
            "",
            "Read the credentials file in your Python scripts:",
            "",
            "```python",
            "import json",
            "from pathlib import Path",
            "",
            "# Load credentials",
            "credentials_file = Path('credentials/credentials.json')",
            "with open(credentials_file, 'r') as f:",
            "    all_credentials = json.load(f)",
            "",
            "# Find specific credential by ID (recommended, IDs never change)",
            "credential_id = '6a32aeb0-3a26-43eb-ab2b-d9df720be807'  # Use actual ID from list below",
            "for cred in all_credentials:",
            "    if cred['id'] == credential_id:",
            "        config = cred['credential_data']",
            "        # Use config fields based on credential type",
            "        break",
            "",
            "# Or find by type (if you only have one credential of this type)",
            "for cred in all_credentials:",
            "    if cred['type'] == 'email_imap':",
            "        config = cred['credential_data']",
            "        # Use config['host'], config['login'], etc.",
            "        break",
            "```",
            "",
            "## Available Credentials",
            "",
        ]

        # Build list of credentials with redacted data for display
        credentials_for_display = []
        for cred in credentials:
            # Redact sensitive data in credential_data
            redacted_credential_data = CredentialsService.redact_credential_data(
                cred["type"],
                cred["credential_data"]
            )

            # Build credential object matching JSON structure. Synthetic
            # entries (current_user, owner_identity_token) carry no slot keys,
            # so they are rendered without them rather than with invented ones.
            display_entry = {
                "id": cred["id"],
                "name": cred["name"],
                "type": cred["type"],
                "notes": cred["notes"],
            }
            if "service_uri" in cred:
                display_entry["service_uri"] = cred["service_uri"]
            if "is_placeholder" in cred:
                display_entry["is_placeholder"] = cred["is_placeholder"]
            if cred.get("unavailable_reason"):
                display_entry["unavailable_reason"] = cred["unavailable_reason"]
                display_entry["key_status"] = cred.get("key_status")
            display_entry["credential_data"] = redacted_credential_data
            credentials_for_display.append(display_entry)

        # Show the full structure as JSON array (matching credentials.json format)
        lines.append("The credentials file (`credentials/credentials.json`) contains:")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(credentials_for_display, indent=2))
        lines.append("```")
        lines.append("")
        lines.append("**Note**: Sensitive fields (passwords, tokens) are shown as `***REDACTED***` if they contain values.")
        lines.append("")
        lines.append("## Slots (service_uri)")
        lines.append("")
        lines.append(
            "A credential's `service_uri` is its **slot**: a non-secret id a skill "
            "uses to find the credential it needs, whatever its type."
        )
        lines.append("")
        lines.append(
            "Look a credential up by slot with "
            "`from core.cinna_api import credentials, CredentialMissing` and "
            "`credentials.require_slot(\"<slot>\")`, which raises "
            "`CredentialMissing` naming the slot and the fix."
        )
        lines.append("")
        # This README is written by the backend, so an environment whose core
        # predates the slot helpers receives it too. It cannot know which
        # container it lands in, so it says how to find out rather than
        # recommending a helper that may raise AttributeError.
        lines.append(
            "The slot helpers (`by_slot`, `require_slot`, `agent_api_session`) "
            "exist only in an environment built or rebuilt since they shipped; "
            "a restart does not add them. Check before writing a script "
            "against them: `python3 -c \"from core.cinna_api import credentials; "
            "print(hasattr(credentials, 'require_slot'))\"`. If it prints "
            "`False`, tell the user the environment needs a rebuild "
            "(`cinna agent rebuild-env <agent>` from the CLI), and until then "
            "read `credentials/credentials.json` directly: the entry whose "
            "`service_uri` equals the slot and whose `is_placeholder` is not "
            "`true`."
        )
        lines.append("")
        lines.append(
            "`is_placeholder: true` means the credential is linked to this agent "
            "but not filled in yet."
        )
        lines.append("")
        lines.append("---")
        lines.append("")

        # Current-user identity/details section (synthetic, not a real credential).
        # Emitted whenever the reserved `current_user` entry is present so the
        # agent knows who it is operating on behalf of. Carries no secrets.
        for cred in credentials:
            if cred.get("type") != "current_user":
                continue
            data = cred.get("credential_data", {}) or {}
            full_name = data.get("full_name")
            email = data.get("email")
            who = full_name or email or "the install owner"
            lines.append("## Current User")
            lines.append("")
            lines.append(
                f"This agent is operating on behalf of **{who}**"
                + (f" (`{email}`)" if email and email != who else "")
                + "."
            )
            lines.append("")
            lines.append(
                "The `current_user` entry's `credential_data` may contain these keys:"
            )
            lines.append("")
            lines.append("- `username` — the owner's username.")
            lines.append("- `full_name` — the owner's full name.")
            lines.append("- `email` — the owner's email address.")
            lines.append("- `email_confirmed` — whether the email is confirmed.")
            lines.append("- `custom_details` — owner-authored `{KEY: value}` map.")
            lines.append("- `timezone` — IANA timezone (e.g. `Europe/Berlin`).")
            lines.append("- `language` — communication language (e.g. `en`).")
            lines.append("- `locale` — BCP-47 formatting locale (e.g. `en-US`).")
            lines.append("- `conversation_style` — tone hint.")
            lines.append("")
            lines.append("Read these programmatically:")
            lines.append("")
            lines.append("```python")
            lines.append("creds = {c['id']: c['credential_data'] for c in all_credentials}")
            lines.append("me = creds['current_user']")
            lines.append("send_to = me['email']")
            lines.append("detail = me['custom_details'].get('SOME_KEY')")
            lines.append("```")
            lines.append("")
            lines.append("---")
            lines.append("")
            break

        # Owner-identity (L2) section (synthetic, NOT a real credential, NOT
        # redacted — the token is meant to be sent on the wire). Emitted whenever
        # the reserved `owner_identity` entry is present, i.e. when this env has an
        # agent_api connection. Self-describing so the agent just reads + sends it.
        for cred in credentials:
            if cred.get("type") != "owner_identity_token":
                continue
            data = cred.get("credential_data", {}) or {}
            header = data.get("header", "X-Cinna-Caller-Identity")
            lines.append("## Owner Identity (agent_api calls)")
            lines.append("")
            lines.append(
                "When you call an `agent_api` connection, send this auto-generated "
                f"identity token in the `{header}` header **in addition to** the "
                "`Authorization: Bearer` token from the paired `agent_api` "
                "credential. It lets the producer agent know which user is calling "
                "so it can apply per-user access. You never manage this token — the "
                "platform mints and refreshes it for you. This token is shown in "
                "full on purpose: it is yours to send on the wire, not a secret to "
                "hide — do not try to redact it."
            )
            lines.append("")
            lines.append("```python")
            lines.append("creds = {c['id']: c['credential_data'] for c in all_credentials}")
            lines.append("identity = creds['owner_identity']")
            lines.append("")
            lines.append("# Pair with the agent_api connection credential")
            lines.append("api = next(c['credential_data'] for c in all_credentials")
            lines.append("           if c['type'] == 'agent_api')")
            lines.append("headers = {")
            lines.append("    'Authorization': f\"Bearer {api['token']}\",")
            lines.append("    identity['header']: identity['token'],")
            lines.append("}")
            lines.append("response = requests.get(f\"{api['base_url']}/some/endpoint\", headers=headers)")
            lines.append("```")
            lines.append("")
            lines.append("---")
            lines.append("")
            break

        # Add usage examples for each credential type that has data
        has_examples = False
        for cred in credentials:
            cred_type = cred["type"]
            credential_data = cred["credential_data"]

            # The synthetic current_user / owner_identity_token entries have their
            # own prose sections above and are not real credential types — skip
            # the usage-example loop.
            if cred_type in ("current_user", "owner_identity_token"):
                continue

            # Skip usage examples for empty credentials
            if not credential_data or credential_data == {}:
                continue

            if not has_examples:
                lines.append("## Usage Examples")
                lines.append("")
                has_examples = True

            # Add type-specific usage hints (only for credentials with data)
            cred_name = cred["name"]
            cred_id = cred["id"]
            if cred_type == "email_imap":
                lines.append(f"### IMAP Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append("```python")
                lines.append("import json")
                lines.append("import imaplib")
                lines.append("")
                lines.append("# Load credentials")
                lines.append("with open('credentials/credentials.json', 'r') as f:")
                lines.append("    all_credentials = json.load(f)")
                lines.append("")
                lines.append(f"# Find credential by ID (recommended)")
                lines.append(f"credential_id = '{cred_id}'")
                lines.append("for cred in all_credentials:")
                lines.append("    if cred['id'] == credential_id:")
                lines.append("        config = cred['credential_data']")
                lines.append("        # Connect to IMAP server")
                lines.append("        if config.get('is_ssl', True):")
                lines.append("            mail = imaplib.IMAP4_SSL(config['host'], config['port'])")
                lines.append("        else:")
                lines.append("            mail = imaplib.IMAP4(config['host'], config['port'])")
                lines.append("        mail.login(config['login'], config['password'])")
                lines.append("        # ... use mail connection")
                lines.append("        mail.logout()")
                lines.append("        break")
                lines.append("```")
                lines.append("")
            elif cred_type == "odoo":
                lines.append(f"### Odoo Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append("```python")
                lines.append("import json")
                lines.append("import xmlrpc.client")
                lines.append("")
                lines.append("# Load credentials")
                lines.append("with open('credentials/credentials.json', 'r') as f:")
                lines.append("    all_credentials = json.load(f)")
                lines.append("")
                lines.append(f"# Find credential by ID (recommended)")
                lines.append(f"credential_id = '{cred_id}'")
                lines.append("for cred in all_credentials:")
                lines.append("    if cred['id'] == credential_id:")
                lines.append("        config = cred['credential_data']")
                lines.append("        # Connect to Odoo")
                lines.append("        common = xmlrpc.client.ServerProxy(f\"{config['url']}/xmlrpc/2/common\")")
                lines.append("        uid = common.authenticate(")
                lines.append("            config['database_name'],")
                lines.append("            config['login'],")
                lines.append("            config['api_token'],")
                lines.append("            {}")
                lines.append("        )")
                lines.append("        # ... use Odoo API")
                lines.append("        break")
                lines.append("```")
                lines.append("")
            elif cred_type in ["gmail_oauth", "gmail_oauth_readonly"]:
                readonly_suffix = " (Read-Only)" if "readonly" in cred_type else ""
                lines.append(f"### Gmail OAuth Credential{readonly_suffix}: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.extend(CredentialsService._google_oauth_token_note_lines())
                lines.append("")
                lines.append("```python")
                lines.append("from core.cinna_api import credentials")
                lines.append("from google.oauth2.credentials import Credentials")
                lines.append("from googleapiclient.discovery import build")
                lines.append("")
                lines.append("# Use Gmail API")
                lines.append(f"token = credentials.access_token('{cred_id}', min_ttl=300)  # refreshes via the platform if needed")
                lines.append("creds = Credentials(token=token)")
                lines.append("service = build('gmail', 'v1', credentials=creds)")
                lines.append("")
                lines.append("# Example: List messages")
                lines.append("results = service.users().messages().list(userId='me', maxResults=10).execute()")
                lines.append("messages = results.get('messages', [])")
                lines.append("")
                if "readonly" not in cred_type:
                    lines.append("# Example: Send an email")
                    lines.append("from email.mime.text import MIMEText")
                    lines.append("import base64")
                    lines.append("message = MIMEText('Email body')")
                    lines.append("message['to'] = 'recipient@example.com'")
                    lines.append("message['subject'] = 'Subject'")
                    lines.append("raw = base64.urlsafe_b64encode(message.as_bytes()).decode()")
                    lines.append("service.users().messages().send(")
                    lines.append("    userId='me', body={'raw': raw}")
                    lines.append(").execute()")
                    lines.append("")
                lines.append("```")
                lines.append("")
            elif cred_type in ["gdrive_oauth", "gdrive_oauth_readonly"]:
                readonly_suffix = " (Read-Only)" if "readonly" in cred_type else ""
                lines.append(f"### Google Drive OAuth Credential{readonly_suffix}: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.extend(CredentialsService._google_oauth_token_note_lines())
                lines.append("")
                lines.append("```python")
                lines.append("from core.cinna_api import credentials")
                lines.append("from google.oauth2.credentials import Credentials")
                lines.append("from googleapiclient.discovery import build")
                lines.append("from googleapiclient.http import MediaFileUpload")
                lines.append("")
                lines.append("# Use Google Drive API")
                lines.append(f"token = credentials.access_token('{cred_id}', min_ttl=300)  # refreshes via the platform if needed")
                lines.append("creds = Credentials(token=token)")
                lines.append("service = build('drive', 'v3', credentials=creds)")
                lines.append("")
                lines.append("# Example: List files")
                lines.append("results = service.files().list(")
                lines.append("    pageSize=10,")
                lines.append("    fields='files(id, name, mimeType)'")
                lines.append(").execute()")
                lines.append("files = results.get('files', [])")
                lines.append("")
                lines.append("# Example: Download a file")
                lines.append("file_id = 'file_id_here'")
                lines.append("request = service.files().get_media(fileId=file_id)")
                lines.append("with open('downloaded_file.txt', 'wb') as f:")
                lines.append("    f.write(request.execute())")
                lines.append("")
                if "readonly" not in cred_type:
                    lines.append("# Example: Upload a file")
                    lines.append("file_metadata = {'name': 'uploaded_file.txt'}")
                    lines.append("media = MediaFileUpload('local_file.txt', mimetype='text/plain')")
                    lines.append("file = service.files().create(")
                    lines.append("    body=file_metadata,")
                    lines.append("    media_body=media,")
                    lines.append("    fields='id'")
                    lines.append(").execute()")
                    lines.append("")
                lines.append("```")
                lines.append("")
            elif cred_type in ["gcalendar_oauth", "gcalendar_oauth_readonly"]:
                readonly_suffix = " (Read-Only)" if "readonly" in cred_type else ""
                lines.append(f"### Google Calendar OAuth Credential{readonly_suffix}: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.extend(CredentialsService._google_oauth_token_note_lines())
                lines.append("")
                lines.append("```python")
                lines.append("from datetime import datetime, timedelta")
                lines.append("from core.cinna_api import credentials")
                lines.append("from google.oauth2.credentials import Credentials")
                lines.append("from googleapiclient.discovery import build")
                lines.append("")
                lines.append("# Use Google Calendar API")
                lines.append(f"token = credentials.access_token('{cred_id}', min_ttl=300)  # refreshes via the platform if needed")
                lines.append("creds = Credentials(token=token)")
                lines.append("service = build('calendar', 'v3', credentials=creds)")
                lines.append("")
                lines.append("# Example: List upcoming events")
                lines.append("now = datetime.utcnow().isoformat() + 'Z'")
                lines.append("events_result = service.events().list(")
                lines.append("    calendarId='primary',")
                lines.append("    timeMin=now,")
                lines.append("    maxResults=10,")
                lines.append("    singleEvents=True,")
                lines.append("    orderBy='startTime'")
                lines.append(").execute()")
                lines.append("events = events_result.get('items', [])")
                lines.append("")
                if "readonly" not in cred_type:
                    lines.append("# Example: Create an event")
                    lines.append("event = {")
                    lines.append("    'summary': 'Meeting',")
                    lines.append("    'start': {")
                    lines.append("        'dateTime': (datetime.now() + timedelta(days=1)).isoformat(),")
                    lines.append("        'timeZone': 'UTC',")
                    lines.append("    },")
                    lines.append("    'end': {")
                    lines.append("        'dateTime': (datetime.now() + timedelta(days=1, hours=1)).isoformat(),")
                    lines.append("        'timeZone': 'UTC',")
                    lines.append("    },")
                    lines.append("}")
                    lines.append("created_event = service.events().insert(")
                    lines.append("    calendarId='primary', body=event")
                    lines.append(").execute()")
                    lines.append("")
                lines.append("```")
                lines.append("")
            elif cred_type in ["gmeet_oauth", "gmeet_oauth_readonly"]:
                readonly = "readonly" in cred_type
                readonly_suffix = " (Read-Only)" if readonly else ""
                lines.append(f"### Google Meet OAuth Credential{readonly_suffix}: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.extend(CredentialsService._google_oauth_token_note_lines())
                lines.append("")
                lines.append("```python")
                lines.append("from core.cinna_api import credentials")
                lines.append("from google.oauth2.credentials import Credentials")
                lines.append("from googleapiclient.discovery import build")
                lines.append("")
                lines.append("# Use Google Meet REST API")
                lines.append(f"token = credentials.access_token('{cred_id}', min_ttl=300)  # refreshes via the platform if needed")
                lines.append("creds = Credentials(token=token)")
                lines.append("meet = build('meet', 'v2', credentials=creds)")
                lines.append("")
                if readonly:
                    lines.append("# Drive client for the files Meet stores in Drive (drive.meet.readonly)")
                    lines.append("drive = build('drive', 'v3', credentials=creds)")
                    lines.append("")
                    lines.append("# Example: List past conferences, participants, recordings and transcripts")
                    lines.append("records = meet.conferenceRecords().list(pageSize=10).execute()")
                    lines.append("for record in records.get('conferenceRecords', []):")
                    lines.append("    participants = meet.conferenceRecords().participants().list(")
                    lines.append("        parent=record['name']")
                    lines.append("    ).execute()")
                    lines.append("    transcripts = meet.conferenceRecords().transcripts().list(")
                    lines.append("        parent=record['name']")
                    lines.append("    ).execute()")
                    lines.append("    recordings = meet.conferenceRecords().recordings().list(")
                    lines.append("        parent=record['name']")
                    lines.append("    ).execute()")
                    lines.append("")
                    lines.append("    # Recordings are mp4 files in Drive; skip ones not yet FILE_GENERATED")
                    lines.append("    for rec in recordings.get('recordings', []):")
                    lines.append("        file_id = rec.get('driveDestination', {}).get('file')")
                    lines.append("        if not file_id:")
                    lines.append("            continue")
                    lines.append("        video = drive.files().get_media(fileId=file_id).execute()")
                    lines.append("")
                    lines.append("    # Transcripts are Google Docs: export them (get_media fails on Docs),")
                    lines.append("    # or read transcripts().entries().list(parent=tr['name']) instead")
                    lines.append("    for tr in transcripts.get('transcripts', []):")
                    lines.append("        doc_id = tr.get('docsDestination', {}).get('document')")
                    lines.append("        if not doc_id:")
                    lines.append("            continue")
                    lines.append("        text = drive.files().export(")
                    lines.append("            fileId=doc_id, mimeType='text/plain'")
                    lines.append("        ).execute()")
                else:
                    lines.append("# Example: Create a meeting space (no Calendar event; use a")
                    lines.append("# Google Calendar credential to invite attendees)")
                    lines.append("space = meet.spaces().create(body={}).execute()")
                    lines.append("meeting_uri = space['meetingUri']")
                    lines.append("")
                    lines.append("# Example: Update the space's access settings")
                    lines.append("meet.spaces().patch(")
                    lines.append("    name=space['name'],")
                    lines.append("    updateMask='config.accessType',")
                    lines.append("    body={'config': {'accessType': 'TRUSTED'}},")
                    lines.append(").execute()")
                    lines.append("")
                    lines.append("# Example: List past conferences and participants (meetings.space.readonly).")
                    lines.append("# Recording/transcript files need a Google Meet (Read-Only) credential.")
                    lines.append("records = meet.conferenceRecords().list(pageSize=10).execute()")
                    lines.append("for record in records.get('conferenceRecords', []):")
                    lines.append("    participants = meet.conferenceRecords().participants().list(")
                    lines.append("        parent=record['name']")
                    lines.append("    ).execute()")
                lines.append("")
                lines.append("```")
                lines.append("")
            elif cred_type == "gtasks_oauth":
                lines.append(f"### Google Tasks OAuth Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.extend(CredentialsService._google_oauth_token_note_lines())
                lines.append("")
                lines.append("```python")
                lines.append("from core.cinna_api import credentials")
                lines.append("from google.oauth2.credentials import Credentials")
                lines.append("from googleapiclient.discovery import build")
                lines.append("")
                lines.append("# Use Google Tasks API")
                lines.append(f"token = credentials.access_token('{cred_id}', min_ttl=300)  # refreshes via the platform if needed")
                lines.append("creds = Credentials(token=token)")
                lines.append("service = build('tasks', 'v1', credentials=creds)")
                lines.append("")
                lines.append("# Example: List task lists")
                lines.append("task_lists = service.tasklists().list(maxResults=20).execute()")
                lines.append("for task_list in task_lists.get('items', []):")
                lines.append("    print(task_list['id'], task_list['title'])")
                lines.append("")
                lines.append("# Example: List tasks in a task list ('@default' is the primary list)")
                lines.append("tasks = service.tasks().list(tasklist='@default', showCompleted=False).execute()")
                lines.append("for task in tasks.get('items', []):")
                lines.append("    print(task['id'], task['title'], task.get('due'))")
                lines.append("")
                lines.append("# Example: Insert a task (due is an RFC 3339 timestamp)")
                lines.append("new_task = service.tasks().insert(")
                lines.append("    tasklist='@default',")
                lines.append("    body={")
                lines.append("        'title': 'Review report',")
                lines.append("        'notes': 'Check the numbers before sending',")
                lines.append("        'due': '2026-12-01T00:00:00.000Z',")
                lines.append("    },")
                lines.append(").execute()")
                lines.append("")
                lines.append("# Example: Mark a task as completed")
                lines.append("service.tasks().patch(")
                lines.append("    tasklist='@default',")
                lines.append("    task=new_task['id'],")
                lines.append("    body={'status': 'completed'},")
                lines.append(").execute()")
                lines.append("")
                lines.append("```")
                lines.append("")
            elif cred_type == "oauth2_app":
                lines.extend(
                    CredentialsService._oauth_app_readme_lines(cred, cred_name, cred_id)
                )
            elif cred_type == "api_token":
                lines.append(f"### API Token Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append("```python")
                lines.append("import json")
                lines.append("import requests")
                lines.append("")
                lines.append("# Load credentials")
                lines.append("with open('credentials/credentials.json', 'r') as f:")
                lines.append("    all_credentials = json.load(f)")
                lines.append("")
                lines.append(f"# Find credential by ID (recommended)")
                lines.append(f"credential_id = '{cred_id}'")
                lines.append("for cred in all_credentials:")
                lines.append("    if cred['id'] == credential_id:")
                lines.append("        config = cred['credential_data']")
                lines.append("        # Use pre-processed HTTP header")
                lines.append("        headers = {")
                lines.append("            config['http_header_name']: config['http_header_value']")
                lines.append("        }")
                lines.append("        ")
                lines.append("        # Make API request")
                lines.append("        response = requests.get('https://api.example.com/endpoint', headers=headers)")
                lines.append("        # ... use response")
                lines.append("        break")
                lines.append("```")
                lines.append("")
                lines.append(
                    "`auth_scheme` is `bearer`, `custom`, `basic` or `query`. The "
                    "header pair above works for bearer, custom and basic; a "
                    "`query` credential has no header (`http_header_name` is null) "
                    "and sends `http_query_name`=`http_query_value` as a URL query "
                    "parameter instead. Extra parameters (an account email, a "
                    "tenant id, a second secret) are in `params` as `{key: value}`; "
                    "`secret_param_keys` names the ones to keep out of logs."
                )
                lines.append("")
                slot = cred.get("service_uri")
                if slot:
                    lines.append(
                        "With the slot helpers (environments built since they "
                        "shipped), one call covers every scheme:"
                    )
                    lines.append("")
                    lines.append("```python")
                    lines.append("from core.cinna_api import credentials")
                    lines.append("")
                    lines.append(f"auth = credentials.api_token_auth({slot!r})  # {{'headers': {{...}}, 'query': {{...}}}}")
                    lines.append("response = requests.get('https://api.example.com/endpoint', headers=auth['headers'], params=auth['query'])")
                    lines.append(f"# value = credentials.credential_param({slot!r}, '<key>')  # one extra parameter")
                    lines.append("```")
                    lines.append("")
            elif cred_type == "agent_api" and cred.get("unavailable_reason"):
                lines.append(f"### Agent API Key: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append(
                    f"Unavailable: {cred['unavailable_reason']} "
                    f"(`key_status`: {cred.get('key_status')}). This entry carries "
                    "no token; calls with it will fail. "
                    + CredentialsService._agent_api_unavailable_hint(
                        cred["unavailable_reason"]
                    )
                )
                lines.append("")
            elif cred_type == "agent_api" and cred_id in (issued_key_ids or ()):
                lines.append(f"### Agent API Key: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                slot = cred.get("service_uri") or cred_id
                lines.append(
                    "An API key issued to this agent's owner for another agent's "
                    "REST API. Only the `Authorization: Bearer` token is sent; the "
                    "caller's identity is bound to the key, so no identity header "
                    "is needed. Use the SDK session, which sends the key only to "
                    "the producer and raises `CredentialMissing` with the reason "
                    "when the key is unavailable:"
                )
                lines.append("")
                lines.append("```python")
                lines.append("from core.cinna_api import credentials, CredentialMissing")
                lines.append("")
                lines.append(f"api = credentials.agent_api_session('{slot}')")
                lines.append("spec = api.get(api.spec_url).json()")
                lines.append("response = api.get('/some/endpoint')")
                lines.append("```")
                lines.append("")
                lines.append(
                    "In an environment built before the slot helpers, read "
                    f"`credentials/credentials.json` entry `{cred_id}` and send "
                    "`Authorization: Bearer <token>` to its `base_url`."
                )
                lines.append("")
                lines.extend(CredentialsService._capability_requests_readme_lines(slot))
            elif cred_type == "agent_api":
                lines.append(f"### Agent API Connection: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append(
                    "This is a connection to another agent's REST API. Fetch "
                    "`{base_url}/openapi.json` to discover its endpoints, then call "
                    "them with the `Authorization: Bearer` token. **If an "
                    "`owner_identity` entry is present** (see the *Owner Identity* "
                    "section above), also send its `header`/`token` on every call so "
                    "the producer can identify the calling user."
                )
                lines.append("")
                lines.append("```python")
                lines.append("import json")
                lines.append("import requests")
                lines.append("")
                lines.append("with open('credentials/credentials.json', 'r') as f:")
                lines.append("    all_credentials = json.load(f)")
                lines.append("creds = {c['id']: c['credential_data'] for c in all_credentials}")
                lines.append("")
                lines.append(f"api = creds['{cred_id}']")
                lines.append("headers = {'Authorization': f\"Bearer {api['token']}\"}")
                lines.append("")
                lines.append("# Attach the owner identity header when available")
                lines.append("identity = creds.get('owner_identity')")
                lines.append("if identity:")
                lines.append("    headers[identity['header']] = identity['token']")
                lines.append("")
                lines.append("# Discover the API, then call it")
                lines.append("spec = requests.get(api['spec_url'], headers=headers).json()")
                lines.append("response = requests.get(f\"{api['base_url']}/some/endpoint\", headers=headers)")
                lines.append("```")
                lines.append("")
                lines.extend(
                    CredentialsService._capability_requests_readme_lines(
                        cred.get("service_uri") or cred_id
                    )
                )
            elif cred_type == "ssh_key":
                lines.append(f"### SSH Key Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append(
                    "**Note**: The private key is materialized inside the container at "
                    "`~/.ssh/id_<credential_id>` (0600) and wired into `~/.ssh/config` "
                    "automatically. `git clone git@host:repo` and `ssh host` work "
                    "without further setup. The key body is NOT available to scripts — "
                    "only public metadata (`public_key`, `fingerprint`, `key_type`, "
                    "`host_aliases`) appears in credentials.json."
                )
                lines.append("")
                lines.append("```bash")
                lines.append("# Example: clone a private repo using the key")
                lines.append("git clone git@github.com:your-org/your-repo.git ./files/repositories/your-repo")
                lines.append("")
                lines.append("# Example: inspect which key is loaded")
                lines.append("ls -la ~/.ssh/")
                lines.append("```")
                lines.append("")
            elif cred_type == "google_service_account":
                lines.append(f"### Google Service Account Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append("")
                lines.append("**Note**: This credential is stored as a standalone JSON key file. Use the `file_path` field to locate it.")
                lines.append("")
                lines.append("```python")
                lines.append("import json")
                lines.append("from google.oauth2 import service_account")
                lines.append("from googleapiclient.discovery import build")
                lines.append("")
                lines.append("# Load credentials reference")
                lines.append("with open('credentials/credentials.json', 'r') as f:")
                lines.append("    all_credentials = json.load(f)")
                lines.append("")
                lines.append(f"# Find credential by ID (recommended)")
                lines.append(f"credential_id = '{cred_id}'")
                lines.append("for cred in all_credentials:")
                lines.append("    if cred['id'] == credential_id:")
                lines.append("        sa_file_path = cred['credential_data']['file_path']")
                lines.append("        ")
                lines.append("        # Load service account credentials from JSON file")
                lines.append("        creds = service_account.Credentials.from_service_account_file(sa_file_path)")
                lines.append("        ")
                lines.append("        # Example: Use with Google Sheets API")
                lines.append("        sheets_service = build('sheets', 'v4', credentials=creds)")
                lines.append("        ")
                lines.append("        # Example: Use with BigQuery")
                lines.append("        from google.cloud import bigquery")
                lines.append("        bq_client = bigquery.Client(credentials=creds, project=cred['credential_data']['project_id'])")
                lines.append("        break")
                lines.append("```")
                lines.append("")
            elif cred_type == "file":
                lines.append(f"### Secret File Credential: {cred_name}")
                lines.append(f"**ID**: `{cred_id}`")
                lines.append(f"**Filename**: `{credential_data.get('filename', '')}`")
                lines.append(f"**Size**: {credential_data.get('size')} bytes")
                lines.append(f"**SHA-256**: `{credential_data.get('sha256', '')}`")
                lines.append(f"**File path**: `{credential_data.get('file_path', '')}`")
                lines.append("")
                lines.append(
                    "**Note**: The file is written inside the environment at its "
                    "`file_path` (0600). Its content is NOT in credentials.json. "
                    "Pass the path to the library that needs the file, or read "
                    "the bytes; never print or copy the content."
                )
                lines.append("")
                lines.append("```python")
                lines.append("from core.cinna_api import credentials")
                lines.append("")
                lines.append(f"path = credentials.credential_file_path(\"{cred_id}\")")
                lines.append(f"data = credentials.credential_file_bytes(\"{cred_id}\")")
                lines.append("```")
                lines.append("")
                lines.append(
                    "A kit agent's own scripts use the kit helper instead: "
                    "`credential_file_path(\"<slot>\")` from `cinna_credentials`."
                )
                lines.append("")

        if any(c.get("type") in CredentialsService.OAUTH_CREDENTIAL_TYPES for c in credentials):
            lines.extend(CredentialsService._google_oauth_http_fallback_lines())

        lines.append("## Best Practices")
        lines.append("")
        lines.append("1. **Use credential IDs for lookup** - IDs never change, unlike names")
        lines.append("2. **Load credentials at script start** and reuse the connection")
        lines.append("3. **Handle errors gracefully** - credentials might be invalid or expired")
        lines.append("4. **Close connections properly** when done")
        lines.append("5. **Never hardcode credentials** - always read from the credentials file")
        lines.append("")

        return "\n".join(lines)

    @staticmethod
    def _apply_oauth_app_fields(session: Session, credentials: list[dict]) -> None:
        """Set ``api_base_url``, ``agent_params`` and ``oauth_app_name`` on every
        ``oauth2_app`` entry from its OAuth Application (one query). A disabled
        app's entry loses ``access_token`` and gets top-level
        ``unavailable_reason = "oauth_app_disabled"``. Mutates ``credentials``.
        """
        entries = [
            c for c in credentials
            if c.get("type") == "oauth2_app" and c.get("id")
        ]
        if not entries:
            return
        ids = [uuid.UUID(str(c["id"])) for c in entries]
        rows = session.exec(
            select(Credential.id, OAuthApp)
            .join(OAuthApp, OAuthApp.id == Credential.oauth_app_id)
            .where(col(Credential.id).in_(ids))
        ).all()
        apps = {str(cred_id): app for cred_id, app in rows}
        for entry in entries:
            data = entry.get("credential_data")
            if not isinstance(data, dict):
                data = {}
                entry["credential_data"] = data
            app = apps.get(str(entry["id"]))
            if app is None:
                continue
            data["api_base_url"] = app.api_base_url
            data["agent_params"] = dict(app.agent_params or {})
            data["oauth_app_name"] = app.name
            if not app.enabled:
                data.pop("access_token", None)
                entry["unavailable_reason"] = "oauth_app_disabled"

    @staticmethod
    def prepare_credentials_for_environment(
        session: Session,
        agent_id: uuid.UUID | None,
        *,
        selected_credentials: list[dict] | None = None,
        desktop_owner: User | None = None,
    ) -> dict:
        """
        Prepare credentials data for syncing to agent environment.

        Security: Filters out sensitive fields (refresh tokens, client secrets) that
        should never be exposed to the agent container. The agent only receives
        the minimum data needed to function (e.g., access tokens but not refresh tokens).

        Returns:
            Dictionary with two keys:
            - "credentials_json": Filtered credentials data (for credentials.json file)
            - "credentials_readme": Redacted README content (for credentials/README.md file)
                                    Based on FILTERED structure to match credentials.json
        """
        # Get credentials with decrypted data
        credentials = copy.deepcopy(selected_credentials) if selected_credentials is not None else CredentialsService.get_agent_credentials_with_data(session, agent_id)

        # Shape agent_api credentials before anything else looks at the list:
        # dead connections and keys not issued to this env's owner are dropped,
        # non-active keys become token-less entries with unavailable_reason.
        # Doing it here — not just in the whitelist — also keeps dropped rows
        # out of the README render and the owner_identity_token test below.
        if desktop_owner is not None:
            env_owner_id: uuid.UUID | None = desktop_owner.id
        else:
            env_agent = session.get(Agent, agent_id) if agent_id else None
            env_owner_id = env_agent.owner_id if env_agent is not None else None
        credentials = CredentialsService._shape_agent_api_keys_for_env(
            session,
            credentials,
            env_owner_id=env_owner_id,
            for_desktop=desktop_owner is not None,
        )

        # Collect service account files before filtering
        service_account_files = []
        for cred in credentials:
            if cred["type"] == "google_service_account" and cred.get("credential_data"):
                service_account_files.append({
                    "credential_id": cred["id"],
                    "json_content": copy.deepcopy(cred["credential_data"])
                })
                # Replace credential_data with processed version for credentials.json
                cred["credential_data"] = CredentialsService._process_service_account_credential(
                    cred["credential_data"], cred["id"]
                )

        # Collect secret files before whitelisting. `secret_files` is the
        # SIBLING payload carrying a `file` credential's content out-of-band:
        # the env writes each to credentials/files/<id>/<filename> (0600) and
        # reconciles that directory; credentials.json gets metadata and
        # file_path only. A placeholder / empty draft ships no secret file but
        # its entry is still listed.
        secret_files: list[dict] = []
        for cred in credentials:
            if cred["type"] != "file" or not cred.get("credential_data"):
                continue
            blob = cred["credential_data"]
            if blob.get("content_base64") and blob.get("filename"):
                secret_files.append({
                    "credential_id": cred["id"],
                    "filename": blob["filename"],
                    "content_base64": blob["content_base64"],
                })
            cred["credential_data"] = CredentialsService._process_file_credential_for_env(
                blob, cred["id"]
            )

        # Collect SSH key bundles before whitelisting.
        # `ssh_keys` is the SIBLING payload to `service_account_files`. It carries
        # the private key material out-of-band so it never appears in
        # credentials.json or the prompt README. The env-core writes these keys
        # into `~/.ssh/` (0600) and reconciles orphans on every sync.
        ssh_keys: list[dict] = []
        for cred in credentials:
            if cred["type"] == "ssh_key" and cred.get("credential_data"):
                blob = cred["credential_data"]
                ssh_keys.append({
                    "credential_id": cred["id"],
                    "private_key": blob.get("private_key", ""),
                    "public_key": blob.get("public_key", ""),
                    "passphrase": blob.get("passphrase"),
                    "host_aliases": blob.get("host_aliases") or ["*"],
                })
                # Replace credential_data with the whitelisted metadata shape so
                # the downstream filter sees the safe surface.
                cred["credential_data"] = CredentialsService._process_ssh_key_for_env(blob)
                logger.info(
                    "Prepared SSH key credential %s (fingerprint=%s, key_type=%s) for env sync",
                    cred["id"],
                    blob.get("fingerprint", ""),
                    blob.get("key_type", ""),
                )

        # Rewrite agent_api proxy URLs to the container-reachable backend origin
        # (cloud only: a Desktop calls the public origin, D18) and derive
        # improvement_requests_url for usable entries. Done before filtering so
        # the whitelist (base_url/spec_url) and the README both carry the
        # rewritten URL.
        for cred in credentials:
            data = cred.get("credential_data")
            if cred["type"] == "agent_api" and isinstance(data, dict):
                cred["credential_data"] = CredentialsService.agent_api_env_urls(
                    data,
                    rewrite_origin=desktop_owner is None,
                    usable=not cred.get("unavailable_reason"),
                )

        # oauth2_app: resolve the app-level fields (never stored in the blob)
        # and withhold the token of a disabled app. Done before filtering so
        # the whitelist and the README both see them.
        CredentialsService._apply_oauth_app_fields(session, credentials)

        # Filter out sensitive fields that should never be exposed to agent environment
        # (e.g., refresh tokens, client secrets for OAuth credentials)
        filtered_credentials = []
        issued_key_ids: set[str] = set()
        for cred in credentials:
            # mcp_provider credentials are NEVER written to credentials.json or its
            # README. They are materialised into the per-mode SDK MCP config via
            # collect_mcp_provider_manifest (Phase 4), not as a credential file.
            # Excluding the whole row here (rather than relying solely on the empty
            # whitelist) keeps the credential — including its name and endpoint —
            # out of the agent-readable file surface entirely, mirroring how ssh_key
            # private material is carried out-of-band.
            if cred["type"] == "mcp_provider":
                continue
            filtered_cred = copy.deepcopy(cred)
            if filtered_cred.pop(CredentialsService._ISSUED_KEY_MARKER, False):
                issued_key_ids.add(cred["id"])
            filtered_cred["credential_data"] = CredentialsService.filter_credential_data_for_agent_env(
                cred["type"],
                cred["credential_data"]
            )
            filtered_credentials.append(filtered_cred)

        # Inject the synthetic current_user identity/details block built from
        # the agent owner's User row. This is NOT a real credential — it gives
        # agent scripts a zero-config way to know who the install owner is and
        # read the owner's self-authored custom_details. Appended (not
        # prepended) so existing index-based assumptions are undisturbed.
        # Guarded: a missing owner must never break credential sync.
        try:
            from app.services.users import user_details_service

            agent = session.get(Agent, agent_id) if agent_id else None
            owner = desktop_owner or (session.get(User, agent.owner_id) if agent else None)
            if owner is not None:
                filtered_credentials.append(
                    user_details_service.build_current_user_block(owner)
                )
            else:
                logger.warning(
                    "Could not resolve owner for agent %s; omitting current_user block",
                    agent_id,
                )
        except Exception:
            logger.exception(
                "Failed to build current_user block for agent %s; skipping",
                agent_id,
            )

        # Inject the synthetic owner_identity_token (L2) block — a per-env,
        # auto-injected JWT the agent sends on agent_api calls so the producer
        # can attribute them to the install owner. Like current_user, it is
        # computed host-side, never stored, never redacted, never user-editable.
        # Conditional: only ship it when the env has ≥1 linked agent_api
        # credential (no point — and less surface — for envs that never call a
        # producer). Detected from the unfiltered `credentials` list by type.
        # Re-minted for free on every sync, keeping running envs fresh (D7).
        # Guarded: a missing owner must never break credential sync.
        try:
            # Never for a Desktop: issued keys bind identity to the key and
            # connections are never delivered to a device.
            # Connections only: an issued key's identity is the key itself.
            has_agent_api_cred = desktop_owner is None and any(
                c["type"] == "agent_api"
                and not c.get(CredentialsService._ISSUED_KEY_MARKER)
                for c in credentials
            )
            if has_agent_api_cred:
                from app.services.agent_api.agent_api_identity_service import (
                    AgentApiIdentityService,
                )

                agent = session.get(Agent, agent_id) if agent_id else None
                owner = session.get(User, agent.owner_id) if agent else None
                if owner is not None:
                    filtered_credentials.append(
                        AgentApiIdentityService.build_owner_identity_block(
                            owner.id, agent_id=agent.id
                        )
                    )
                else:
                    logger.warning(
                        "Could not resolve owner for agent %s; omitting "
                        "owner_identity_token block",
                        agent_id,
                    )
        except Exception:
            logger.exception(
                "Failed to build owner_identity_token block for agent %s; skipping",
                agent_id,
            )

        # Generate README with redacted data (for agent prompt context)
        # IMPORTANT: Use filtered_credentials so README matches credentials.json structure
        # This ensures agent sees the same fields in README as in the actual JSON file
        readme_content = CredentialsService.generate_credentials_readme(
            filtered_credentials, issued_key_ids=issued_key_ids
        )

        return {
            "credentials_json": filtered_credentials,
            "credentials_readme": readme_content,
            "service_account_files": service_account_files,
            "secret_files": secret_files,
            "ssh_keys": ssh_keys,
        }

    @staticmethod
    def _rewrite_mcp_endpoint_for_env(endpoint_url: str, auth_mode: str) -> str:
        """
        Rewrite an agent2agent MCP endpoint URL to the container-reachable origin
        (RD-4), mirroring ``_rewrite_agent_api_urls_for_env``.

        The stored credential keeps the PUBLIC ``MCP_SERVER_BASE_URL`` host so the
        UI can display a clickable address, but a consumer agent's SDK connects
        from INSIDE its Docker container where the public host may be
        unroutable. We swap only the netloc to ``MCP_SERVER_CONTAINER_URL``,
        preserving the ``/{connector_id}/mcp`` path. Only applies to
        ``auth_mode="agent2agent"`` (external URLs are user-supplied and reached
        directly). No-op when ``MCP_SERVER_CONTAINER_URL`` is unset.
        """
        if auth_mode != "agent2agent" or not settings.MCP_SERVER_CONTAINER_URL:
            return endpoint_url
        internal = urlsplit(settings.MCP_SERVER_CONTAINER_URL.rstrip("/"))
        if not internal.netloc:
            logger.warning(
                "MCP_SERVER_CONTAINER_URL (%r) has no host; skipping MCP endpoint rewrite",
                settings.MCP_SERVER_CONTAINER_URL,
            )
            return endpoint_url
        original = urlsplit(endpoint_url)
        return urlunsplit(
            (
                internal.scheme or original.scheme,
                internal.netloc,
                original.path,
                original.query,
                original.fragment,
            )
        )

    @staticmethod
    def collect_mcp_provider_manifest(
        session: Session,
        agent_id: uuid.UUID,
        mode: str,
    ) -> list[dict]:
        """
        Build the per-mode MCP-server manifest for an agent's ``mcp_provider``
        credentials (the seam consumed by env-core config generation in Phase 4).

        For each ``mcp_provider`` credential linked to ``agent_id`` whose
        ``mcp_mode_<mode>`` flag is on, returns:

            {
              "key":       "cinna_mcp_<credential_id>",   # namespaced SDK server key
              "url":       <container-reachable endpoint URL>,
              "transport": "streamable-http" | "sse",
              "headers":   {"Authorization": "Bearer <token>"}  # omitted if no token
            }

        Namespacing under ``cinna_mcp_<id>`` prevents collision with MCP bridge
        servers and plugin-declared MCP servers. ``mode`` is "conversation" or
        "building"; an unknown mode yields an empty manifest.
        """
        if mode not in ("conversation", "building"):
            return []
        mode_attr = f"mcp_mode_{mode}"

        credentials = CredentialsService.get_agent_credentials(
            session=session, agent_id=agent_id
        )
        manifest: list[dict] = []
        for cred in credentials:
            if cred.type != CredentialType.MCP_PROVIDER:
                continue
            if not getattr(cred, mode_attr, True):
                continue
            data = CredentialsService.decrypt_credential_data(
                session=session, credential=cred
            )
            endpoint_url = data.get("endpoint_url")
            if not endpoint_url:
                logger.warning(
                    "mcp_provider credential %s has no endpoint_url; skipping", cred.id
                )
                continue
            auth_mode = data.get("auth_mode", "agent2agent")
            url = CredentialsService._rewrite_mcp_endpoint_for_env(
                endpoint_url, auth_mode
            )
            entry: dict = {
                "key": f"cinna_mcp_{cred.id}",
                "url": url,
                "transport": data.get("transport", "streamable-http"),
                "headers": {},
            }
            token = data.get("token")
            if token:
                entry["headers"]["Authorization"] = f"Bearer {token}"
            manifest.append(entry)
        return manifest

    @staticmethod
    async def prepare_fresh_credentials_for_environment(
        session: Session,
        agent_id: uuid.UUID
    ) -> dict:
        """
        Refresh expiring OAuth credentials, then build the environment payload.

        A refresh failure never raises out of here: the payload is still built
        with the current tokens. Never emits events or syncs environments, so
        it is safe to call from inside a sync.
        """
        try:
            await CredentialsService.refresh_expiring_credentials_for_agent(
                session=session,
                agent_id=agent_id
            )
        except Exception as e:
            logger.error(
                f"Refreshing credentials for agent {agent_id} failed; "
                f"pushing current tokens: {type(e).__name__}: {e}",
                exc_info=True
            )
        return CredentialsService.prepare_credentials_for_environment(
            session=session,
            agent_id=agent_id
        )

    @staticmethod
    async def sync_credentials_to_agent_environments(
        session: Session,
        agent_id: uuid.UUID
    ):
        """
        Sync credentials to all running environments of an agent.

        This is called when:
        - Credentials are updated
        - Credentials are deleted
        - Credentials are shared/unshared with agent

        Args:
            session: Database session
            agent_id: Agent ID whose environments should be updated
        """
        from app.services.environments.environment_service import EnvironmentService

        # Get all running environments for this agent
        statement = select(AgentEnvironment).where(
            AgentEnvironment.agent_id == agent_id,
            AgentEnvironment.status == "running"
        )
        running_environments = session.exec(statement).all()

        if not running_environments:
            logger.info(f"No running environments for agent {agent_id}, skipping credential sync")
            return

        logger.info(f"Syncing credentials to {len(running_environments)} running environment(s) for agent {agent_id}")

        # Refresh expiring OAuth tokens, then build the payload. Runs before the
        # MCP manifest so refreshed oauth_dcr tokens land in it too.
        credentials_data = await CredentialsService.prepare_fresh_credentials_for_environment(
            session=session,
            agent_id=agent_id
        )

        # Get lifecycle manager
        lifecycle_manager = EnvironmentService.get_lifecycle_manager()

        # Build the per-mode MCP-provider server manifest once (RD-5 live push).
        # mcp_provider credentials are excluded from credentials.json and are
        # instead injected into the SDK runtime config; pushing it here keeps a
        # credential change (connect / disconnect / mode toggle / OAuth refresh)
        # reflected in running containers without a full config regeneration.
        mcp_manifest = {
            "conversation": CredentialsService.collect_mcp_provider_manifest(
                session=session, agent_id=agent_id, mode="conversation"
            ),
            "building": CredentialsService.collect_mcp_provider_manifest(
                session=session, agent_id=agent_id, mode="building"
            ),
        }

        # Sync to each running environment
        for env in running_environments:
            try:
                logger.info(f"Syncing credentials to environment {env.id}")
                adapter = lifecycle_manager.get_adapter(env)
                await adapter.set_credentials(credentials_data)
                logger.info(f"Successfully synced credentials to environment {env.id}")
            except Exception as e:
                logger.error(f"Failed to sync credentials to environment {env.id}: {e}")
                # Continue with other environments even if one fails

            # Push the MCP-provider manifest live (non-blocking, independent of
            # the credential file sync above).
            try:
                adapter = lifecycle_manager.get_adapter(env)
                await adapter.set_mcp_servers(mcp_manifest)
            except Exception as e:
                logger.warning(
                    f"Failed to sync MCP providers to environment {env.id} "
                    f"(non-blocking): {e}"
                )

    @staticmethod
    def create_credential(
        session: Session,
        credential_in: CredentialCreate,
        owner_id: uuid.UUID,
        require_oauth_app: bool = True,
    ) -> Credential:
        """
        Create a new credential.

        ``require_oauth_app=False`` (CLI drafts) lets an ``oauth2_app`` row
        start with no application, like a placeholder; the user picks it later.

        Args:
            session: Database session
            credential_in: Credential creation data
            owner_id: Owner user ID

        Returns:
            Created Credential model
        """
        credential_data = credential_in.credential_data if credential_in.credential_data is not None else {}
        oauth_app_id: uuid.UUID | None = None
        if credential_in.type == CredentialType.OAUTH2_APP:
            # The app lives in the column; the blob is server-owned and starts
            # empty (posted keys are dropped: users cannot inject tokens).
            if require_oauth_app or credential_data.get("oauth_app_id"):
                oauth_app_id = CredentialsService.validate_oauth_app_choice(
                    session, credential_data.get("oauth_app_id")
                )
            credential_data = {}
        if credential_in.type == CredentialType.FILE and credential_data:
            credential_data = CredentialsService.prepare_file_credential_data(
                credential_data, None
            )
        if credential_in.type == CredentialType.API_TOKEN and credential_data:
            # Server-owned keys (declared_fields) are written only by slot
            # prefill; a posted copy is dropped. Raises ApiTokenDataError.
            credential_data = api_token_auth.validate_api_token_data(
                {
                    k: v
                    for k, v in credential_data.items()
                    if k not in api_token_auth.SERVER_OWNED_KEYS
                }
            )
        encrypted_data = encrypt_field(json.dumps(credential_data))

        template_private_fields = list(credential_in.template_private_fields or [])

        db_credential = Credential(
            name=credential_in.name,
            type=credential_in.type,
            notes=credential_in.notes,
            allow_local_use=credential_in.allow_local_use,
            allow_sharing=credential_in.allow_sharing,
            allow_template_sharing=credential_in.allow_template_sharing,
            service_uri=credential_in.service_uri,
            mcp_mode_conversation=credential_in.mcp_mode_conversation,
            mcp_mode_building=credential_in.mcp_mode_building,
            mcp_consumer_agent_id=credential_in.mcp_consumer_agent_id,
            mcp_auth_mode=credential_in.mcp_auth_mode,
            template_private_fields=template_private_fields,
            encrypted_data=encrypted_data,
            owner_id=owner_id,
            user_workspace_id=credential_in.user_workspace_id,
            oauth_app_id=oauth_app_id,
        )
        # An empty slot on an app-bound credential takes the app's default.
        CredentialsService.fill_service_uri_from_app(session, db_credential)
        session.add(db_credential)
        session.commit()
        session.refresh(db_credential)
        return db_credential

    @staticmethod
    def fill_service_uri_from_app(
        session: Session,
        credential: Credential,
        previous_app_id: uuid.UUID | None = None,
    ) -> bool:
        """Give an app-bound ``oauth2_app`` credential its app's default Service URI.

        Applies when ``oauth_app_id`` is set and ``service_uri`` is empty, or
        when the app just changed (``previous_app_id`` differs) and
        ``service_uri`` still holds the previous app's default. Any other
        value is the user's and is kept. Does not commit. Returns True when it
        changed the row.
        """
        if credential.type != CredentialType.OAUTH2_APP or credential.oauth_app_id is None:
            return False
        current = (credential.service_uri or "").strip()
        if current and not CredentialsService._holds_previous_app_default(
            session, credential, previous_app_id, current
        ):
            return False
        app = session.get(OAuthApp, credential.oauth_app_id)
        if app is None or credential.service_uri == app.default_service_uri:
            return False
        credential.service_uri = app.default_service_uri
        return True

    @staticmethod
    def _holds_previous_app_default(
        session: Session,
        credential: Credential,
        previous_app_id: uuid.UUID | None,
        service_uri: str,
    ) -> bool:
        if previous_app_id is None or previous_app_id == credential.oauth_app_id:
            return False
        previous = session.get(OAuthApp, previous_app_id)
        return previous is not None and previous.default_service_uri == service_uri

    @staticmethod
    def validate_oauth_app_choice(
        session: Session, raw_app_id: object, *, disabled_status_code: int = 422
    ) -> uuid.UUID:
        """The usable OAuth Application id posted in ``credential_data.oauth_app_id``.

        Raises:
            OAuthAppError: 422 ``oauth_app_required`` / ``oauth_app_not_found``;
                ``oauth_app_disabled`` with ``disabled_status_code`` (422 on the
                web save path, 409 from the desktop authorize flow).
        """
        from app.services.credentials.oauth_app_service import (
            OAuthAppError,
            OAuthAppService,
        )

        if raw_app_id in (None, ""):
            app_id = None
        else:
            try:
                app_id = uuid.UUID(str(raw_app_id))
            except ValueError:
                raise OAuthAppError(
                    "oauth_app_not_found", 422,
                    "The selected OAuth application does not exist",
                )
        return OAuthAppService.require_usable(
            session, app_id, disabled_status_code=disabled_status_code
        ).id

    @staticmethod
    def _apply_oauth_app_update(
        session: Session, credential: Credential, data_payload: dict
    ) -> dict:
        """``oauth2_app`` update: move a posted ``oauth_app_id`` to the column.

        The app may change only while the credential holds no access token
        (pending / placeholder); after the first grant a different posted id
        is ignored. Returns the payload without ``oauth_app_id``.
        """
        payload = dict(data_payload)
        raw_app_id = payload.pop("oauth_app_id", None)
        if raw_app_id in (None, "") or str(raw_app_id) == str(credential.oauth_app_id):
            return payload
        stored = CredentialsService.decrypt_credential_data(
            session=session, credential=credential
        )
        if stored.get("access_token"):
            logger.info(
                "Ignoring an OAuth application change on authorized credential %s",
                credential.id,
            )
            return payload
        credential.oauth_app_id = CredentialsService.validate_oauth_app_choice(
            session, raw_app_id
        )
        return payload

    @staticmethod
    def select_oauth_app_for_authorize(
        session: Session, credential: Credential, raw_app_id: object
    ) -> bool:
        """Apply an app chosen at authorize time to an ``oauth2_app`` credential.

        Same rule as ``_apply_oauth_app_update`` (the app may change only while
        no access token is stored), but a refused change raises instead of
        being ignored. An empty ``service_uri`` then takes the app's default
        (:meth:`fill_service_uri_from_app`). Commits when the row changed and
        returns True when the Service URI was filled (agents need a re-sync).

        Raises:
            OAuthAppError: 422 ``oauth_app_required`` / ``oauth_app_not_found``
                (no app on the record and none valid posted), 409
                ``oauth_app_disabled`` or 422 ``oauth_app_mismatch`` (a different app while a
                token exists).
        """
        from app.services.credentials.oauth_app_service import OAuthAppError

        app_changed = False
        previous_app_id = credential.oauth_app_id
        if raw_app_id not in (None, "") and str(raw_app_id) != str(
            credential.oauth_app_id
        ):
            stored = CredentialsService.decrypt_credential_data(
                session=session, credential=credential
            )
            if credential.oauth_app_id is not None and stored.get("access_token"):
                raise OAuthAppError(
                    "oauth_app_mismatch", 422,
                    "This credential is already authorized with another OAuth application",
                )
            credential.oauth_app_id = CredentialsService.validate_oauth_app_choice(
                session, raw_app_id, disabled_status_code=409
            )
            app_changed = True
        filled = CredentialsService.fill_service_uri_from_app(
            session, credential, previous_app_id
        )
        if app_changed or filled:
            session.add(credential)
            session.commit()
            session.refresh(credential)
        return filled

    @staticmethod
    def write_credential_data(credential: Credential, credential_data: dict) -> None:
        """Replace a credential's encrypted payload (caller commits).

        For callers that own a field the generic update refuses to change
        (the value of an issued agent_api key, written by ``rotate_key``).
        """
        credential.encrypted_data = encrypt_field(json.dumps(credential_data))

    @staticmethod
    async def update_credential(
        session: Session,
        credential_id: uuid.UUID,
        credential_in: CredentialUpdate,
        owner_id: uuid.UUID,
        is_superuser: bool = False
    ) -> Credential:
        """
        Update a credential with authorization checks.

        This will trigger automatic sync to all running environments of agents
        that have this credential linked.

        Args:
            session: Database session
            credential_id: Credential ID to update
            credential_in: Update data
            owner_id: User ID making the request
            is_superuser: Whether the user is a superuser

        Returns:
            Updated Credential model

        Raises:
            ValueError: If credential not found or permission denied
        """
        # Verify credential exists and user owns it
        # Credentials are always private - only owner can access
        credential = session.get(Credential, credential_id)
        if not credential:
            raise ValueError("Credential not found")
        if credential.owner_id != owner_id:
            raise ValueError("Not enough permissions")
        previous_app_id = credential.oauth_app_id

        # Turning sharing off is revocation, whatever endpoint carries the
        # update.  Leaving existing shares and agent links in place makes the
        # credential page say access is gone while recipient containers keep a
        # usable secret (materialisation follows links, not share rows).
        # Capture and delete the shares in the same write as the flag change;
        # links are removed and environments re-synced after the commit below.
        update_dict = credential_in.model_dump(exclude_unset=True)
        if "credential_data" in update_dict and is_plugin_sign_in(session, credential):
            # Its token goes to the server it was made for. Nothing in it is
            # typed, so whatever a form round-trips is left as stored.
            stored = CredentialsService.decrypt_credential_data(session, credential)
            posted = update_dict.pop("credential_data") or {}
            if any(
                CredentialsService._mcp_provider_posted(posted, field, stored)
                != stored.get(field)
                for field in CredentialsService.MCP_PROVIDER_IDENTITY_FIELDS
            ):
                raise ValueError(
                    "The plugin sets this server's address. To sign in somewhere "
                    "else, add an MCP provider."
                )
        if update_dict.get("allow_bundle_reuse") is None:
            update_dict.pop("allow_bundle_reuse", None)
        reuse_was_on = bool(credential.allow_bundle_reuse)
        CredentialsService._apply_bundle_reuse_rules(
            session, credential, update_dict
        )
        revoked_recipient_ids: list[uuid.UUID] = []
        if update_dict.get("allow_sharing") is False:
            shares = session.exec(
                select(CredentialShare).where(
                    CredentialShare.credential_id == credential_id
                )
            ).all()
            revoked_recipient_ids = [share.shared_with_user_id for share in shares]
            for share in shares:
                session.delete(share)
            from app.services.credentials.credential_share_service import (
                CredentialShareService,
            )

            revoked_recipient_ids.extend(
                CredentialShareService.delete_group_shares_for_credential(
                    session, credential_id
                )
            )
            logger.info(
                "Disabled sharing for credential %s through its generic update; "
                "deleted %s share(s)",
                credential_id,
                len(shares),
            )
        if update_dict.get("allow_sharing") or update_dict.get(
            "allow_template_sharing"
        ):
            CredentialsService.assert_sharing_allowed(session, credential)
        if "template_private_fields" in update_dict:
            raw_fields = update_dict.pop("template_private_fields") or []
            if not isinstance(raw_fields, list) or not all(
                isinstance(f, str) for f in raw_fields
            ):
                raise ValueError("template_private_fields must be a list of strings")
            credential.template_private_fields = list(raw_fields)
        if "credential_data" in update_dict:
            data_payload = update_dict["credential_data"] or {}
            # An ``agent_api`` **external key**'s value is stripped from
            # ``GET /credentials/{id}/with-data`` (plan D4), so the generic edit
            # form necessarily round-trips a payload with no ``token``. This
            # write replaces the encrypted blob wholesale, which would silently
            # destroy the only stored copy of a key that keeps authenticating at
            # the proxy — renaming a key would quietly make it unrevealable
            # forever. Always keep the stored value: an incoming `token` is
            # ignored, a key's value changes only through
            # AgentApiKeyService.rotate_key (which writes it directly).
            if isinstance(data_payload, dict):
                from app.services.agent_api.agent_api_key_service import (
                    AgentApiKeyService,
                )

                if AgentApiKeyService.is_external_key_credential(
                    session=session,
                    credential_id=credential_id,
                    credential_type=credential.type,
                ):
                    stored_token = CredentialsService.decrypt_credential_data(
                        session=session, credential=credential
                    ).get("token")
                    data_payload = {
                        key: value
                        for key, value in data_payload.items()
                        if key != "token"
                    }
                    if stored_token:
                        data_payload["token"] = stored_token
            if isinstance(data_payload, dict) and credential.type == CredentialType.OAUTH2_APP:
                data_payload = CredentialsService._apply_oauth_app_update(
                    session, credential, data_payload
                )
            # Server-owned fields (minted by a consent flow, refreshed
            # server-side, never typed) are carried forward from the stored
            # blob, stored values winning, so a save made from a stale dialog
            # or a partial API payload cannot drop or roll them back. See
            # apply_server_owned_fields for the per-type field sets.
            if (
                isinstance(data_payload, dict)
                and credential.type.value
                in CredentialsService.SERVER_OWNED_FIELD_TYPES
            ):
                stored = CredentialsService.decrypt_credential_data(
                    session=session, credential=credential
                )
                data_payload = CredentialsService.apply_server_owned_fields(
                    credential_type=credential.type.value,
                    stored=stored,
                    payload=data_payload,
                )
            # A ``file`` credential: validate and normalise (D2/D4), carrying
            # the stored content forward on a metadata edit, then refuse a
            # growing replace that would take a linked agent over the total
            # cap (D11). Raises before anything is written.
            # An empty or null payload on a file that has stored content is
            # "untouched" (a PUT without ``content_base64`` keeps the stored
            # content); on an empty draft it stays an empty draft.
            stored_file: dict = {}
            if credential.type == CredentialType.FILE:
                # Lock the row and read the stored blob fresh, so a concurrent
                # replace or attach of this credential is serialised (D11).
                stored_file = CredentialsService._lock_file_credential_data(
                    session, credential.id
                )
            if credential.type == CredentialType.FILE and (
                data_payload or stored_file.get("content_base64")
            ):
                is_replace = isinstance(data_payload, dict) and (
                    "content_base64" in data_payload
                )
                data_payload = CredentialsService.prepare_file_credential_data(
                    data_payload, stored_file
                )
                if is_replace:
                    CredentialsService._assert_file_replace_fits(
                        session,
                        credential=credential,
                        new_size=data_payload["size"],
                        stored_size=CredentialsService.file_credential_size(stored_file),
                    )
            # api_token: validate and normalise after the server-owned
            # carry-forward, so placeholders in the template may name a
            # declared field. Raises ApiTokenDataError before anything is
            # written.
            if (
                credential.type == CredentialType.API_TOKEN
                and isinstance(data_payload, dict)
                and data_payload
            ):
                data_payload = api_token_auth.validate_api_token_data(data_payload)
            encrypted_data = encrypt_field(json.dumps(data_payload))
            update_dict.pop("credential_data")
            credential.encrypted_data = encrypted_data
            # Phase 4 install setup gate: a placeholder Credential becomes
            # "real" the moment the saved data passes the per-type
            # completeness check. ``check_credential_completeness`` honours
            # the same required-field map the rest of the platform uses, so
            # template-materialised credentials (where the publisher's
            # non-private fields are pre-filled) only flip out of placeholder
            # mode once the installer supplies the missing private fields.
            if credential.is_placeholder and isinstance(data_payload, dict):
                completeness = CredentialsService.check_credential_completeness(
                    credential_type=credential.type.value,
                    credential_data=data_payload,
                )
                if completeness == "complete":
                    credential.is_placeholder = False
        credential.sqlmodel_update(update_dict)
        # After the posted fields, so a posted custom service_uri wins.
        CredentialsService.fill_service_uri_from_app(
            session, credential, previous_app_id
        )
        session.add(credential)
        session.commit()
        session.refresh(credential)

        await CredentialsService.unlink_credential_from_revoked_recipients(
            session=session,
            credential_id=credential_id,
            recipient_user_ids=revoked_recipient_ids,
        )
        if reuse_was_on and not credential.allow_bundle_reuse:
            # Re-use off: every re-share a recipient made through their own
            # bundle or skill goes, and so does whatever rode on it.
            from app.services.credentials.credential_reshare_service import (
                CredentialReshareService,
            )

            await CredentialReshareService.release_all(session, credential_id)

        # Trigger sync to affected agent environments
        await CredentialsService.event_credential_updated(
            session=session,
            credential_id=credential_id
        )

        return credential

    @staticmethod
    def _apply_bundle_reuse_rules(
        session: Session, credential: Credential, update_dict: dict
    ) -> None:
        """Validate and normalise ``allow_bundle_reuse`` in an owner update.

        Turning it on requires sharing (stored or in the same update) and a
        re-usable credential (``credential_reuse_policy``). Turning sharing
        off clears it (D2): a later sharing-on must not silently restore
        third-party redistribution. Mutates ``update_dict``.
        """
        from app.services.credentials.credential_reuse_policy import (
            is_reusable_type,
        )

        sharing_after = update_dict.get("allow_sharing", credential.allow_sharing)
        if update_dict.get("allow_bundle_reuse") is True:
            if not sharing_after:
                raise ValueError(
                    "Allow sharing before allowing re-use inside bundles."
                )
            if not is_reusable_type(session, credential):
                raise ValueError(
                    "Only agent API connections can be re-used inside bundles."
                )
        if not sharing_after:
            update_dict["allow_bundle_reuse"] = False

    @staticmethod
    def assert_sharing_allowed(session: Session, credential: Credential) -> None:
        """Reject making a credential shareable when it must never be shared.

        Covers BOTH distribution channels — direct ``allow_sharing`` and
        ``allow_template_sharing`` (which copies the non-private
        ``credential_data`` fields into a published bundle revision, i.e. hands
        the value to every installer).

        One such credential: an ``agent_api`` **external key** (plan
        D4). A key is bound to one platform user's identity, so sharing it means
        "here, act as user X" — a footgun with no legitimate use. Cross-user
        access to a producer's API is what the scope grant is for.

        The other is a user's sign-in to a plugin's MCP server.

        Raises ``ValueError`` (the update paths' existing failure currency).
        """
        if is_plugin_sign_in(session, credential):
            raise ValueError(
                "A sign-in to a plugin's MCP server is yours alone and can't be "
                "shared."
            )
        if credential.type != CredentialType.AGENT_API:
            return
        from app.services.agent_api.agent_api_token_service import (
            AgentApiTokenService,
        )

        if AgentApiTokenService.is_restricted_agent_api_credential(
            session, credential.id
        ):
            raise ValueError(
                "External API keys cannot be shared — they are bound to one "
                "user's identity. Issue a separate key, or grant that user "
                "scopes on the producer instead."
            )

    @staticmethod
    def get_deletion_impact(
        session: Session,
        credential_id: uuid.UUID,
        requester_id: uuid.UUID,
    ) -> "CredentialDeletionImpact":
        """Classify the blast radius of deleting a credential.

        Composes four existing signals — affected agents
        (:meth:`get_affected_agents`), direct ``CredentialShare`` count,
        bundle PBP usages (:meth:`list_bundle_usages` filtered to
        ``provided_by == "publisher"``) and catalog skill PBP usages
        (``SkillCredentialRequirements.publisher_usages_of_credential``) — into
        a graduated tier:

        - Tier 0 (self-only): only own agents; no shares; no PBP published-bundle
          or published-skill usage with a foreign install.
        - Tier 1 (direct shares): shares exist but no Tier-2 condition.
        - Tier 2 (PBP in a published bundle with ≥1 active foreign install, or
          PBP in a published catalog skill with ≥1 distinct foreign agent that
          links the credential and installs one of those revisions, or ≥1
          person holding a share who recorded a Cinna Desktop install of one
          of those packages).

        Owner-only: raises ``ValueError("Credential not found")`` when the
        credential does not exist OR the requester is not the owner — matching
        :meth:`list_bundle_usages` so we don't leak credential existence.
        """
        from app.models import (
            CredentialAffectedAgent,
            CredentialDeletionImpact,
        )

        credential = session.get(Credential, credential_id)
        if not credential or credential.owner_id != requester_id:
            raise ValueError("Credential not found")

        # Own agents that link this credential.
        affected_agent_ids = CredentialsService.get_affected_agents(
            session, credential_id
        )
        affected_own_agents: list[CredentialAffectedAgent] = []
        if affected_agent_ids:
            agent_rows = session.exec(
                select(Agent.id, Agent.name, Agent.ui_color_preset).where(
                    Agent.id.in_(affected_agent_ids),
                    Agent.owner_id == requester_id,
                )
            ).all()
            affected_own_agents = [
                CredentialAffectedAgent(
                    id=agent_id, name=name, ui_color_preset=ui_color_preset
                )
                for agent_id, name, ui_color_preset in agent_rows
            ]

        # Direct shares granted to other users.
        from app.services.credentials.credential_share_service import (
            CredentialShareService,
        )

        direct_share_count = CredentialShareService.get_share_count_for_credential(
            session=session, credential_id=credential_id
        )
        # Group shares (user groups) reach members just like direct shares.
        group_share_count = CredentialShareService.get_group_share_count_for_credential(
            session, credential_id
        )
        group_member_count = (
            CredentialShareService.get_group_member_count_for_credential(
                session, credential_id
            )
            if group_share_count
            else 0
        )

        # All bundle usages (any provisioning mode) for this credential. The
        # full list is returned informationally; the PBP subset drives the
        # Tier-2 block below.
        all_usages = CredentialsService.list_bundle_usages(
            session=session,
            credential_id=credential_id,
            requester_id=requester_id,
        )
        bundle_pbp_usages = [
            usage for usage in all_usages if usage.provided_by == "publisher"
        ]

        # Active foreign installs of the PBP bundle(s) that link this
        # credential. We MUST scope to the PBP bundle uuids — not just "any
        # foreign agent linking this credential" — because direct-share
        # recipients also link the publisher's live row to their own agents
        # (see ``link_credential_to_agent``). Counting those would conflate
        # share-linkers with genuine bundle installs and could over-block at
        # Tier 2. Joining through ``Agent.bundle_uuid IN (<pbp bundle uuids>)``
        # restricts the count to real PBP bundle installs, matching the UI copy.
        pbp_bundle_uuids = [usage.bundle_uuid for usage in bundle_pbp_usages]
        active_install_count = 0
        if pbp_bundle_uuids:
            active_install_count = session.exec(
                select(func_sql.count())
                .select_from(AgentCredentialLink)
                .join(Agent, Agent.id == AgentCredentialLink.agent_id)
                .where(
                    AgentCredentialLink.credential_id == credential_id,
                    Agent.is_publisher_install == False,  # noqa: E712
                    Agent.owner_id != requester_id,
                    Agent.bundle_uuid.in_(pbp_bundle_uuids),
                )
            ).one()

        # The same block for catalog skills: the requester's packages whose
        # revisions freeze this credential as publisher-provided, and the
        # distinct foreign agents that link it through an install of one of
        # those packages. Scoped by install for the same reason as above — a
        # direct-share recipient linking the credential is not an install —
        # but at package granularity, because an installer who upgraded past
        # the providing revision keeps the link (see the helper's comment).
        from app.models.plugins.llm_plugin import AgentPluginLink, PluginSource
        from app.services.skills.skill_credential_requirements import (
            SkillCredentialRequirements,
        )

        skill_pbp_usages, skill_revision_ids = (
            SkillCredentialRequirements.publisher_usages_of_credential(
                session,
                credential_id=credential_id,
                # Any publisher: a recipient's skill may re-use the connection.
                publisher_user_id=None,
            )
        )
        active_skill_install_count = 0
        if skill_revision_ids:
            active_skill_install_count = session.exec(
                select(func_sql.count(func_sql.distinct(Agent.id)))
                .select_from(AgentCredentialLink)
                .join(Agent, Agent.id == AgentCredentialLink.agent_id)
                .where(
                    AgentCredentialLink.credential_id == credential_id,
                    Agent.owner_id != requester_id,
                    select(AgentPluginLink.id)
                    .where(
                        AgentPluginLink.agent_id == Agent.id,
                        AgentPluginLink.source == PluginSource.catalog,
                        AgentPluginLink.skill_package_revision_id.in_(
                            skill_revision_ids
                        ),
                    )
                    .exists(),
                )
            ).one()

        # The same block for skills installed on Cinna Desktop: people holding
        # a share of this credential (any source — a direct-share holder who
        # installed the skill uses it just the same) and a recorded local
        # install of one of those packages. ``local_install_share_count`` is
        # the shares provision-local made, which turning sharing off removes.
        share_rows = session.exec(
            select(CredentialShare.shared_with_user_id, CredentialShare.source).where(
                CredentialShare.credential_id == credential_id
            )
        ).all()
        local_install_share_count = sum(
            1
            for _, source in share_rows
            if source == SHARE_SOURCE_SKILL_LOCAL_INSTALL
        )
        local_installs = CredentialShareService.local_skill_installs(
            session,
            skill_usages=skill_pbp_usages,
            user_ids=[user_id for user_id, _ in share_rows],
        )
        active_local_skill_install_count = len({row.user_id for row in local_installs})
        locally_installed = {row.item_uuid for row in local_installs}
        local_install_skill_usages = [
            usage
            for usage in skill_pbp_usages
            if usage.package_uuid in locally_installed
        ]

        if (
            (bundle_pbp_usages and active_install_count > 0)
            or (skill_pbp_usages and active_skill_install_count > 0)
            or active_local_skill_install_count > 0
        ):
            tier = 2
        elif direct_share_count > 0 or group_share_count > 0:
            tier = 1
        else:
            tier = 0

        return CredentialDeletionImpact(
            tier=tier,
            affected_own_agents=affected_own_agents,
            direct_share_count=direct_share_count,
            group_share_count=group_share_count,
            group_member_count=group_member_count,
            bundle_usages=all_usages,
            bundle_pbp_usages=bundle_pbp_usages,
            active_install_count=active_install_count,
            skill_pbp_usages=skill_pbp_usages,
            active_skill_install_count=active_skill_install_count,
            local_install_share_count=local_install_share_count,
            active_local_skill_install_count=active_local_skill_install_count,
            local_install_skill_usages=local_install_skill_usages,
        )

    @staticmethod
    async def delete_credential(
        session: Session,
        credential_id: uuid.UUID,
        owner_id: uuid.UUID,
        is_superuser: bool = False,
        force: bool = False,
    ):
        """
        Delete a credential with authorization checks.

        This will trigger automatic sync to all running environments of agents
        that had this credential linked.

        Args:
            session: Database session
            credential_id: Credential ID to delete
            owner_id: User ID making the request
            is_superuser: Whether the user is a superuser
            force: When True, bypass the Tier 2 deletion-impact block (the
                owner explicitly accepts breaking other users' bundle installs)

        Raises:
            ValueError: If credential not found or permission denied
            CredentialInUseError: If the credential is publisher-provided in a
                published bundle with active foreign installs and ``force`` is
                False (the route maps this to HTTP 409)
        """
        # Verify credential exists and user owns it
        # Credentials are always private - only owner can access
        credential = session.get(Credential, credential_id)
        if not credential:
            raise ValueError("Credential not found")
        if credential.owner_id != owner_id:
            raise ValueError("Not enough permissions")

        # Blast-radius gate: block Tier 2 deletions (PBP in a published bundle
        # with ≥1 active foreign install) unless the owner forces it.
        if not force:
            impact = CredentialsService.get_deletion_impact(
                session=session,
                credential_id=credential_id,
                requester_id=owner_id,
            )
            if impact.tier == 2:
                raise CredentialInUseError(impact)

        # Get affected agents BEFORE deletion (links will be cascade deleted)
        affected_agent_ids = CredentialsService.get_affected_agents(session, credential_id)

        # An issued agent_api key: the recipient deleting their copy is how a
        # key ends for good (the token row cascades). Audit it on the issuer's
        # account while the token row still exists.
        if credential.type == CredentialType.AGENT_API:
            from app.services.agent_api.agent_api_key_service import (
                AgentApiKeyService,
            )

            await AgentApiKeyService.on_holder_delete(session, credential)

        # Delete credential
        session.delete(credential)
        session.commit()

        # Trigger sync to affected agent environments
        if affected_agent_ids:
            await CredentialsService.event_credential_deleted(
                session=session,
                credential_id=credential_id,
                agent_ids=affected_agent_ids
            )

    @staticmethod
    def _is_agent2agent_mcp_provider(
        session: Session, credential: Credential
    ) -> bool:
        """
        True iff ``credential`` is an *agent2agent* ``mcp_provider`` connection.

        This is the single distinguishing test for every agent2agent-only
        behavior (Fix 4 auto-cleanup, Fix 5 one-per-pair). The encrypted blob is
        decrypted ONLY for ``MCP_PROVIDER`` rows so we never pay the decrypt cost
        on other credential types. External/manual mcp_provider credentials
        (``auth_mode`` in ``none`` / ``fixed_token`` / ``oauth_dcr``) return False
        and are left completely unaffected.
        """
        if credential.type != CredentialType.MCP_PROVIDER:
            return False
        try:
            data = CredentialsService.decrypt_credential_data(
                session=session, credential=credential
            )
        except Exception:
            # A blob we cannot decrypt is not safe to auto-delete; treat as
            # non-agent2agent so the gates become no-ops.
            return False
        return data.get("auth_mode") == "agent2agent"

    @staticmethod
    async def _delete_credential_internal(
        session: Session,
        credential: Credential,
        affected_agent_ids: list[uuid.UUID] | None = None,
    ) -> None:
        """
        Delete a credential bypassing the blast-radius (deletion-impact) gate.

        This is the auto-disconnect path for agent2agent ``mcp_provider``
        credentials (Fix 4): the connector owner is not necessarily the credential
        owner, and auto-delete-on-disconnect is the *intended* lifecycle for a dead
        pair connection — so the gate that protects shared/published credentials
        from accidental manual deletion does not apply.

        Mirrors the tail of ``delete_credential``: collect affected agents BEFORE
        the row (and its cascading ``AgentCredentialLink`` / bound ``MCPToken``)
        is removed, delete + commit, then fire the env-sync event so the dead MCP
        server drops out of each consumer's ``user_mcp.json`` on the next sync.

        ``affected_agent_ids`` may be supplied by callers that have already removed
        the credential's ``AgentCredentialLink`` rows (e.g. the unlink-delete path,
        which deletes the consumer link before reaching here). In that case a
        post-delete re-query would miss the just-removed consumer, so the caller
        passes the agents captured BEFORE the link delete. When ``None`` the
        affected agents are resolved from the surviving links (connector-delete
        path, where the links are still intact at this point).
        """
        credential_id = credential.id
        if affected_agent_ids is None:
            affected_agent_ids = CredentialsService.get_affected_agents(
                session, credential_id
            )
        session.delete(credential)
        session.commit()
        if affected_agent_ids:
            await CredentialsService.event_credential_deleted(
                session=session,
                credential_id=credential_id,
                agent_ids=affected_agent_ids,
            )

    @staticmethod
    def get_credential_with_data(
        session: Session,
        credential_id: uuid.UUID,
        owner_id: uuid.UUID,
        is_superuser: bool = False
    ) -> dict:
        """
        Get credential with decrypted data and authorization checks.

        Args:
            session: Database session
            credential_id: Credential ID
            owner_id: User ID making the request
            is_superuser: Whether the user is a superuser

        Returns:
            Dictionary with credential data including decrypted credential_data

        Raises:
            ValueError: If credential not found or permission denied
        """
        # Verify credential exists and user owns it
        # Credentials are always private - only owner can access
        credential = session.get(Credential, credential_id)
        if not credential:
            raise ValueError("Credential not found")
        if credential.owner_id != owner_id:
            raise ValueError("Not enough permissions")

        # Decrypt the credential data
        credential_data = CredentialsService.decrypt_credential_data(
            session=session,
            credential=credential
        )
        if is_plugin_sign_in(session, credential):
            # Only Cinna ever uses these.
            for key in ("token", "oauth_refresh_token", "oauth_client_secret"):
                credential_data.pop(key, None)

        return {
            "id": credential.id,
            "name": credential.name,
            "type": credential.type,
            "notes": credential.notes,
            "allow_sharing": credential.allow_sharing,
            "allow_local_use": credential.allow_local_use,
            "allow_template_sharing": credential.allow_template_sharing,
            "allow_bundle_reuse": credential.allow_bundle_reuse,
            "service_uri": credential.service_uri,
            "template_private_fields": list(credential.template_private_fields or []),
            "owner_id": credential.owner_id,
            "user_workspace_id": credential.user_workspace_id,
            # Per-mode applicability (MCP_PROVIDER); without these the response
            # falls back to the model defaults (True/True) and the detail-view
            # toggles never reflect a saved disable.
            "mcp_mode_conversation": credential.mcp_mode_conversation,
            "mcp_mode_building": credential.mcp_mode_building,
            "credential_data": credential_data
        }

    @staticmethod
    def find_slot_match(
        session: Session,
        *,
        user_id: uuid.UUID,
        credential_type: CredentialType,
        service_uri: str,
    ) -> Credential | None:
        """Find the user's credential that carries a slot (``service_uri``).

        Owned credentials first, then credentials shared with the user
        through ``CredentialShare``; within each tier the newest (descending
        ``id``) wins. Placeholders are candidates on purpose: a slot
        placeholder left by an earlier install is reused instead of
        duplicated (I9). An empty ``service_uri`` never matches.

        This is tier 0 of :meth:`find_match_for_spec`, and the only tier
        ``CredentialProvisioner`` auto-links through (D3) — the name and
        type-only tiers stay suggestion-only.
        """
        from app.models.credentials.credential_share import CredentialShare

        if not service_uri:
            return None

        owned_uri_stmt = (
            select(Credential)
            .where(
                Credential.owner_id == user_id,
                Credential.type == credential_type,
                Credential.service_uri == service_uri,
                col(Credential.id).not_in(plugin_sign_in_ids()),
            )
            .order_by(Credential.id.desc())
        )
        owned_uri_match = session.exec(owned_uri_stmt).first()
        if owned_uri_match is not None:
            return owned_uri_match

        from app.services.credentials.credential_share_service import (
            CredentialShareService,
        )

        # Direct or group share (user groups): the subquery unions both.
        shared_uri_stmt = (
            select(Credential)
            .where(
                col(Credential.id).in_(
                    CredentialShareService.shared_credential_ids_subquery(user_id)
                ),
                Credential.type == credential_type,
                Credential.service_uri == service_uri,
            )
            .order_by(Credential.id.desc())
        )
        return session.exec(shared_uri_stmt).first()

    @staticmethod
    def find_match_for_spec(
        session: Session,
        user_id: uuid.UUID,
        name: str,
        credential_type: str,
        *,
        fall_back_to_type_only: bool = True,
        template_data: dict | None = None,
        template_private_fields: list[str] | None = None,
        service_uri: str | None = None,
    ) -> Credential | None:
        """Suggest an existing credential matching the spec for the user.

        Used by ``CatalogService.build_install_context`` to populate
        ``suggested_credential_id`` on each spec on the install screen.
        Suggestion-only — never auto-commits.

        Match precedence:
          0a. ``service_uri`` tier — owned: when ``service_uri`` is a
              non-empty string, ``owner_id == user_id``, exact type match,
              and ``Credential.service_uri == service_uri``. Returns the
              newest by descending ``id``.
          0b. ``service_uri`` tier — shared: same predicate joined through
              ``CredentialShare`` (``shared_with_user_id == user_id``).
          Both 0a and 0b are delegated to :meth:`find_slot_match`.

          The ``service_uri`` tier runs FIRST and short-circuits — even on
          the PBT path (``template_data is not None``). A slot-id match wins
          over name matching and over PBT value-anchoring (OQ1, resolved
          YES): the publisher explicitly stamped both the spec and each
          per-user token with the same ``service_uri``, so it is the
          stronger, intentional signal. The token value still gates access
          server-side at runtime (I2). When ``service_uri`` is ``None`` or
          empty, the function is byte-for-byte equivalent to its prior
          behavior (I5) and falls through to the tiers below.

        Default / PBU path (``template_data is None``):
          1. Owned + case-insensitive name match + exact type match.
          2. Shared + case-insensitive name match + exact type match.
          3. Type-only fallback (when ``fall_back_to_type_only=True``): if
             the user has exactly one owned credential of the matching type
             we return it. Two or more type matches return ``None`` so the
             UI shows the manual dropdown instead of guessing.

        The type-only tier is intentionally owned-only — picking an
        ambiguous shared credential by type alone would be too aggressive.
        Within each tier we order by descending ``id`` (a proxy for most
        recent, since ``Credential`` has no ``updated_at`` column) but
        the unique-match rule for the type-only tier short-circuits that.

        PBT-strict path (``template_data is not None``):
          Same owned-then-shared name+type lookup, but each candidate's
          decrypted ``credential_data`` (with ``template_private_fields``
          stripped) must exactly equal ``template_data`` (also stripped
          of those private keys for symmetry). The type-only fallback is
          disabled — a value-anchored match is required, so an ambiguous
          type-only hit must not silently auto-link a user credential
          pointing at a different URL/database than the publisher's
          template specifies. Candidates whose data fails to decrypt are
          skipped rather than raising. NOTE: the ``service_uri`` tier above
          takes precedence over this value-anchor check (OQ1).

        Returns ``None`` when no match is found.
        """
        from app.models.credentials.credential import CredentialType
        from app.models.credentials.credential_share import CredentialShare

        # Spec ``credential_type`` arrives as a raw string from the
        # revision JSON; map it to the enum so the comparison hits the
        # indexed column. Bail out early on unknown types — no match is
        # possible.
        try:
            type_enum = CredentialType(credential_type)
        except ValueError:
            return None

        # ── Tier 0: service_uri (audience/slot id) ──────────────────────
        # Top precedence and short-circuiting — even for PBT (OQ1). Only
        # engaged when service_uri is a non-empty string; otherwise the
        # legacy tiers below run unchanged (I5).
        if service_uri:
            slot_match = CredentialsService.find_slot_match(
                session,
                user_id=user_id,
                credential_type=type_enum,
                service_uri=service_uri,
            )
            if slot_match is not None:
                return slot_match
            # No service_uri match → fall through to the legacy tiers.

        pbt_strict = template_data is not None
        private_keys = set(template_private_fields or [])
        spec_stripped = {
            k: v for k, v in (template_data or {}).items() if k not in private_keys
        }

        def _matches_template_data(candidate: Credential) -> bool:
            try:
                data = CredentialsService.decrypt_credential_data(
                    session=session, credential=candidate
                )
            except Exception:
                return False
            candidate_stripped = {
                k: v for k, v in data.items() if k not in private_keys
            }
            return candidate_stripped == spec_stripped

        # Owned credentials first (preferred tier).
        owned_stmt = (
            select(Credential)
            .where(
                Credential.owner_id == user_id,
                Credential.type == type_enum,
                func_sql.lower(Credential.name) == name.lower(),
                col(Credential.id).not_in(plugin_sign_in_ids()),
            )
            .order_by(Credential.id.desc())
        )
        if pbt_strict:
            for candidate in session.exec(owned_stmt).all():
                if _matches_template_data(candidate):
                    return candidate
        else:
            owned_match = session.exec(owned_stmt).first()
            if owned_match is not None:
                return owned_match

        # Shared credentials (fallback tier): direct or group share.
        from app.services.credentials.credential_share_service import (
            CredentialShareService,
        )

        shared_stmt = (
            select(Credential)
            .where(
                col(Credential.id).in_(
                    CredentialShareService.shared_credential_ids_subquery(user_id)
                ),
                Credential.type == type_enum,
                func_sql.lower(Credential.name) == name.lower(),
            )
            .order_by(Credential.id.desc())
        )
        if pbt_strict:
            for candidate in session.exec(shared_stmt).all():
                if _matches_template_data(candidate):
                    return candidate
            # Skip type-only fallback for PBT — value-anchored match required.
            return None
        else:
            shared_match = session.exec(shared_stmt).first()
            if shared_match is not None:
                return shared_match

        if not fall_back_to_type_only:
            return None

        # Type-only fallback — owned credentials only, unique-match required.
        type_only_stmt = (
            select(Credential)
            .where(
                Credential.owner_id == user_id,
                Credential.type == type_enum,
                col(Credential.id).not_in(plugin_sign_in_ids()),
            )
            .order_by(Credential.id.desc())
            .limit(2)
        )
        type_only_matches = list(session.exec(type_only_stmt).all())
        if len(type_only_matches) == 1:
            return type_only_matches[0]
        return None

    @staticmethod
    def get_agent_credentials(
        session: Session,
        agent_id: uuid.UUID
    ) -> list[Credential]:
        """
        Get all credentials linked to an agent.

        Args:
            session: Database session
            agent_id: Agent ID

        Returns:
            List of Credential models
        """
        statement = (
            select(Credential)
            .join(AgentCredentialLink)
            .where(AgentCredentialLink.agent_id == agent_id)
        )
        return list(session.exec(statement).all())

    @staticmethod
    async def link_credential_to_agent(
        session: Session,
        agent_id: uuid.UUID,
        credential_id: uuid.UUID,
        owner_id: uuid.UUID,
        is_superuser: bool = False
    ):
        """
        Link a credential to an agent with authorization checks.

        Users can link credentials they own OR credentials shared with them.

        Args:
            session: Database session
            agent_id: Agent ID
            credential_id: Credential ID
            owner_id: User ID making the request
            is_superuser: Whether the user is a superuser

        Raises:
            ValueError: If agent or credential not found, or permission denied
        """
        from app.services.credentials.credential_share_service import CredentialShareService

        # Verify agent exists and user owns it
        agent = session.get(Agent, agent_id)
        if not agent:
            raise ValueError("Agent not found")
        if not is_superuser and agent.owner_id != owner_id:
            raise ValueError("Not enough permissions to access this agent")

        # Verify credential exists and user can access it (owns it OR has share)
        credential = session.get(Credential, credential_id)
        if not credential:
            raise ValueError("Credential not found")
        if not CredentialShareService.can_user_access_credential(session, credential_id, owner_id):
            raise ValueError("Not enough permissions to access this credential")
        if is_plugin_sign_in(session, credential):
            raise ValueError(
                "This is a sign-in to a plugin's MCP server. It can't be added "
                "to an agent: the agents that have the plugin use it already."
            )

        # Agent2agent one-per-pair binding (Fix 5). Only mcp_provider rows are
        # candidates; the cheap column check handles the mismatch case without any
        # decryption, and we decrypt (via the shared helper) ONLY to confirm the
        # agent2agent flavor before binding a floating connection. External/manual
        # mcp_provider and every other credential type are untouched here — freely
        # linkable / relinkable / shareable.
        if credential.type == CredentialType.MCP_PROVIDER:
            if (
                credential.mcp_consumer_agent_id is not None
                and credential.mcp_consumer_agent_id != agent_id
            ):
                raise ValueError(
                    "This agent-to-agent MCP connection is bound to a different "
                    "agent and cannot be linked elsewhere."
                )
            if (
                credential.mcp_consumer_agent_id is None
                and CredentialsService._is_agent2agent_mcp_provider(
                    session, credential
                )
            ):
                # Floating agent2agent connection (connected without a consumer):
                # the first link establishes the pair so the consumer column is
                # always set for a linked agent2agent credential.
                credential.mcp_consumer_agent_id = agent_id
                session.add(credential)
                session.commit()

        # Link credential to agent (idempotent)
        existing_link = session.exec(
            select(AgentCredentialLink).where(
                AgentCredentialLink.agent_id == agent_id,
                AgentCredentialLink.credential_id == credential_id,
            )
        ).first()
        if not existing_link:
            if credential.type == CredentialType.FILE:
                # D11: lock the credential (serialises a concurrent replace
                # of it) and then the agent (serialises concurrent attaches
                # to it), read the size under the lock, and refuse a link
                # that takes the agent over the secret-file total.
                locked_data = CredentialsService._lock_file_credential_data(
                    session, credential.id
                )
                session.exec(
                    select(Agent).where(Agent.id == agent_id).with_for_update()
                ).first()
                total_error = CredentialsService.check_file_credentials_total(
                    session,
                    credential=credential,
                    agent_ids=[agent_id],
                    new_size=CredentialsService.file_credential_size(locked_data),
                )
                if total_error is not None:
                    session.rollback()
                    raise total_error
            session.add(AgentCredentialLink(agent_id=agent_id, credential_id=credential_id))
            session.commit()

        # Sync to running environments
        await CredentialsService.event_credential_shared(
            session=session,
            agent_id=agent_id,
            credential_id=credential_id
        )

    @staticmethod
    async def unlink_credential_from_revoked_recipients(
        session: Session,
        credential_id: uuid.UUID,
        recipient_user_ids: list[uuid.UUID],
        *,
        _seen: set[uuid.UUID] | None = None,
    ) -> list[uuid.UUID]:
        """
        Drop a revoked recipient's links to a credential and re-sync their envs.

        A share is the recipient's *right* to use the credential, but nothing
        else re-checks it: ``get_agent_credentials`` joins ``AgentCredentialLink``
        alone, so an agent linked to a credential keeps receiving its value into
        every running container for as long as the link exists. Deleting the
        share row without deleting those links leaves the recipient's containers
        holding a working secret indefinitely — the credential page says access
        is gone while the container disagrees. So revocation deletes the links
        too, then syncs, which rewrites ``credentials.json`` (and the ssh_keys
        bundle) without the credential.

        The owner's own links are never touched: only agents owned by one of
        ``recipient_user_ids`` are considered.

        Args:
            session: Database session
            credential_id: The credential whose shares were revoked
            recipient_user_ids: Users who just lost their share

        Returns:
            The agent ids that were unlinked (already synced).
        """
        recipient_ids = {uid for uid in recipient_user_ids if uid is not None}
        if not recipient_ids:
            return []
        # Loss of access is computed, not assumed (user groups D8): a recipient
        # who still owns the credential, holds a direct share or belongs to a
        # group it is shared with keeps their links. Callers commit first, so
        # this sees the post-revocation state.
        from app.services.credentials.credential_share_service import (
            CredentialShareService,
        )

        # Re-sharing is one level deep: a recipient who no longer reaches the
        # credential through its owner (owner share or group) loses the
        # re-shares they made through their own bundles and skills, even when
        # someone else's re-share still keeps their own access (D6). Before
        # the links early exit: a re-sharer with no agent of their own still
        # cascades.
        from app.services.credentials.credential_reshare_service import (
            CredentialReshareService,
        )

        credential = session.get(Credential, credential_id)
        if credential is not None:
            unrooted = recipient_ids - CredentialShareService._owner_rooted_users(
                session, credential, recipient_ids
            )
            await CredentialReshareService.release_by_sharers(
                session, credential_id, unrooted, _seen=_seen
            )

        recipient_ids = CredentialShareService.users_without_access(
            session, credential_id, recipient_ids
        )
        if not recipient_ids:
            return []

        links = session.exec(
            select(AgentCredentialLink)
            .join(Agent, Agent.id == AgentCredentialLink.agent_id)
            .where(
                AgentCredentialLink.credential_id == credential_id,
                Agent.owner_id.in_(recipient_ids),
            )
        ).all()
        if not links:
            return []

        agent_ids = [link.agent_id for link in links]
        for link in links:
            session.delete(link)
        session.flush()
        # A bundle install that loses the credential its bundle provides as
        # publisher gets a placeholder for that slot, as on an install where
        # the publisher could not provide it — the agent shows "needs
        # credential" instead of silently missing it. The next update
        # swaps it back when the publisher may provide again.
        from app.services.credentials.credential_provisioner import (
            CredentialProvisioner,
        )

        for agent_id in set(agent_ids):
            agent = session.get(Agent, agent_id)
            if agent is not None:
                CredentialProvisioner.placeholder_released_publisher_slots(
                    session, agent=agent, credential_id=credential_id
                )
        session.commit()

        logger.info(
            f"Credential {credential_id} unlinked from {len(agent_ids)} agent(s) "
            f"of {len(recipient_ids)} revoked recipient(s)"
        )

        for agent_id in agent_ids:
            await CredentialsService.event_credential_unshared(
                session=session,
                agent_id=agent_id,
                credential_id=credential_id,
            )
        return agent_ids

    @staticmethod
    async def unlink_credential_from_agent(
        session: Session,
        agent_id: uuid.UUID,
        credential_id: uuid.UUID,
        owner_id: uuid.UUID,
        is_superuser: bool = False
    ):
        """
        Unlink a credential from an agent with authorization checks.

        Args:
            session: Database session
            agent_id: Agent ID
            credential_id: Credential ID
            owner_id: User ID making the request
            is_superuser: Whether the user is a superuser

        Raises:
            ValueError: If agent not found or permission denied
        """
        # Verify agent exists and user owns it
        agent = session.get(Agent, agent_id)
        if not agent:
            raise ValueError("Agent not found")
        if not is_superuser and agent.owner_id != owner_id:
            raise ValueError("Not enough permissions to access this agent")

        # Capture the agents affected by this credential BEFORE removing the link.
        # On the agent2agent auto-delete path (below) the link is gone by the time
        # we delete the credential, so a post-delete re-query of AgentCredentialLink
        # would miss the just-unlinked consumer and skip its env-sync entirely —
        # leaving the now-dead MCP server in the consumer's running container until
        # some unrelated later sync. Capturing here (and always including agent_id)
        # guarantees the consumer's env-sync fires when the pair credential dies.
        affected_agent_ids = CredentialsService.get_affected_agents(
            session, credential_id
        )

        # Unlink credential from agent
        link = session.exec(
            select(AgentCredentialLink).where(
                AgentCredentialLink.agent_id == agent_id,
                AgentCredentialLink.credential_id == credential_id,
            )
        ).first()
        if link:
            session.delete(link)
            session.commit()

        # Auto-delete on disconnect (Fix 4B): an agent2agent mcp_provider
        # connection has no meaning detached from its consumer, so unlinking the
        # *bound* consumer deletes the credential (and cascade-deletes its bound
        # direct token). The cheap column check gates the decrypt: only when the
        # unlinked agent IS the recorded consumer do we confirm the agent2agent
        # flavor and delete. Any other case — a non-bound agent (extra share-link),
        # a NULL column, an external/manual mcp_provider, or any other type —
        # falls through to a plain unlink, protecting manual providers and shares.
        credential = session.get(Credential, credential_id)
        if (
            credential is not None
            and credential.mcp_consumer_agent_id == agent_id
            and CredentialsService._is_agent2agent_mcp_provider(session, credential)
        ):
            # The internal delete bypasses the blast-radius gate. Safe on this
            # consumer-owned path too: an agent2agent pair credential is created
            # with allow_sharing=False and is never bundle-published, so it can
            # never be a Tier-2 (PBP / shared) credential the gate protects.
            #
            # Pass the pre-captured affected agents (the link was deleted above, so
            # a re-query would miss the consumer). The unlinked agent_id is always
            # included so the consumer's env-sync fires even if it was somehow the
            # only link.
            sync_agent_ids = list(affected_agent_ids)
            if agent_id not in sync_agent_ids:
                sync_agent_ids.append(agent_id)
            await CredentialsService._delete_credential_internal(
                session, credential, affected_agent_ids=sync_agent_ids
            )
            return

        # Sync to running environments
        await CredentialsService.event_credential_unshared(
            session=session,
            agent_id=agent_id,
            credential_id=credential_id
        )

    # ── file credentials (D1–D4, D11) ────────────────────────────────────

    @staticmethod
    def _validated_file_credential_name(value: object) -> str:
        if (
            not isinstance(value, str)
            or value in (".", "..")
            or not _FILE_CREDENTIAL_NAME_RE.fullmatch(value)
        ):
            raise FileCredentialError("invalid_filename")
        return value

    @staticmethod
    def _validated_file_credential_mime_type(value: object) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise FileCredentialError("invalid_file_credential")
        return value

    @staticmethod
    def _decode_file_credential_content(value: object) -> bytes:
        """Strict base64 → bytes, refusing oversize before decoding (D4)."""
        if not isinstance(value, str):
            raise FileCredentialError("invalid_file_content")
        if len(value) > _FILE_CREDENTIAL_MAX_BASE64_CHARS:
            raise FileCredentialError("file_too_large")
        try:
            decoded = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            raise FileCredentialError("invalid_file_content") from None
        if not decoded:
            raise FileCredentialError("invalid_file_content")
        if len(decoded) > FILE_CREDENTIAL_MAX_BYTES:
            raise FileCredentialError("file_too_large")
        return decoded

    @staticmethod
    def prepare_file_credential_data(raw: dict, stored: dict | None) -> dict:
        """Validate and normalise a ``file`` credential's ``credential_data``.

        With ``content_base64``: a full replace; ``size`` and ``sha256`` are
        computed from the decoded bytes, client-sent values dropped (D1).
        Without it: a metadata edit; the stored content is carried forward and
        only ``filename`` / ``mime_type`` may change (D2).

        Returns ``{filename, content_base64, mime_type, size, sha256}``.

        Raises:
            FileCredentialError: with a D4 code; the message never carries content.
        """
        if not isinstance(raw, dict):
            raise FileCredentialError("invalid_file_credential")

        if "content_base64" in raw:
            decoded = CredentialsService._decode_file_credential_content(
                raw["content_base64"]
            )
            return {
                "filename": CredentialsService._validated_file_credential_name(
                    raw.get("filename")
                ),
                "content_base64": base64.b64encode(decoded).decode("ascii"),
                "mime_type": CredentialsService._validated_file_credential_mime_type(
                    raw.get("mime_type")
                ),
                "size": len(decoded),
                "sha256": hashlib.sha256(decoded).hexdigest(),
            }

        if set(raw) - _FILE_CREDENTIAL_METADATA_KEYS:
            raise FileCredentialError("invalid_file_credential")
        stored = stored or {}
        stored_content = stored.get("content_base64")
        if not stored_content:
            raise FileCredentialError("invalid_file_credential")
        # Stored blobs are always written by this helper; recomputing covers a
        # blob that somehow lacks the derived fields.
        size, sha256 = stored.get("size"), stored.get("sha256")
        if not isinstance(size, int) or not sha256:
            decoded = base64.b64decode(stored_content)
            size, sha256 = len(decoded), hashlib.sha256(decoded).hexdigest()
        return {
            "filename": CredentialsService._validated_file_credential_name(
                raw["filename"] if "filename" in raw else stored.get("filename")
            ),
            "content_base64": stored_content,
            "mime_type": CredentialsService._validated_file_credential_mime_type(
                raw["mime_type"] if "mime_type" in raw else stored.get("mime_type")
            ),
            "size": size,
            "sha256": sha256,
        }

    @staticmethod
    def _lock_file_credential_data(
        session: Session, credential_id: uuid.UUID
    ) -> dict:
        """Lock the ``Credential`` row (``FOR UPDATE``) and return its stored
        data decrypted from a fresh read, not the session's cached copy.

        Both a replace and an attach of a ``file`` credential take this lock
        first, so the D11 total check of one sees the other's commit."""
        encrypted = session.exec(
            select(Credential.encrypted_data)
            .where(Credential.id == credential_id)
            .with_for_update()
        ).one()
        return json.loads(decrypt_field(encrypted)) if encrypted else {}

    @staticmethod
    def file_credential_size(data: dict | None) -> int:
        """Decoded byte size of a stored ``file`` blob: the stored ``size``,
        else the decoded content's length; 0 for an empty draft."""
        if not data:
            return 0
        size = data.get("size")
        if isinstance(size, int) and not isinstance(size, bool):
            return size
        content = data.get("content_base64")
        if not content:
            return 0
        try:
            return len(base64.b64decode(content))
        except (binascii.Error, ValueError):
            return 0

    @staticmethod
    def check_file_credentials_total(
        session: Session,
        *,
        credential: Credential,
        agent_ids: list[uuid.UUID],
        new_size: int,
        replace: bool = False,
    ) -> FileCredentialsTotalError | None:
        """Would ``credential`` at ``new_size`` bytes take any of ``agent_ids``
        over the per-agent secret-file total (D11)? Read-only, never raises.

        For each agent, sums every *other* linked ``file`` credential's stored
        size. ``replace`` picks the message: an attach names the agent, a
        replace names only the count (a shared credential can be linked to
        another user's agents). Returns ``None`` at once for any other type or
        an empty file.
        """
        if credential.type != CredentialType.FILE or new_size <= 0 or not agent_ids:
            return None
        over: list[tuple[uuid.UUID, int]] = []
        for agent_id in agent_ids:
            others = session.exec(
                select(Credential)
                .join(
                    AgentCredentialLink,
                    col(AgentCredentialLink.credential_id) == Credential.id,
                )
                .where(
                    AgentCredentialLink.agent_id == agent_id,
                    Credential.type == CredentialType.FILE,
                    Credential.id != credential.id,
                )
            ).all()
            total = new_size + sum(
                CredentialsService.file_credential_size(
                    CredentialsService.decrypt_credential_data(session, other)
                )
                for other in others
            )
            if total > FILE_CREDENTIALS_AGENT_TOTAL_MAX_BYTES:
                over.append((agent_id, total))
        if not over:
            return None
        over_ids = [agent_id for agent_id, _ in over]
        if replace:
            message = (
                f"This file would take {len(over_ids)} linked agent(s) over the "
                "10 MB limit for secret files per agent. Detach this credential "
                "from those agents or use a smaller file."
            )
        else:
            agent_id, total = over[0]
            agent = session.get(Agent, agent_id)
            agent_name = agent.name if agent is not None else str(agent_id)
            mb = f"{total / 1_048_576:.1f}"
            message = (
                f'Secret files attached to agent "{agent_name}" would total {mb} MB; '
                "the limit is 10 MB per agent. Detach a secret file from this "
                "agent or use a smaller file."
            )
        return FileCredentialsTotalError(message, over_ids)

    @staticmethod
    def _assert_file_replace_fits(
        session: Session,
        *,
        credential: Credential,
        new_size: int,
        stored_size: int,
    ) -> None:
        """Refuse a growing replace that takes a linked agent over the total
        (D11). A shrinking or equal replace is never refused. Locks the linked
        agents' rows so a concurrent attach cannot race it."""
        if new_size <= stored_size:
            return
        agent_ids = CredentialsService.get_affected_agents(session, credential.id)
        if not agent_ids:
            return
        session.exec(
            select(Agent)
            .where(col(Agent.id).in_(agent_ids))
            .order_by(col(Agent.id))
            .with_for_update()
        ).all()
        total_error = CredentialsService.check_file_credentials_total(
            session,
            credential=credential,
            agent_ids=agent_ids,
            new_size=new_size,
            replace=True,
        )
        if total_error is not None:
            raise total_error

    @staticmethod
    def get_affected_agents(
        session: Session,
        credential_id: uuid.UUID
    ) -> list[uuid.UUID]:
        """
        Get all agent IDs that have this credential linked.

        Args:
            session: Database session
            credential_id: Credential ID

        Returns:
            List of agent UUIDs
        """
        from app.models.credentials.link_models import AgentCredentialLink

        statement = select(AgentCredentialLink.agent_id).where(
            AgentCredentialLink.credential_id == credential_id
        )
        agent_ids = session.exec(statement).all()
        return list(agent_ids)

    @staticmethod
    async def event_credential_updated(
        session: Session,
        credential_id: uuid.UUID
    ):
        """
        Event handler for when a credential is updated.

        Syncs credentials to all running environments of affected agents.

        Args:
            session: Database session
            credential_id: Updated credential ID
        """
        logger.info(f"Credential {credential_id} updated, syncing to affected agents")

        # Get all agents that use this credential
        agent_ids = CredentialsService.get_affected_agents(session, credential_id)

        if not agent_ids:
            logger.info(f"No agents using credential {credential_id}")
            return

        logger.info(f"Credential {credential_id} affects {len(agent_ids)} agent(s)")

        # Sync to each agent's running environments
        for agent_id in agent_ids:
            await CredentialsService.sync_credentials_to_agent_environments(
                session=session,
                agent_id=agent_id
            )

    @staticmethod
    async def event_credential_deleted(
        session: Session,
        credential_id: uuid.UUID,
        agent_ids: list[uuid.UUID]
    ):
        """
        Event handler for when a credential is deleted.

        Note: agent_ids must be collected BEFORE the credential is deleted
        since the links will be cascade deleted.

        Args:
            session: Database session
            credential_id: Deleted credential ID
            agent_ids: List of agent IDs that were affected (collected before deletion)
        """
        logger.info(f"Credential {credential_id} deleted, syncing to {len(agent_ids)} affected agent(s)")

        # Sync to each agent's running environments
        for agent_id in agent_ids:
            await CredentialsService.sync_credentials_to_agent_environments(
                session=session,
                agent_id=agent_id
            )

    @staticmethod
    async def event_credential_shared(
        session: Session,
        agent_id: uuid.UUID,
        credential_id: uuid.UUID
    ):
        """
        Event handler for when a credential is shared with an agent.

        Args:
            session: Database session
            agent_id: Agent ID that received the credential
            credential_id: Credential ID that was shared
        """
        logger.info(f"Credential {credential_id} shared with agent {agent_id}")

        # Sync to agent's running environments
        await CredentialsService.sync_credentials_to_agent_environments(
            session=session,
            agent_id=agent_id
        )

    @staticmethod
    async def event_credential_unshared(
        session: Session,
        agent_id: uuid.UUID,
        credential_id: uuid.UUID
    ):
        """
        Event handler for when a credential is unshared from an agent.

        Args:
            session: Database session
            agent_id: Agent ID that lost the credential
            credential_id: Credential ID that was unshared
        """
        logger.info(f"Credential {credential_id} unshared from agent {agent_id}")

        # Sync to agent's running environments
        await CredentialsService.sync_credentials_to_agent_environments(
            session=session,
            agent_id=agent_id
        )

    # OAuth credential types that have refresh tokens and expiration
    OAUTH_CREDENTIAL_TYPES = {
        "gmail_oauth",
        "gmail_oauth_readonly",
        "gdrive_oauth",
        "gdrive_oauth_readonly",
        "gcalendar_oauth",
        "gcalendar_oauth_readonly",
        "gmeet_oauth",
        "gmeet_oauth_readonly",
        "gtasks_oauth",
        "oauth2_app",
    }

    # mcp_provider fields written by MCPProviderOAuthService for an
    # ``oauth_dcr`` connection: the DCR client, the discovered authorization
    # server endpoints, the RFC 8707 resource, the minted access token and its
    # refresh state, and the refresh-failure marker.
    MCP_PROVIDER_OAUTH_FIELDS = frozenset(
        {
            "token",
            "oauth_client_id",
            "oauth_client_secret",
            "oauth_authorization_server",
            "oauth_authorization_endpoint",
            "oauth_token_endpoint",
            "oauth_resource",
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "oauth_scope",
            "last_error",
        }
    )

    # Credential types whose blob holds server-owned fields a generic update
    # must preserve (see apply_server_owned_fields).
    SERVER_OWNED_FIELD_TYPES = OAUTH_CREDENTIAL_TYPES | {"mcp_provider", "api_token"}

    @staticmethod
    def _server_owned_fields(
        credential_type: str, stored: dict, payload: dict
    ) -> Collection[str]:
        """
        The stored fields a generic update keeps for ``credential_type``.

        - OAuth types (Google and ``oauth2_app``): every field. Tokens come from the consent flow
          and refresh, and the grant metadata (granted_user_email,
          granted_user_name, granted_at, refresh_error, ...) from the callback
          and refresh paths; nothing in the blob is typed by the user.
        - ``mcp_provider``: MCP_PROVIDER_OAUTH_FIELDS, but only while the
          stored connection is ``oauth_dcr`` and the update keeps both
          ``auth_mode == "oauth_dcr"`` and the same ``endpoint_url``. Switching
          auth mode away abandons the OAuth state; a new endpoint invalidates
          it, since the DCR client is registered with the old endpoint's
          authorization server and the tokens are bound to the old resource.
          In both cases nothing is carried and the user re-authorizes.
        - ``api_token``: ``declared_fields`` (written by slot prefill; the edit
          form and the completeness check read it, users never type it).
        - Anything else: nothing.
        """
        if credential_type in CredentialsService.OAUTH_CREDENTIAL_TYPES:
            return stored.keys()
        if credential_type == "api_token":
            return api_token_auth.SERVER_OWNED_KEYS
        if credential_type == "mcp_provider":
            if CredentialsService._mcp_provider_oauth_state_kept(stored, payload):
                return CredentialsService.MCP_PROVIDER_OAUTH_FIELDS
        return ()

    # mcp_provider connection-identity fields: user-editable, but a falsy
    # posted value (None / "") counts as omitted and never overwrites the
    # stored one.
    MCP_PROVIDER_IDENTITY_FIELDS = ("auth_mode", "endpoint_url")

    @staticmethod
    def _mcp_provider_posted(payload: dict, field: str, stored: dict) -> object:
        """The effective value of ``field``: posted if truthy, else stored."""
        return payload.get(field) or stored.get(field)

    @staticmethod
    def _mcp_provider_oauth_state_kept(stored: dict, payload: dict) -> bool:
        """
        True iff an update leaves an ``oauth_dcr`` connection's OAuth state
        valid. A falsy or omitted ``auth_mode`` / ``endpoint_url`` means
        "unchanged".
        """
        if stored.get("auth_mode") != "oauth_dcr":
            return False
        effective = CredentialsService._mcp_provider_posted
        if effective(payload, "auth_mode", stored) != "oauth_dcr":
            return False

        def _norm(url: object) -> str:
            return str(url or "").strip().rstrip("/")

        new_endpoint = effective(payload, "endpoint_url", stored)
        return _norm(new_endpoint) == _norm(stored.get("endpoint_url"))

    @staticmethod
    def apply_server_owned_fields(
        credential_type: str, stored: dict, payload: dict
    ) -> dict:
        """
        Return ``payload`` with the type's server-owned fields carried forward
        from ``stored``, stored values winning over anything posted.

        For an ``mcp_provider`` whose stored connection is ``oauth_dcr``, a
        falsy or omitted ``auth_mode`` / ``endpoint_url`` is treated as
        omitted everywhere: it does not count as a mode switch or an endpoint
        change, and the stored value is written back. A truthy posted value
        wins (both are user-editable).

        For an ``mcp_provider`` update that invalidates its OAuth state (auth
        mode switched away from ``oauth_dcr``, or a new endpoint), posted
        ``oauth_*`` / ``last_error`` values are dropped too, so a round-tripped
        stale blob cannot resurrect the old DCR client. A posted ``token``
        survives only when the new mode is not ``oauth_dcr`` (it is then the
        user's static token, e.g. ``fixed_token``).

        ``oauth2_app``: the blob is wholly server-owned, so the stored blob is
        returned as is and posted keys are dropped (users cannot inject tokens).

        ``api_token``: ``declared_fields`` is carried from ``stored``; a posted
        copy is always dropped.
        """
        if credential_type == "oauth2_app":
            return dict(stored)
        if credential_type == "api_token":
            # Stored wins, and a posted copy is dropped even when nothing is
            # stored: only slot prefill writes declared_fields.
            owned = CredentialsService._server_owned_fields(
                credential_type, stored, payload
            )
            return {
                **{k: v for k, v in payload.items() if k not in owned},
                **{field: stored[field] for field in owned if field in stored},
            }
        is_dcr_provider = (
            credential_type == "mcp_provider"
            and stored.get("auth_mode") == "oauth_dcr"
        )
        if is_dcr_provider:
            # Falsy identity fields fall back to the stored value, so a null
            # never overwrites the stored auth_mode / endpoint_url.
            payload = {
                **{
                    field: stored[field]
                    for field in CredentialsService.MCP_PROVIDER_IDENTITY_FIELDS
                    if field in stored
                },
                **{
                    k: v
                    for k, v in payload.items()
                    if v or k not in CredentialsService.MCP_PROVIDER_IDENTITY_FIELDS
                },
            }
        owned = CredentialsService._server_owned_fields(
            credential_type, stored, payload
        )
        if owned:
            return {
                **payload,
                **{field: stored[field] for field in owned if field in stored},
            }
        if is_dcr_provider:
            dropped = set(CredentialsService.MCP_PROVIDER_OAUTH_FIELDS)
            if payload.get("auth_mode") != "oauth_dcr":
                dropped.discard("token")
            return {k: v for k, v in payload.items() if k not in dropped}
        return payload

    # Required fields for each credential type to be considered "complete"
    # Note: api_token has conditional requirements handled in check_credential_completeness
    REQUIRED_FIELDS = {
        "email_imap": ["host", "port", "login", "password"],
        "odoo": ["url", "database_name", "login", "api_token"],
        "gmail_oauth": ["access_token"],
        "gmail_oauth_readonly": ["access_token"],
        "gdrive_oauth": ["access_token"],
        "gdrive_oauth_readonly": ["access_token"],
        "gcalendar_oauth": ["access_token"],
        "gcalendar_oauth_readonly": ["access_token"],
        "gmeet_oauth": ["access_token"],
        "gmeet_oauth_readonly": ["access_token"],
        "gtasks_oauth": ["access_token"],
        "oauth2_app": ["access_token"],
        "api_token": ["api_token"],  # Base requirement; per-scheme inputs and declared fields in api_token_auth.missing_fields
        "google_service_account": ["type", "project_id", "private_key", "client_email"],
        "ssh_key": ["public_key", "private_key", "fingerprint", "key_type"],
        "file": ["filename", "content_base64"],
    }

    @staticmethod
    def check_credential_completeness(credential_type: str, credential_data: dict | None) -> str:
        """
        Check if a credential has all required fields populated.

        Args:
            credential_type: Type of credential (email_imap, odoo, gmail_oauth, etc.)
            credential_data: Decrypted credential data dictionary

        Returns:
            "complete" if all required fields are present and non-empty,
            "incomplete" otherwise
        """
        if not credential_data:
            return "incomplete"

        required_fields = CredentialsService.REQUIRED_FIELDS.get(credential_type, [])

        if not required_fields:
            # Unknown credential type - assume complete if it has any data
            return "complete" if credential_data else "incomplete"

        # api_token: the scheme's own input (template / basic_username /
        # query_param_name) and every required declared field must be filled.
        if credential_type == "api_token":
            return (
                "incomplete"
                if api_token_auth.missing_fields(credential_data)
                else "complete"
            )

        for field in required_fields:
            value = credential_data.get(field)
            # Check if field exists and has a non-empty value
            if value is None or value == "":
                return "incomplete"

        return "complete"

    @staticmethod
    async def refresh_expiring_credentials_for_agent(
        session: Session,
        agent_id: uuid.UUID
    ) -> bool:
        """
        Refresh OAuth credentials linked to an agent that expire soon.

        Called before credentials are pushed to an environment (sync, env start)
        and before every stream. A credential is refreshed when its access token
        has at most ``settings.OAUTH_REFRESH_THRESHOLD_SECONDS`` left (read at
        call time so tests can patch it).

        Google OAuth types go through ``OAuthRefreshService.refresh_if_needed``;
        ``mcp_provider`` ``oauth_dcr`` rows through
        ``_refresh_expiring_mcp_provider``. Both share the per-credential lock.
        Never emits events, never syncs environments, never raises for a
        failed refresh (the caller proceeds with the current token).

        Returns:
            True if any credential was refreshed, False otherwise
        """
        from datetime import datetime, timezone
        from app.services.credentials.oauth_refresh_service import OAuthRefreshService

        threshold_seconds = settings.OAUTH_REFRESH_THRESHOLD_SECONDS
        credentials = CredentialsService.get_agent_credentials(session=session, agent_id=agent_id)
        if not credentials:
            logger.debug(f"No credentials linked to agent {agent_id}")
            return False

        credentials_refreshed = False
        for credential in credentials:
            try:
                if credential.type == CredentialType.MCP_PROVIDER:
                    # oauth_dcr tokens are refreshed by their own backend OAuth
                    # client; only the access token reaches the container.
                    threshold = datetime.now(timezone.utc).timestamp() + threshold_seconds
                    refreshed = await CredentialsService._refresh_expiring_mcp_provider(
                        session=session, credential=credential, threshold=threshold
                    )
                elif credential.type.value in CredentialsService.OAUTH_CREDENTIAL_TYPES:
                    outcome = await OAuthRefreshService.refresh_if_needed(
                        session, credential, min_valid_seconds=threshold_seconds
                    )
                    refreshed = outcome.status == "refreshed"
                else:
                    continue
                credentials_refreshed = credentials_refreshed or refreshed
            except Exception as e:
                logger.error(
                    f"Error refreshing credential {credential.id}: {type(e).__name__}: {e}",
                    exc_info=True
                )

        return credentials_refreshed

    @staticmethod
    def _mcp_provider_needs_refresh(data: dict, threshold: float) -> bool:
        """True for an authorized oauth_dcr row whose token expires by ``threshold``."""
        if data.get("auth_mode") != "oauth_dcr":
            return False
        if not data.get("oauth_refresh_token"):
            return False
        expires_at = data.get("oauth_token_expires_at")
        if not isinstance(expires_at, (int, float)):
            return False
        return expires_at <= threshold

    @staticmethod
    async def _refresh_expiring_mcp_provider(
        session: Session,
        credential: Credential,
        threshold: float,
    ) -> bool:
        """
        Pre-push refresh for an ``mcp_provider`` ``oauth_dcr`` credential.

        Only ``oauth_dcr`` rows with a refresh token and an expiry within the
        threshold are refreshed; all other mcp_provider rows (agent2agent /
        fixed_token / none / not-yet-authorized) are no-ops. Runs under the
        same per-credential lock as Google refreshes and re-reads the row
        after acquiring, so concurrent workers refresh once. Graceful on
        failure: the refresh service records ``last_error`` (→ status
        ``error``) and the caller proceeds with the stale token.

        Returns True if a token was refreshed.
        """
        from app.services.credentials.oauth_refresh_service import OAuthRefreshService
        from app.services.mcp_providers.mcp_provider_oauth_service import (
            MCPProviderOAuthService,
        )

        def needs_refresh(c: Credential) -> bool:
            try:
                data = CredentialsService.decrypt_credential_data(session=session, credential=c)
            except Exception as e:
                logger.error(f"Could not decrypt mcp_provider credential {c.id}: {e}")
                return False
            return CredentialsService._mcp_provider_needs_refresh(data, threshold)

        if is_plugin_sign_in(session, credential):
            # Refreshed by PluginMcpTokenService, under its own claim.
            return False
        if not needs_refresh(credential):
            return False

        logger.info(
            f"MCP provider credential {credential.id} access token expiring, "
            f"refreshing..."
        )
        async with OAuthRefreshService.locked(
            session, credential, needs_refresh=needs_refresh
        ) as state:
            if state != "acquired":
                return False
            try:
                await MCPProviderOAuthService.refresh_access_token(
                    session=session, credential=credential
                )
                logger.info(f"Refreshed MCP provider credential {credential.id}")
                return True
            except ValueError as ve:
                logger.warning(
                    f"Cannot refresh MCP provider credential {credential.id}: {ve}. "
                    f"Reauthorize required."
                )
            except Exception as e:
                # The refresh service already recorded last_error; never block.
                logger.error(
                    f"Failed to refresh MCP provider credential {credential.id}: {e}"
                )
        return False

    # ── Categorization SSOT ──────────────────────────────────────────────────
    # The single set of types treated as "Automatic Credentials" — connection
    # records auto-created by a "Connect" helper. Lives here once so the backend
    # projection and (transitively) the frontend tab assignment cannot drift.
    AUTOMATIC_TYPES = {CredentialType.AGENT_API, CredentialType.MCP_PROVIDER}

    @staticmethod
    def classify_credential_category(
        *,
        is_owned: bool,
        credential_type: CredentialType,
        share_source: str | None,
        mcp_auth_mode: str | None = None,
        agent_api_kind: str | None = None,
    ) -> str:
        """Categorize a credential into a UI tab discriminator.

        The single source-of-truth for the "My / Automatic / Bundle"
        categorization. Both the ``/credentials`` projection and (via the
        ``category`` field it returns) the frontend tab assignment depend on
        this; no caller should re-derive provenance or automatic-ness.

        Rules:
          1. Owned + AGENT_API with agent_api_kind != "external" → "automatic".
             (A connection is auto-created by "Connect Agent API". An EXTERNAL
             key is hand-authored by a human who then copies the token out, so
             it belongs in "My Credentials" — same split as `mcp_provider`
             below. A missing kind means legacy = connection.)
          2. Owned + MCP_PROVIDER with mcp_auth_mode=="agent2agent"
                                                                 → "automatic".
             (An external MCP server — none/fixed_token/oauth_dcr — is manually
             managed, so it is "mine", not auto-managed.)
          3. Owned + any other type                             → "mine".
          4. Shared + share_source == "bundle_install"          → "bundle".
          4b. Shared + share_source ∈ {"skill_install", "skill_local_install"}
                                                                 → "automatic".
             (D6, deliberate exception: the share was created for the
             installer by adding a catalog skill, not by any hand action, so it
             sits with the other connection records the platform created.)
          5. Shared + share_source ∈ {"direct", None}           → "mine".
             (NULL = legacy = direct.)

        A shared credential's type never matters: only its provenance does.

        Returns: "mine" | "automatic" | "bundle".
        """
        if is_owned:
            if credential_type == CredentialType.AGENT_API:
                # Only auto-created connections are "automatic"; an externally
                # issued key is an ordinary, hand-managed credential.
                return (
                    "mine"
                    if agent_api_kind == AgentApiTokenKind.EXTERNAL.value
                    else "automatic"
                )
            if credential_type == CredentialType.MCP_PROVIDER:
                # Only auto-managed agent-to-agent pairs are "automatic"; a
                # manually-added external MCP server is an ordinary credential.
                return "automatic" if mcp_auth_mode == "agent2agent" else "mine"
            return "mine"
        # Shared (not owned): the category follows the share's provenance
        # alone, never the type.
        if share_source == "bundle_install":
            return "bundle"
        if share_source in ("skill_install", SHARE_SOURCE_SKILL_LOCAL_INSTALL):
            # D6: shared for the installer by adding a catalog skill (to a
            # cloud agent, or on a Desktop through provision-local).
            return "automatic"
        return "mine"

    @staticmethod
    def classify_owned_credentials(
        session: Session, credentials: list[Credential]
    ) -> dict[uuid.UUID, str]:
        """Categorize a page of the caller's OWN credentials in one shot.

        Wraps :meth:`classify_credential_category` with the one discriminator
        that is not a plain column on ``Credential``: the bound
        ``AgentApiToken.kind``, which needs a lookup. Batched here (one query
        for the whole page) so the route never orchestrates a cross-domain read
        to build a projection.

        Returns ``{credential_id: "mine" | "automatic" | "bundle"}``.
        """
        from app.services.agent_api.agent_api_token_service import (
            AgentApiTokenService,
        )

        agent_api_kinds = AgentApiTokenService.get_kinds_by_credential(
            session,
            [c.id for c in credentials if c.type == CredentialType.AGENT_API],
        )
        return {
            c.id: CredentialsService.classify_credential_category(
                is_owned=True,
                credential_type=c.type,
                share_source=None,
                mcp_auth_mode=c.mcp_auth_mode,
                agent_api_kind=agent_api_kinds.get(c.id),
            )
            for c in credentials
        }

    @staticmethod
    def get_agent_usage_counts(
        session: Session,
        credential_ids: list[uuid.UUID],
        owner_scope: uuid.UUID | None = None,
    ) -> dict[uuid.UUID, int]:
        """Batched agent-usage counts for a page of credentials.

        Returns ``{credential_id: count_of_agents_linked}`` via a single
        ``GROUP BY`` over ``AgentCredentialLink`` — avoids the per-row N+1.
        Callers must pass the full id list once.

        When ``owner_scope`` is set, the count is scoped to agents owned by that
        user (join ``AgentCredentialLink`` → ``Agent.owner_id == owner_scope``).
        For owned credentials pass ``owner_scope = owner_id``; for shared
        credentials pass ``owner_scope = recipient_id`` so the badge reflects
        "agents *of mine* using this", not the owner's global link count.
        """
        if not credential_ids:
            return {}

        stmt = select(
            AgentCredentialLink.credential_id,
            func_sql.count(),
        ).where(AgentCredentialLink.credential_id.in_(credential_ids))

        if owner_scope is not None:
            stmt = stmt.join(
                Agent, Agent.id == AgentCredentialLink.agent_id
            ).where(Agent.owner_id == owner_scope)

        stmt = stmt.group_by(AgentCredentialLink.credential_id)
        return {cred_id: count for cred_id, count in session.exec(stmt).all()}

    @staticmethod
    def get_used_in_bundle_flags(
        session: Session,
        *,
        owner_id: uuid.UUID,
        credential_ids: list[uuid.UUID],
    ) -> set[uuid.UUID]:
        """Batched "used in ≥1 bundle" flags for a page of credentials.

        Returns the subset of ``credential_ids`` that appear in at least one of
        the owner's bundles (any provisioning mode), or are embedded as
        publisher-provided in someone else's bundle — a recipient re-using a
        shared connection, a usage the owner must see. Reuses the
        publisher-install join from :meth:`list_bundle_usages` rather than
        calling the full impact path per credential.
        """
        if not credential_ids:
            return set()

        from app.models.bundles.agent_bundle import AgentBundle
        from app.services.bundles.publish_service import PublishService

        own = set(
            session.exec(
                select(AgentCredentialLink.credential_id)
                .distinct()
                .join(Agent, Agent.id == AgentCredentialLink.agent_id)
                .join(
                    AgentBundle,
                    (AgentBundle.id == Agent.bundle_uuid)
                    & (AgentBundle.publisher_user_id == owner_id),
                )
                .where(
                    Agent.is_publisher_install == True,  # noqa: E712
                    AgentCredentialLink.credential_id.in_(credential_ids),
                )
            ).all()
        )
        # Foreign bundles exist only for credentials the owner lets others
        # re-use; resolve each candidate the way publish would.
        foreign = session.exec(
            select(Credential, Agent)
            .join(AgentCredentialLink, AgentCredentialLink.credential_id == Credential.id)
            .join(Agent, Agent.id == AgentCredentialLink.agent_id)
            .where(
                Agent.is_publisher_install == True,  # noqa: E712
                Agent.bundle_uuid.is_not(None),
                Agent.owner_id != owner_id,
                Credential.allow_bundle_reuse == True,  # noqa: E712
                Credential.id.in_([cid for cid in credential_ids if cid not in own]),
            )
        ).all()
        for credential, install in foreign:
            if credential.id in own:
                continue
            if (
                PublishService.resolve_provided_by(session, credential, install)
                == "publisher"
            ):
                own.add(credential.id)
        return own

    @staticmethod
    def list_bundle_usages(
        session: Session,
        *,
        credential_id: uuid.UUID,
        requester_id: uuid.UUID,
    ) -> list:
        """List bundles whose publisher install has this credential linked.

        Owner-only: raises ``ValueError`` with ``"Credential not found"``
        when the credential does not exist OR the requester is not the
        owner. The route maps that to HTTP 404 (we don't differentiate
        not-found from not-owned to avoid leaking credential existence).

        ``provided_by`` on each entry is resolved via
        ``PublishService.resolve_provided_by`` so the result matches what
        the publish-time spec collector would emit for the same bundle.
        """
        from app.models import (
            Agent,
            CredentialBundleUsage,
        )
        from app.models.bundles.agent_bundle import AgentBundle
        from app.services.bundles.publish_service import PublishService

        credential = session.get(Credential, credential_id)
        if not credential or credential.owner_id != requester_id:
            raise ValueError("Credential not found")

        stmt = (
            select(AgentBundle, Agent)
            .join(
                Agent,
                (Agent.bundle_uuid == AgentBundle.id)
                & (Agent.is_publisher_install == True),  # noqa: E712
            )
            .join(
                AgentCredentialLink,
                AgentCredentialLink.agent_id == Agent.id,
            )
            .where(AgentCredentialLink.credential_id == credential_id)
        )
        rows = session.exec(stmt).all()

        from app.models.users.user import User
        from app.services.credentials.credential_reuse_policy import user_display

        seen: set[uuid.UUID] = set()
        displays: dict[uuid.UUID, str] = {}
        usages: list[CredentialBundleUsage] = []
        for bundle, publisher_install in rows:
            if bundle.id in seen:
                continue
            seen.add(bundle.id)
            # The publisher may be a recipient re-using a shared connection,
            # not the owner; the impact view names them.
            publisher_id = publisher_install.owner_id
            if publisher_id not in displays:
                displays[publisher_id] = user_display(
                    session.get(User, publisher_id)
                )
            usages.append(
                CredentialBundleUsage(
                    bundle_uuid=bundle.id,
                    bundle_id=bundle.bundle_id,
                    display_name=bundle.display_name,
                    # Another user's install id is not the viewer's to know.
                    publisher_install_id=(
                        publisher_install.id
                        if publisher_id == requester_id
                        else None
                    ),
                    provided_by=PublishService.resolve_provided_by(
                        session, credential, publisher_install
                    ),
                    publisher_user_id=publisher_id,
                    publisher_display=displays[publisher_id],
                )
            )
        return usages
