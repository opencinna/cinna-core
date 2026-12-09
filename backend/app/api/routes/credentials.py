import uuid
import xmlrpc.client
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlmodel import func, select

from app.api.deps import CurrentUser, SessionDep
from app.models.credentials.credential import CredentialType
from app.models import (
    AgentApiConnectionInfo,
    AgentApiKeyHolderInfo,
    AgentApiKeyRevealResponse,
    AgentApiKeyRotateResponse,
    Credential,
    CredentialBundleUsages,
    CredentialDeletionImpact,
    CredentialCreate,
    CredentialPublic,
    CredentialsPublic,
    CredentialUpdate,
    CredentialWithData,
    IssuedCredentialKind,
    IssuedCredentialsPublic,
    Message,
    UserWorkspace,
)
from app.services.credentials.credentials_service import (
    CredentialsService,
    CredentialInUseError,
    FileCredentialError,
    FileCredentialsTotalError,
)
from app.services.credentials.api_token_auth import ApiTokenDataError
from app.services.credentials.credential_share_service import CredentialShareService
from app.services.credentials.oauth_app_service import OAuthAppError
from app.services.credentials.oauth_refresh_service import (
    credential_oauth_status,
    oauth_app_enabled_by_credential,
)
from app.services.credentials.issued_credentials_service import (
    IssuedCredentialsService,
)
from app.services.agent_api.agent_api_key_service import (
    AgentApiKeyError,
    AgentApiKeyService,
)
from app.services.agent_api.agent_api_service import AgentApiError
from app.services.agent_api.agent_api_key_status import (
    KeyState,
    connection_scopes_by_credential,
    connection_scopes_value,
    key_states_by_credential,
    key_status_value,
)
from app.services.agent_api.agent_api_token_service import (
    AgentApiTokenError,
    AgentApiTokenService,
)


# Request/Response models for credential verification
class OdooVerifyRequest(BaseModel):
    url: str
    database_name: str
    login: str
    api_token: str


class OdooVerifyResponse(BaseModel):
    success: bool
    message: str
    user_id: int | None = None

router = APIRouter(prefix="/credentials", tags=["credentials"])


def _credential_to_public(
    session,
    credential: Credential,
    is_shared: bool = False,
    owner_email: str | None = None,
    agent_usage_count: int = 0,
    used_in_bundle: bool = False,
    category: str = "mine",
    key_states: dict[uuid.UUID, KeyState] | None = None,
    share_counts: tuple[dict[uuid.UUID, int], dict[uuid.UUID, int]] | None = None,
    connection_scopes: dict[uuid.UUID, list[str]] | None = None,
    oauth_app_enabled: dict[uuid.UUID, bool] | None = None,
) -> CredentialPublic:
    """Convert a Credential model to CredentialPublic with share_count and status.

    ``agent_usage_count``, ``used_in_bundle``, and ``category`` are computed by
    the caller (batched once per page for ``read_credentials``) and threaded in
    so this helper never issues a per-row usage query. ``key_states`` is the
    batched issued-key lookup; when omitted, an ``agent_api`` row is resolved
    on its own. ``share_counts`` is the batched ``(direct, group)`` share
    counts; when omitted, an owned row counts its own. ``connection_scopes``
    is the batched connection-scope lookup; when omitted, resolved per row.
    ``oauth_app_enabled`` is the batched ``oauth2_app`` app-enabled map; when
    omitted, the row's app is loaded. ``oauth_status`` stays None on shared rows.
    """
    share_count = 0
    group_share_count = 0
    if not is_shared and share_counts is not None:
        share_count = share_counts[0].get(credential.id, 0)
        group_share_count = share_counts[1].get(credential.id, 0)
    elif not is_shared:
        # Only show share counts to owners
        share_count = CredentialShareService.get_share_count_for_credential(
            session=session, credential_id=credential.id
        )
        group_share_count = CredentialShareService.get_group_share_count_for_credential(
            session, credential.id
        )

    # Decrypt credential data to check completeness
    credential_data = CredentialsService.decrypt_credential_data(session=session, credential=credential)
    status = CredentialsService.check_credential_completeness(
        credential_type=credential.type.value,
        credential_data=credential_data
    )

    return CredentialPublic(
        id=credential.id,
        name=credential.name,
        type=credential.type,
        notes=credential.notes,
        allow_local_use=credential.allow_local_use,
        allow_sharing=credential.allow_sharing,
        allow_template_sharing=credential.allow_template_sharing,
        allow_bundle_reuse=credential.allow_bundle_reuse,
        service_uri=credential.service_uri,
        template_private_fields=list(credential.template_private_fields or []),
        owner_id=credential.owner_id,
        user_workspace_id=credential.user_workspace_id,
        share_count=share_count,
        group_share_count=group_share_count,
        is_shared=is_shared,
        owner_email=owner_email,
        is_placeholder=credential.is_placeholder,
        placeholder_source_id=credential.placeholder_source_id,
        oauth_app_id=credential.oauth_app_id,
        oauth_status=None
        if is_shared
        else credential_oauth_status(
            session, credential, credential_data, oauth_app_enabled
        ),
        status=status,
        category=category,
        agent_usage_count=agent_usage_count,
        used_in_bundle=used_in_bundle,
        mcp_consumer_agent_id=credential.mcp_consumer_agent_id,
        agent_api_key_status=_agent_api_key_status(session, credential, key_states),
        agent_api_connection_scopes=connection_scopes_value(
            session, credential, connection_scopes
        ),
    )


def _agent_api_key_status(
    session,
    credential: Credential,
    key_states: dict[uuid.UUID, KeyState] | None,
) -> str | None:
    """The issued-key status of an ``agent_api`` credential, else None."""
    return key_status_value(session, credential, key_states)


def _parse_workspace_filter(
    user_workspace_id: str | None,
) -> tuple[bool, uuid.UUID | None]:
    """Parse the ``user_workspace_id`` query param into ``(apply, workspace_id)``.

    None = no filter; "" = the default workspace (NULL); a UUID string = that
    workspace; anything else is a 400.
    """
    if user_workspace_id is None:
        return False, None
    if user_workspace_id == "":
        return True, None
    try:
        return True, uuid.UUID(user_workspace_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid workspace ID format")


@router.get("/", response_model=CredentialsPublic)
def read_credentials(
    session: SessionDep,
    current_user: CurrentUser,
    skip: int = 0,
    limit: int = 100,
    user_workspace_id: str | None = None,
) -> Any:
    """
    Retrieve credentials (without decrypted data).
    - If user_workspace_id is not provided (None): returns all credentials
    - If user_workspace_id is empty string (""): filters for default workspace (NULL)
    - If user_workspace_id is a UUID string: filters for that workspace
    """
    apply_filter, workspace_filter = _parse_workspace_filter(user_workspace_id)

    # Credentials are always private - only return credentials owned by current user
    count_statement = (
        select(func.count())
        .select_from(Credential)
        .where(Credential.owner_id == current_user.id)
    )
    statement = (
        select(Credential)
        .where(Credential.owner_id == current_user.id)
    )

    if apply_filter:
        count_statement = count_statement.where(Credential.user_workspace_id == workspace_filter)
        statement = statement.where(Credential.user_workspace_id == workspace_filter)

    count = session.exec(count_statement).one()
    credentials = session.exec(statement.order_by(Credential.name, Credential.id).offset(skip).limit(limit)).all()

    # Batch the agent-usage counts and bundle-usage flags once for the whole
    # page (no per-row N+1). Owned rows are owner-scoped for the usage count.
    credential_ids = [c.id for c in credentials]
    usage_counts = CredentialsService.get_agent_usage_counts(
        session=session,
        credential_ids=credential_ids,
        owner_scope=current_user.id,
    )
    bundle_flags = CredentialsService.get_used_in_bundle_flags(
        session=session,
        owner_id=current_user.id,
        credential_ids=credential_ids,
    )
    # Tab categories for the whole page (batched; agent_api rows are split by
    # their bound token's kind — connections are "Automatic", external keys are
    # "My Credentials").
    categories = CredentialsService.classify_owned_credentials(session, credentials)
    agent_api_ids = [c.id for c in credentials if c.type == CredentialType.AGENT_API]
    key_states = key_states_by_credential(session, agent_api_ids)
    connection_scopes = connection_scopes_by_credential(session, agent_api_ids)

    share_counts = CredentialShareService.share_counts_by_credential(
        session, credential_ids
    )
    oauth_app_enabled = oauth_app_enabled_by_credential(session, list(credentials))

    # Convert to public models with share_count, category, and the batched badges.
    credentials_public = [
        _credential_to_public(
            session,
            c,
            agent_usage_count=usage_counts.get(c.id, 0),
            used_in_bundle=c.id in bundle_flags,
            category=categories.get(c.id, "mine"),
            key_states=key_states,
            share_counts=share_counts,
            connection_scopes=connection_scopes,
            oauth_app_enabled=oauth_app_enabled,
        )
        for c in credentials
    ]

    return CredentialsPublic(data=credentials_public, count=count)


@router.get("/issued", response_model=IssuedCredentialsPublic)
def read_issued_credentials(
    session: SessionDep,
    current_user: CurrentUser,
    include_ended: bool = False,
    user_workspace_id: str | None = None,
    kind: list[IssuedCredentialKind] | None = Query(default=None),
) -> Any:
    """
    Access tokens the caller issued for their agents, across all agents.

    Three kinds: ``agent_api_key`` (Agent REST API keys issued to OTHER people;
    keys issued to the caller themself are their own credentials and left out),
    ``a2a_token`` (A2A access tokens) and ``acp_token`` (ACP connector tokens).
    Never a token value. Ended rows (expired, revoked, agent removed) only with
    ``include_ended``. ``user_workspace_id`` filters by the AGENT's workspace
    with the same None / "" / UUID semantics as ``GET /credentials/``; a
    workspace filter drops rows whose agent was deleted. ``kind`` (repeatable)
    restricts the kinds. Revoke per kind:
    ``POST /agents/{agent_id}/agent-api/keys/{id}/revoke``,
    ``PUT /agents/{agent_id}/access-tokens/{id}`` with ``{"is_revoked": true}``,
    ``POST /agents/{agent_id}/acp-connectors/{connector_id}/tokens/{id}/revoke``.
    """
    apply_filter, workspace_filter = _parse_workspace_filter(user_workspace_id)
    return IssuedCredentialsService.list_issued(
        session=session,
        issuer_id=current_user.id,
        include_ended=include_ended,
        filter_workspace=apply_filter,
        workspace_id=workspace_filter,
        kinds=kind,
    )


@router.get("/{id}", response_model=CredentialPublic)
def read_credential(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Get credential by ID (without decrypted data).

    Returns credential if user owns it OR has it shared with them.
    For shared credentials, is_shared=True and owner_email is set.
    """
    from app.models.users.user import User

    credential = session.get(Credential, id)
    if not credential:
        raise HTTPException(status_code=404, detail="Credential not found")

    # Check if user owns the credential
    if credential.owner_id == current_user.id:
        return _credential_to_public(session, credential, is_shared=False)

    # Check if credential is shared with user
    if CredentialShareService.can_user_access_credential(session, id, current_user.id):
        owner = session.get(User, credential.owner_id)
        owner_email = owner.email if owner else None
        return _credential_to_public(session, credential, is_shared=True, owner_email=owner_email)

    raise HTTPException(status_code=400, detail="Not enough permissions")


@router.get("/{id}/with-data", response_model=CredentialWithData)
def read_credential_with_data(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Get credential by ID with decrypted data.
    """
    try:
        credential_data_dict = CredentialsService.get_credential_with_data(
            session=session,
            credential_id=id,
            owner_id=current_user.id,
            is_superuser=current_user.is_superuser
        )
        # Add share_count
        share_count = CredentialShareService.get_share_count_for_credential(
            session=session, credential_id=id
        )
        credential_data_dict["share_count"] = share_count
        # Computed from the raw decrypted data, before any token stripping below.
        stored_credential = session.get(Credential, id)
        if stored_credential is not None:
            credential_data_dict["oauth_status"] = credential_oauth_status(
                session, stored_credential, credential_data_dict.get("credential_data")
            )
        # An ``agent_api`` **external key** is the one credential whose value is
        # NOT shipped on page open: this route fires on every detail-page load,
        # so returning it here would hand the token to people who never clicked
        # Reveal, unaudited. Keys are revealed through the dedicated, audited
        # POST /credentials/{id}/agent-api-key/reveal instead (plan D4).
        # Connections and every other credential type are untouched.
        if AgentApiKeyService.is_external_key_credential(
            session=session,
            credential_id=id,
            credential_type=credential_data_dict.get("type"),
        ):
            data = credential_data_dict.get("credential_data")
            if isinstance(data, dict) and "token" in data:
                credential_data_dict["credential_data"] = {
                    key: value for key, value in data.items() if key != "token"
                }
        # A ``file`` credential's content is never returned by an API read
        # (D5): the page shows filename, size and sha256 only. A PUT without
        # ``content_base64`` carries the stored content forward (D2).
        if credential_data_dict.get("type") == CredentialType.FILE.value:
            data = credential_data_dict.get("credential_data")
            if isinstance(data, dict):
                credential_data_dict["credential_data"] = {
                    key: value for key, value in data.items() if key != "content_base64"
                }
        # ``oauth2_app``: tokens never reach the edit dialog; the app id (a
        # column) is echoed inside credential_data so the dialog round-trips.
        if credential_data_dict.get("type") == CredentialType.OAUTH2_APP.value:
            data = credential_data_dict.get("credential_data")
            data = data if isinstance(data, dict) else {}
            stored = session.get(Credential, id)
            credential_data_dict["credential_data"] = {
                **{
                    key: value
                    for key, value in data.items()
                    if key not in ("access_token", "refresh_token")
                },
                "oauth_app_id": str(stored.oauth_app_id)
                if stored and stored.oauth_app_id
                else None,
            }
        return CredentialWithData(**credential_data_dict)
    except ValueError as e:
        # Service raises ValueError for not found or permission errors
        status_code = 404 if "not found" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(e))


@router.post("/{id}/agent-api-key/reveal", response_model=AgentApiKeyRevealResponse)
async def reveal_agent_api_key(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Reveal the value of an ``agent_api`` **external key**.

    The only path that returns a key's value after mint, and the only one that
    is audited (`AGENT_API_EXTERNAL_KEY_REVEALED`, one event per call).

    **Credential owner (the key's recipient) only, no superuser bypass** —
    reveal is disclosure, not containment. 404 when the credential does not
    exist, is not the caller's, or the caller is an admin who is not the owner;
    400 when it exists but is not an issued key; 409 when the key is revoked,
    expired, or its producer / issuer is gone.
    """
    try:
        token = await AgentApiKeyService.reveal_external_key(
            session=session,
            credential_id=id,
            user_id=current_user.id,
        )
    except AgentApiKeyError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return AgentApiKeyRevealResponse(token=token)


@router.get("/{id}/agent-api-key", response_model=AgentApiKeyHolderInfo)
def read_agent_api_key(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    The recipient's view of an issued ``agent_api`` key: status, producer,
    issuer, scopes, expiry, rotation grace, and the agents it is linked to.

    Credential owner only (no superuser bypass): 404 otherwise; 400 when the
    credential is not an issued key.
    """
    try:
        return AgentApiKeyService.get_holder_info(
            session=session, credential_id=id, user_id=current_user.id
        )
    except AgentApiKeyError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post(
    "/{id}/agent-api-key/rotate", response_model=AgentApiKeyRotateResponse
)
async def rotate_agent_api_key(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Swap an issued key's value in place (same credential, same links).

    The previous value keeps working for a short grace window
    (``previous_valid_until``). Credential owner only (404 otherwise, no
    superuser bypass); 400 when not an issued key; 409 when the key is revoked,
    expired, or its producer / issuer is gone. Audited
    (``AGENT_API_EXTERNAL_KEY_ROTATED``).
    """
    try:
        return await AgentApiKeyService.rotate_key(
            session=session, credential_id=id, user_id=current_user.id
        )
    except AgentApiKeyError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get("/{id}/agent-api-key/spec")
async def read_agent_api_key_spec(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    The producer's OpenAPI spec for the key's recipient (subject to the
    producer's ``expose_spec``). Credential owner only; 409 on a terminal key.
    """
    try:
        spec = await AgentApiKeyService.get_holder_spec(
            session=session, credential_id=id, user_id=current_user.id
        )
    except AgentApiError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return JSONResponse(content=spec)


@router.get("/{id}/agent-api-connection", response_model=AgentApiConnectionInfo)
def read_agent_api_connection(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """
    Connection details for an ``agent_api`` credential: the producer agent it
    proxies, the consumer agents it is linked to, and the spec/base URLs.
    Drives the credential's detail view (View Spec + connected agents).
    """
    try:
        return AgentApiTokenService.get_connection_info(
            session=session,
            credential_id=id,
            user_id=current_user.id,
            is_superuser=current_user.is_superuser,
        )
    except AgentApiTokenError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.post("/", response_model=CredentialPublic)
def create_credential(
    *, session: SessionDep, current_user: CurrentUser, credential_in: CredentialCreate
) -> Any:
    """
    Create new credential.
    """
    # Validate workspace ownership if workspace_id is provided
    if credential_in.user_workspace_id is not None:
        workspace = session.get(UserWorkspace, credential_in.user_workspace_id)
        if not workspace:
            raise HTTPException(status_code=400, detail="Workspace not found")
        if workspace.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not allowed to use this workspace")

    # Validate service account JSON on create
    if credential_in.type == CredentialType.GOOGLE_SERVICE_ACCOUNT and credential_in.credential_data:
        try:
            CredentialsService.validate_service_account_json(credential_in.credential_data)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    # SSH key credentials: generate or validate the pair server-side before persist.
    # On success, credential_data is replaced with the normalised blob so the
    # standard create path simply Fernet-encrypts and stores.
    if credential_in.type == CredentialType.SSH_KEY:
        try:
            credential_in.credential_data = CredentialsService.process_ssh_key_credential_input(
                credential_in.credential_data or {},
                credential_name=credential_in.name,
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    try:
        credential = CredentialsService.create_credential(
            session=session,
            credential_in=credential_in,
            owner_id=current_user.id
        )
    except ApiTokenDataError as e:
        raise HTTPException(status_code=422, detail=e.message)
    except FileCredentialError as e:
        raise HTTPException(status_code=422, detail=e.code)
    except OAuthAppError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    return _credential_to_public(session, credential)


@router.put("/{id}", response_model=CredentialPublic)
async def update_credential(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    id: uuid.UUID,
    credential_in: CredentialUpdate,
) -> Any:
    """
    Update a credential.

    This will trigger automatic sync to all running environments of agents
    that have this credential linked. Setting ``allow_sharing`` to false also
    revokes every existing share, unlinks recipient agents, and re-syncs them
    so the credential leaves their environments immediately.
    """
    try:
        # Type-specific validation on update (only if credential_data is supplied).
        # Each branch normalises `credential_in.credential_data` in place; the
        # standard update path then Fernet-encrypts and persists.
        if credential_in.credential_data:
            credential = session.get(Credential, id)
            if credential and credential.type == CredentialType.GOOGLE_SERVICE_ACCOUNT:
                try:
                    CredentialsService.validate_service_account_json(credential_in.credential_data)
                except ValueError as e:
                    raise HTTPException(status_code=422, detail=str(e))
            elif credential and credential.type == CredentialType.SSH_KEY:
                # Delegate to the service — handles both key rotation (mode
                # present) and metadata-only updates (host_aliases).
                try:
                    credential_in.credential_data = CredentialsService.prepare_ssh_key_update_data(
                        session=session,
                        credential=credential,
                        raw_data=credential_in.credential_data,
                        credential_name=credential_in.name,
                    )
                except ValueError as e:
                    raise HTTPException(status_code=422, detail=str(e))

        credential = await CredentialsService.update_credential(
            session=session,
            credential_id=id,
            credential_in=credential_in,
            owner_id=current_user.id,
            is_superuser=current_user.is_superuser
        )
        return _credential_to_public(session, credential)
    except ApiTokenDataError as e:
        # Not a ValueError on purpose: it must not become a 400/404 below.
        raise HTTPException(status_code=422, detail=e.message)
    except FileCredentialError as e:
        raise HTTPException(status_code=422, detail=e.code)
    except FileCredentialsTotalError as e:
        raise HTTPException(
            status_code=400, detail={"code": e.code, "message": e.message}
        )
    except OAuthAppError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except ValueError as e:
        # Service raises ValueError for not found or permission errors
        status_code = 404 if "not found" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(e))


@router.get("/{id}/deletion-impact", response_model=CredentialDeletionImpact)
def get_credential_deletion_impact(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """Classify the blast radius of deleting this credential.

    Returns a graduated impact tier (0 self-only, 1 direct shares, 2 PBP in a
    published bundle with active foreign installs) plus the supporting detail
    (own agents, share count, affected bundles, active install count). The
    frontend renders tier-specific delete confirmation UI; Tier 2 blocks the
    normal delete and offers a force escape hatch.

    Returns 404 when the credential does not exist or the requester does not
    own it.
    """
    try:
        return CredentialsService.get_deletion_impact(
            session=session, credential_id=id, requester_id=current_user.id
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/{id}")
async def delete_credential(
    session: SessionDep,
    current_user: CurrentUser,
    id: uuid.UUID,
    force: bool = False,
) -> Message:
    """
    Delete a credential.

    This will trigger automatic sync to all running environments of agents
    that had this credential linked.

    Blocked with HTTP 409 when the credential is publisher-provided in a
    published bundle with active foreign installs (Tier 2), unless ``force`` is
    passed — in which case the owner explicitly accepts breaking those installs.
    """
    try:
        await CredentialsService.delete_credential(
            session=session,
            credential_id=id,
            owner_id=current_user.id,
            is_superuser=current_user.is_superuser,
            force=force,
        )
        return Message(message="Credential deleted successfully")
    except CredentialInUseError as e:
        # Tier 2 block: surface the structured impact so the frontend can
        # render affected bundles + install counts and offer force delete.
        raise HTTPException(
            status_code=409, detail=e.impact.model_dump(mode="json")
        )
    except ValueError as e:
        # Service raises ValueError for not found or permission errors
        status_code = 404 if "not found" in str(e).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(e))


@router.get("/{id}/bundles", response_model=CredentialBundleUsages)
def list_credential_bundle_usages(
    session: SessionDep, current_user: CurrentUser, id: uuid.UUID
) -> Any:
    """List bundles whose publisher install has this credential linked.

    Surfaced on the credential detail page so the owner can see at a
    glance which of their bundles ship this credential (PBP / PBT / PBU
    spec — all three modes start by linking the credential to the
    publisher install). Each entry exposes the publisher install id so
    the frontend can deep-link into the agent's Bundle tab.

    Returns 404 when the credential does not exist or the requester does
    not own it.
    """
    try:
        usages = CredentialsService.list_bundle_usages(
            session=session, credential_id=id, requester_id=current_user.id
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return CredentialBundleUsages(data=usages, count=len(usages))


@router.post("/verify/odoo", response_model=OdooVerifyResponse)
def verify_odoo_credential(
    current_user: CurrentUser,
    verify_data: OdooVerifyRequest,
) -> Any:
    """
    Verify Odoo credentials by attempting to authenticate.

    Makes an XML-RPC call to the Odoo server to verify the credentials are valid.
    Returns the user ID if authentication is successful.
    """
    try:
        # Normalize URL (remove trailing slash)
        url = verify_data.url.rstrip("/")

        # Connect to Odoo's common endpoint for authentication
        common = xmlrpc.client.ServerProxy(
            f"{url}/xmlrpc/2/common",
            allow_none=True
        )

        # Attempt authentication
        uid = common.authenticate(
            verify_data.database_name,
            verify_data.login,
            verify_data.api_token,
            {}
        )

        if uid:
            return OdooVerifyResponse(
                success=True,
                message="Authentication successful",
                user_id=uid
            )
        else:
            return OdooVerifyResponse(
                success=False,
                message="Authentication failed: Invalid credentials or database"
            )

    except xmlrpc.client.Fault as e:
        return OdooVerifyResponse(
            success=False,
            message=f"Odoo error: {e.faultString}"
        )
    except ConnectionRefusedError:
        return OdooVerifyResponse(
            success=False,
            message="Connection refused: Unable to connect to the Odoo server"
        )
    except OSError as e:
        return OdooVerifyResponse(
            success=False,
            message=f"Connection error: {str(e)}"
        )
    except Exception as e:
        return OdooVerifyResponse(
            success=False,
            message=f"Verification failed: {str(e)}"
        )
