import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlmodel import Session, delete, func, select

from app.services.credentials.credential_reshare_service import CredentialReshareService
from app.services.catalog.desktop_agent_service import DesktopAgentService
from app.api.deps import (
    CurrentTokenClaims,
    CurrentUser,
    SessionDep,
    get_current_active_superuser,
)
from app.core.config import settings
from app.services.messages.user_message_post_commit import (
    UserMessageEffects,
    run_post_commit,
)
from app.services.messages.user_message_service import UserMessageService
from app.services.users.user_service import UserService
from app.services.users.user_session_service import UserSessionService
from app.services.users.user_data_cleanup_service import UserDataCleanupService
from app.services.environments.env_audit.retention import EnvAuditRetentionService
from app.models import (
    InvitationLinkPublic,
    InviteUserRequest,
    InviteUserResponse,
    Message,
    ResendConfirmationResponse,
    ResendInvitationResponse,
    SetPassword,
    UpdatePassword,
    User,
    UserCreate,
    UserPublic,
    UserRegister,
    UserInvitationPublic,
    UserRolePublic,
    UserRoleUpdate,
    UserDetailsUpdate,
    UserDetailsPublic,
    UserLocaleDefaults,
    UsersPublic,
    UserSearchResult,
    UsersSearchPublic,
    UserUpdate,
    UserUpdateMe,
)
from app.api.routes._user_public import user_to_public
from app.services.users.access_policy_service import (
    AccessPolicyService,
    PasswordAuthDisabledError,
    RegistrationNotAllowedError,
)
from app.services.users.email_confirmation_service import EmailConfirmationService
from app.services.users.invitation_service import (
    InvitationAlreadyAcceptedError,
    InvitationCooldownError,
    InvitationNotFoundError,
    InvitationNotPendingError,
    InvitationService,
)
from app.models.users.user import (
    AIServiceCredentials,
    AIServiceCredentialsUpdate,
    UserPublicWithAICredentials,
    VALID_SDK_OPTIONS,
    VALID_AI_FUNCTIONS_SDK_OPTIONS,
    VALID_USER_ROLES,
    VALID_CONVERSATION_STYLES,
)
from app.services.users.role_service import RoleService
from app.services.users import user_details_service
from app.services.environments.sdk_constants import is_valid_sdk
from app.services.users.mfa_service import MfaService
from app.models.credentials.ai_credential import AICredentialType
from app.services.credentials.ai_credentials_service import ai_credentials_service
from app.services.credentials.key_provisioning_service import (
    key_provisioning_service,
)
from app.services.users.account_provisioning_service import (
    AccountProvisioningService,
)
from app.utils import generate_new_account_email, send_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/users", tags=["users"])


# The builder lives in ``_user_public`` so ``routes/login.py`` shares it; the
# module-local name is kept because every endpoint here already uses it.
_user_to_public = user_to_public


def _require_password_auth(session: Session, user: User) -> None:
    """403 when this user may not use the password paths.

    Thin translation of the one policy gate into HTTP; the superuser
    break-glass lives in the service so it cannot drift between here, the
    login route and password reset.
    """
    try:
        AccessPolicyService.require_password_auth(session, user)
    except PasswordAuthDisabledError as exc:
        raise HTTPException(status_code=403, detail=exc.reason)


@router.get(
    "/",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UsersPublic,
)
def read_users(
    session: SessionDep,
    skip: int = 0,
    limit: int = 100,
    role: str | None = None,
) -> Any:
    """
    Retrieve users. Admin only.

    Optional ``role`` query parameter filters by ``UserRole`` value
    (``agent-user`` | ``agent-developer`` | ``admin``).  Used by the
    Phase 3 admin Roles tab to show counts per role and drive the
    promote / demote UI.
    """
    if role is not None and role not in VALID_USER_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role filter. Must be one of: {VALID_USER_ROLES}",
        )

    count_statement = select(func.count()).select_from(User)
    statement = select(User)
    if role is not None:
        count_statement = count_statement.where(User.role == role)
        statement = statement.where(User.role == role)

    count = session.exec(count_statement).one()
    # The admin list pages through this; without a stable order an edit that
    # rewrites a row lets Postgres return it on a different page next time.
    statement = statement.order_by(User.email, User.id).offset(skip).limit(limit)
    users = session.exec(statement).all()

    # One policy read for the whole page — it is the same answer for every
    # row, and resolving per row would be a query per user.
    can_change_email = AccessPolicyService.can_change_email(session)
    # Same reasoning, one step further: the invitation status is per row, so
    # it cannot be hoisted to a single value — but the *query* can.
    # ``status_map`` is one ``IN`` over the page's user ids, not a lookup per
    # row inside the builder; accounts with no invitation are absent from the
    # result, which is the correct ``None``.
    invitation_status_by_user = InvitationService.status_map(
        session, [u.id for u in users]
    )
    return UsersPublic(
        data=[
            _user_to_public(
                session,
                u,
                can_change_email=can_change_email,
                invitation_status=invitation_status_by_user.get(u.id),
            )
            for u in users
        ],
        count=count,
    )


@router.get("/search", response_model=UsersSearchPublic)
def search_users(
    session: SessionDep,
    current_user: CurrentUser,
    q: str,
    limit: int = 10,
    include_self: bool = False,
) -> Any:
    """
    Search users by email or name for sharing pickers.

    Available to any authenticated user — returns a minimal projection
    (``id``, ``email``, ``full_name``) only, so it does not leak the full
    ``UserPublic`` payload. The current user is excluded from results by
    default (sharing-with-yourself is meaningless for the share/assignment
    pickers). Set ``include_self=true`` for pickers where granting yourself is
    a valid operation — e.g. the Agent REST API "Access & Scopes" card, where
    the producer owner is often the caller and must be able to assign scopes to
    themselves. Requires a query of at least 2 characters; shorter queries
    return an empty list. ``limit`` is clamped to the range 1-25.
    """
    limit = max(1, min(limit, 25))
    term = (q or "").strip()
    if len(term) < 2:
        return UsersSearchPublic(data=[], count=0)

    users = UserService.search_users(
        session=session,
        query=term,
        exclude_user_id=None if include_self else current_user.id,
        limit=limit,
    )
    results = [
        UserSearchResult(id=u.id, email=u.email, full_name=u.full_name)
        for u in users
    ]
    return UsersSearchPublic(data=results, count=len(results))


@router.post(
    "/", dependencies=[Depends(get_current_active_superuser)], response_model=UserPublic
)
def create_user(*, session: SessionDep, user_in: UserCreate) -> Any:
    """
    Create new user.
    """
    if UserService.email_in_use(session=session, email=user_in.email):
        raise HTTPException(
            status_code=400,
            detail="The user with this email already exists in the system.",
        )

    try:
        user = UserService.create_user(session=session, user_create=user_in)
    except ValueError as e:
        # Invalid address, role, or a duplicate that appeared after the
        # check above — a 400 the admin can act on rather than a 500.
        raise HTTPException(status_code=400, detail=str(e))
    if settings.emails_enabled and user_in.email:
        # The new-account email carries the temp password and is
        # admin-initiated/trusted, so it is sent regardless of the
        # confirmation gate (D3).
        email_data = generate_new_account_email(
            email_to=user_in.email, username=user_in.email, password=user_in.password
        )
        send_email(
            email_to=user_in.email,
            subject=email_data.subject,
            html_content=email_data.html_content,
        )
        # Admin-created non-superusers start unconfirmed — also send a
        # confirmation email so they can confirm (D3). Superusers are
        # auto-confirmed at create time and this no-ops for them.
        EmailConfirmationService.send_confirmation_email(
            session=session, user=user, force=True
        )
    return _user_to_public(session, user)


# ── Invitations ─────────────────────────────────────────────────────────
#
# The administrator's half of the invitation lifecycle. Every route here is
# superuser-only, which is what lets them answer specifically: 404 for an
# account with no invitation, 409 for one already accepted, 429 with the
# cooldown deadline. The *public* half — lookup and accept — lives in
# ``routes/invitations.py`` and answers one generic 400 for everything,
# because there the caller is anonymous and any distinction is an oracle.
#
# ``get_current_active_superuser`` refuses before any lookup runs, so a
# non-admin gets the same 403 for a user id that exists and one that does
# not; the invitation surface is not an account enumerator.


@router.post(
    "/invite",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=InviteUserResponse,
)
async def invite_user(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    data: InviteUserRequest,
) -> Any:
    """Create a passwordless account and offer it to its owner.

    The account is created through the one chokepoint, the AI providers are
    granted through ``AccountProvisioningService`` — the ones the admin ticked,
    or, when ``provider_ids`` is omitted, whatever this role would have been
    auto-provisioned anyway — and the invitation row is written and mailed. Provisioning and mail cannot fail the invite — the response
    reports what happened through ``provisioning`` and ``email_sent``, and
    ``accept_url`` is returned either way so an instance with no SMTP (the
    default) is still usable: the admin hands the link over.

    ``is_superuser`` is not a request field. It is derived from the role
    inside the service, because ``create_account`` will accept
    ``role="admin", is_superuser=False`` and produce a row that breaks the
    role ⇔ superuser invariant.
    """
    # For the wizard's "resend instead?" hint only. ``create_account`` stays
    # the authority and repeats the (case-insensitive) duplicate check.
    #
    # The one account this refusal must NOT catch is an interrupted invite:
    # a row an earlier attempt committed before failing to write its
    # invitation. Re-submitting the wizard is the admin's repair for that, and
    # the service adopts the row. The predicate is narrow — no password, no
    # Google identity, no invitation row — so a real duplicate, invited or
    # otherwise, is still refused here.
    if any(
        not InvitationService.is_interrupted_invite(session, existing)
        for existing in UserService.find_users_by_email_ci(
            session=session, email=data.email
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="The user with this email already exists in the system.",
        )
    try:
        result = await InvitationService.invite(
            session, admin=current_user, data=data
        )
    except ValueError as e:
        # One handler for all three of ``create_account``'s refusals:
        # malformed address, duplicate address, invalid role. Superuser
        # context, so the specific reason is safe to return.
        raise HTTPException(status_code=400, detail=str(e))

    # Through the builder, never ``UserPublic.model_validate``: by this point
    # the account row, its provisioned children, the invitation and the audit
    # events have each committed, so the instance is expired and
    # ``model_dump()`` — which reads ``__dict__`` and emits no SELECT — would
    # hand back a projection missing ``id`` and ``email``.
    return InviteUserResponse(
        user=_user_to_public(session, result.user),
        invitation=result.invitation,
        accept_url=result.accept_url,
        email_sent=result.email_sent,
        provisioning=result.provisioning,
        adopted_existing_account=result.adopted_existing_account,
    )


@router.get(
    "/{user_id}/invitation",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UserInvitationPublic,
)
def read_user_invitation(session: SessionDep, user_id: uuid.UUID) -> Any:
    """The invitation for one account, as an administrator sees it."""
    invitation = InvitationService.get_for_user(session, user_id)
    if invitation is None:
        raise HTTPException(
            status_code=404, detail="No invitation exists for this account"
        )
    return InvitationService.to_public(session, invitation)


@router.post(
    "/{user_id}/invitation/resend",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=ResendInvitationResponse,
)
async def resend_user_invitation(
    session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID
) -> Any:
    """Issue and mail a fresh link, invalidating the previous one.

    The repair action for every non-accepted state: expiry is exactly what
    resend fixes, and a revoked invitation is reactivated by design. Only
    acceptance refuses, because there is nothing left to offer.
    """
    try:
        result = await InvitationService.resend(
            session, admin=current_user, user_id=user_id
        )
    except InvitationNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except InvitationAlreadyAcceptedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except InvitationCooldownError as e:
        # Per-row cooldown, so the deadline is specific to this invitation and
        # the UI can count down against it. ``Retry-After`` mirrors it for
        # anything that reads headers rather than bodies.
        # Floored at one second, matching ``RateLimiter.check`` — a
        # ``Retry-After: 0`` invites an immediate retry that would be refused
        # again.
        retry_after = max(
            1,
            int((e.available_at - datetime.now(UTC)).total_seconds()),
        )
        raise HTTPException(
            status_code=429,
            detail={
                "code": "invitation_resend_cooldown",
                "message": str(e),
                "resend_available_at": e.available_at.isoformat(),
            },
            headers={"Retry-After": str(retry_after)},
        )
    return ResendInvitationResponse(
        invitation=result.invitation,
        accept_url=result.accept_url,
        email_sent=result.email_sent,
    )


@router.post(
    "/{user_id}/invitation/revoke",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UserInvitationPublic,
)
async def revoke_user_invitation(
    session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID
) -> Any:
    """Withdraw an outstanding invitation.

    Idempotent, and revoking an already-expired invitation succeeds — neither
    is a state this request transitions. Only acceptance refuses.
    """
    try:
        return await InvitationService.revoke(
            session, admin=current_user, user_id=user_id
        )
    except InvitationNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except InvitationAlreadyAcceptedError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.get(
    "/{user_id}/invitation/link",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=InvitationLinkPublic,
)
async def read_user_invitation_link(
    session: SessionDep, current_user: CurrentUser, user_id: uuid.UUID
) -> Any:
    """Read out the live accept link without rotating it.

    Deliberately not resend: rotating ``token_jti`` here would invalidate the
    email the person may be about to click, purely because an admin wanted to
    read the link out. So the token is minted from the ``jti`` already stored
    on the row, which keeps the outstanding link the only live one.

    Refused for anything but a pending invitation: the link for a revoked,
    expired or accepted one would verify its signature and then be rejected by
    the accept endpoint as indistinguishable from a forgery, so handing it
    over would be handing over a dud. Resend is the action for those.

    Audited, because handing the link to someone signs them in as that
    account. It grants the admin nothing they did not already have.
    """
    try:
        accept_url, expires_at = await InvitationService.issue_link(
            session, admin=current_user, user_id=user_id
        )
    except InvitationNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except InvitationNotPendingError as e:
        # 409 with the status named: superuser context, where the specific
        # reason is what tells the admin to send a new invitation instead.
        raise HTTPException(status_code=409, detail=str(e))
    return InvitationLinkPublic(accept_url=accept_url, expires_at=expires_at)


@router.patch("/me", response_model=UserPublic)
async def update_user_me(
    *, session: SessionDep, user_in: UserUpdateMe, current_user: CurrentUser
) -> Any:
    """
    Update own user.
    """

    if user_in.email:
        # Blocked while an allowed-email pattern list is configured: the
        # address is the identity the policy is written against, so a user
        # who could edit it could move themselves outside the allowlist.
        if not AccessPolicyService.can_change_email(session):
            raise HTTPException(
                status_code=403,
                detail="Email changes are not allowed",
            )
        if UserService.email_in_use(
            session=session, email=user_in.email, exclude_user_id=current_user.id
        ):
            raise HTTPException(
                status_code=409, detail="User with this email already exists"
            )
    # Validate SDK values if provided
    if user_in.default_sdk_conversation and not is_valid_sdk(user_in.default_sdk_conversation):
        raise HTTPException(
            status_code=400,
            detail="Invalid SDK for conversation mode",
        )
    if user_in.default_sdk_building and not is_valid_sdk(user_in.default_sdk_building):
        raise HTTPException(
            status_code=400,
            detail="Invalid SDK for building mode",
        )
    if user_in.default_ai_functions_sdk and user_in.default_ai_functions_sdk not in VALID_AI_FUNCTIONS_SDK_OPTIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid AI functions SDK. Must be one of: {VALID_AI_FUNCTIONS_SDK_OPTIONS}",
        )
    # Validate conversation style if provided. The column is NOT NULL, so an
    # explicit ``null`` must be rejected (it would otherwise pass through and
    # 500 at commit on the not-null constraint).
    if "conversation_style" in user_in.model_fields_set:
        if user_in.conversation_style is None:
            raise HTTPException(
                status_code=400,
                detail="conversation_style cannot be null",
            )
        if user_in.conversation_style not in VALID_CONVERSATION_STYLES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid conversation style. Must be one of: {VALID_CONVERSATION_STYLES}",
            )
    # When switching to "system", clear the credential_id
    if user_in.default_ai_functions_sdk and not user_in.default_ai_functions_sdk.startswith("personal:"):
        user_in.default_ai_functions_credential_id = None
    # Validate AI functions credential_id if provided
    if user_in.default_ai_functions_credential_id is not None:
        from app.models.credentials.ai_credential import AICredential, AICredentialType
        cred = session.get(AICredential, user_in.default_ai_functions_credential_id)
        if not cred or cred.owner_id != current_user.id:
            raise HTTPException(status_code=404, detail="AI credential not found")
        # Determine expected credential type based on the SDK being set in this request
        # or the user's current saved preference if SDK is not being changed here
        sdk = user_in.default_ai_functions_sdk or current_user.default_ai_functions_sdk
        if sdk == "personal:openai":
            expected_type = AICredentialType.OPENAI
        else:
            expected_type = AICredentialType.ANTHROPIC
        if cred.type != expected_type:
            raise HTTPException(
                status_code=400,
                detail=f"Only {expected_type.value} credentials can be used for AI functions when using {sdk}",
            )
        # OAuth tokens cannot drive the AI-functions path. Which providers can
        # even hold one is the adapter's answer, not a hardcoded type check here
        # — and it is consulted BEFORE the decrypt, so a provider that issues
        # only API keys is not decrypted just to be told so.
        from app.services.ai_providers import registry
        from app.services.credentials.ai_credentials_service import ai_credentials_service

        adapter = registry.find_adapter(expected_type)
        if adapter is not None and adapter.issues_oauth_tokens:
            data = ai_credentials_service.decrypt_credential(cred)
            if data.api_key and adapter.classify_key(data.api_key).is_oauth_token:
                raise HTTPException(
                    status_code=400,
                    detail="OAuth tokens cannot be used with the Anthropic API for AI functions. "
                           "Please select a credential with an API key (sk-ant-api*).",
                )
    # Detect whether any personalization field changed BEFORE applying the
    # update, so a change can trigger the same re-sync fan-out as the
    # "User's Details" editor (the four fields ride the current_user block
    # into every owned agent's credentials.json).
    personalization_fields = ("timezone", "language", "locale", "conversation_style")
    incoming = user_in.model_dump(exclude_unset=True)
    personalization_changed = any(
        field in incoming and getattr(current_user, field) != incoming[field]
        for field in personalization_fields
    )

    current_user.sqlmodel_update(incoming)
    session.add(current_user)
    session.commit()
    session.refresh(current_user)

    if personalization_changed:
        # Best-effort fan-out: a sync failure must not 500 the save.
        try:
            await user_details_service.event_user_details_updated(
                session=session, user_id=current_user.id
            )
        except Exception:
            logger.exception(
                "Failed to re-sync agent environments after user %s profile update",
                current_user.id,
            )

    return _user_to_public(session, current_user)


@router.patch("/me/password", response_model=Message)
def update_password_me(
    *,
    session: SessionDep,
    body: UpdatePassword,
    current_user: CurrentUser,
    claims: CurrentTokenClaims,
) -> Any:
    """
    Update own password. Ends every other session (the caller's own web
    session or desktop client survives); API tokens keep working.
    """
    _require_password_auth(session, current_user)
    keep_web, keep_desktop = UserSessionService.kept_sessions_from_claims(claims)
    try:
        UserService.update_password(
            session=session,
            user=current_user,
            current_password=body.current_password,
            new_password=body.new_password,
            keep_web_session_id=keep_web,
            keep_desktop_client_pk=keep_desktop,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return Message(message="Password updated successfully")


@router.post("/me/set-password", response_model=Message)
def set_password_me(
    *,
    session: SessionDep,
    body: SetPassword,
    current_user: CurrentUser,
    claims: CurrentTokenClaims,
) -> Any:
    """
    Set password for user (for OAuth users who don't have one). Ends every
    other session, like a password change.
    """
    _require_password_auth(session, current_user)
    keep_web, keep_desktop = UserSessionService.kept_sessions_from_claims(claims)
    try:
        UserService.set_password(
            session=session,
            user=current_user,
            new_password=body.new_password,
            keep_web_session_id=keep_web,
            keep_desktop_client_pk=keep_desktop,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return Message(message="Password set successfully")


@router.get("/me", response_model=UserPublic)
def read_user_me(session: SessionDep, current_user: CurrentUser) -> Any:
    """
    Get current user.
    """
    return _user_to_public(session, current_user)


@router.get("/me/details", response_model=UserDetailsPublic)
def read_user_details_me(current_user: CurrentUser) -> UserDetailsPublic:
    """Return the current user's free-text details (raw + normalized).

    Owner-scoped: a user can only read their own details. The card renders
    the normalized ``details_parsed`` map; ``details_raw`` is returned so the
    editor can re-open exactly what was typed.
    """
    return UserDetailsPublic(
        details_raw=current_user.details_raw,
        details_parsed=current_user.details_parsed,
    )


@router.patch("/me/details", response_model=UserDetailsPublic)
async def update_user_details_me(
    *, session: SessionDep, body: UserDetailsUpdate, current_user: CurrentUser
) -> UserDetailsPublic:
    """Save the current user's free-text details.

    Parses/normalizes the env-file text, persists the raw + parsed values,
    and best-effort re-syncs every running environment of every agent the
    user owns so the injected ``current_user`` block reflects the change.

    Owner-scoped. A parse error returns 422 with a line-referencing message;
    a downstream sync failure must NOT 500 the save.
    """
    raw = body.details_raw or ""

    # Enforce the 10 KB cap before parsing (measured in bytes). The parser
    # also enforces this limit (it is reachable directly), so this is an
    # intentional double-guard giving the route a clean 422 before parsing.
    if len(raw.encode("utf-8")) > user_details_service.MAX_RAW_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"Details are too large (max {user_details_service.MAX_RAW_BYTES // 1024} KB).",
        )

    try:
        parsed = user_details_service.parse_user_details(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    current_user.details_raw = raw or None
    current_user.details_parsed = parsed or None
    session.add(current_user)
    session.commit()
    session.refresh(current_user)

    # Best-effort fan-out: a sync failure must not 500 the save.
    try:
        await user_details_service.event_user_details_updated(
            session=session, user_id=current_user.id
        )
    except Exception:
        logger.exception(
            "Failed to re-sync agent environments after user %s details update",
            current_user.id,
        )

    return UserDetailsPublic(
        details_raw=current_user.details_raw,
        details_parsed=current_user.details_parsed,
    )


@router.patch("/me/locale-defaults", response_model=UserPublic)
async def update_user_locale_defaults(
    *, session: SessionDep, defaults_in: UserLocaleDefaults, current_user: CurrentUser
) -> Any:
    """Fill browser-detected timezone/language/locale ONLY where still unset.

    Idempotent and clobber-safe: a field is written only when the stored
    value is currently NULL, so an explicit user choice (made in Settings) is
    never overwritten by a later browser session on a different machine. The
    NULL-only guard is server-side and authoritative. Owner-scoped.

    Returns ``UserPublic`` so the frontend can read back the now-populated
    values. Re-syncs owned agents' running environments only when a field was
    actually filled (a no-op login call does not thrash every env).
    """
    changed = False
    for field in ("timezone", "language", "locale"):
        incoming = getattr(defaults_in, field)
        if incoming and getattr(current_user, field) is None:
            setattr(current_user, field, incoming)
            changed = True

    if changed:
        session.add(current_user)
        session.commit()
        session.refresh(current_user)
        # Best-effort fan-out: a sync failure must not 500 the fill.
        try:
            await user_details_service.event_user_details_updated(
                session=session, user_id=current_user.id
            )
        except Exception:
            logger.exception(
                "Failed to re-sync agent environments after user %s locale-defaults fill",
                current_user.id,
            )

    return _user_to_public(session, current_user)


@router.post("/me/resend-confirmation", response_model=ResendConfirmationResponse)
def resend_confirmation_me(
    session: SessionDep, current_user: CurrentUser
) -> ResendConfirmationResponse:
    """
    Resend the email-confirmation email to the current user.

    Cooldown-gated (shared with the public endpoint). Returns the computed
    ``resend_available_at`` so the UI can disable the button with a
    countdown. Always returns success — an already-confirmed user or one
    in cooldown simply gets no new email. Preferred for the in-app button
    since we already have the authenticated user.
    """
    if current_user.email_confirmed:
        return ResendConfirmationResponse(
            message="Email already confirmed", sent=False, resend_available_at=None
        )
    sent = EmailConfirmationService.send_confirmation_email(
        session=session, user=current_user, force=False
    )
    return ResendConfirmationResponse(
        message=(
            "Confirmation email sent"
            if sent
            else "No email was sent — a confirmation was requested recently or "
            "email delivery is unavailable. Please wait before trying again."
        ),
        sent=sent,
        resend_available_at=EmailConfirmationService.resend_available_at(
            current_user
        ),
    )


@router.get("/me/role", response_model=UserRolePublic)
def read_my_role(current_user: CurrentUser) -> UserRolePublic:
    """Return the current user's role.

    Lightweight endpoint for the Phase 3 frontend shell so that boot
    code can branch the layout (``AgentUserLayout`` vs the existing
    developer layout) without pulling the full ``UserPublic`` payload.
    The role is also included in ``GET /users/me`` for parity.
    """
    return UserRolePublic(role=current_user.role)


@router.patch(
    "/{user_id}/role",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UserPublic,
)
async def update_user_role(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    user_id: uuid.UUID,
    body: UserRoleUpdate,
) -> Any:
    """Change a user's role between ``agent-user`` and ``agent-developer``.

    Admin (superuser) only.  Cannot promote or demote into ``admin`` —
    that tier is bound to ``is_superuser`` and managed elsewhere.
    Cannot change one's own role.
    """
    target = session.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        target = await RoleService.set_role(
            session=session,
            target_user=target,
            new_role=body.role,
            changed_by=current_user,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return _user_to_public(session, target)


def _delete_account_rows(session: Session, user: User) -> UserMessageEffects:
    """Everything of an account deletion that writes, in one transaction.

    Sync, and run on a worker thread: the user message locks it takes last
    until the commit, and nothing may await while they are held
    (``user_message_locks``). The message step comes first because it may roll
    the transaction back to take its locks again.
    """
    try:
        message_effects = UserMessageService.before_account_delete(session, user.id)
        # Desktop agents outlive their creator (superusers manage them).
        DesktopAgentService.detach_publisher(session, user.id)
        # Audit rows outlive the account; strip its identity in the same commit.
        EnvAuditRetentionService.anonymise_user(session, user.id)
        session.delete(user)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return message_effects


@router.delete("/me", response_model=Message)
async def delete_user_me(
    session: SessionDep, current_user: CurrentUser, background_tasks: BackgroundTasks
) -> Any:
    """
    Delete own user.
    """
    if current_user.is_superuser:
        raise HTTPException(
            status_code=403, detail="Super users are not allowed to delete themselves"
        )
    # Read the provider handles while the rows still exist: the delete below is a
    # bare cascade and takes the membership rows with it.
    # ``actor_id=None``: the person deleting the account is the account. There
    # is no feed left to record the revoke in, so it is logged instead.
    revocations = AccountProvisioningService.on_account_deleted(
        session, current_user, actor_id=None
    )
    # Containers and folders the cascade below orphans, read while the rows exist.
    cleanup = UserDataCleanupService.snapshot(session, current_user.id)
    # Shares this user made by re-using others' credentials cascade away with
    # the account; read their recipients first to unlink and re-sync them.
    reshares = CredentialReshareService.snapshot_reshares_by(session, current_user.id)
    message_effects = await run_in_threadpool(
        _delete_account_rows, session, current_user
    )
    background_tasks.add_task(run_post_commit, message_effects)
    await CredentialReshareService.release_after_sharer_deleted(session, reshares)
    background_tasks.add_task(UserDataCleanupService.run, cleanup)
    # Only after the delete commits: provider revocations are scheduled, not
    # awaited, and must not destroy a key for a deletion that did not happen.
    key_provisioning_service.schedule_revocations(revocations)
    return Message(message="User deleted successfully")


@router.post("/signup", response_model=UserPublic)
def register_user(session: SessionDep, user_in: UserRegister) -> Any:
    """
    Create new user without the need to be logged in.
    """
    try:
        user = UserService.register_user(
            session=session,
            email=user_in.email,
            password=user_in.password,
            full_name=user_in.full_name,
        )
    except RegistrationNotAllowedError as e:
        # One 403 body for every policy refusal — closed instance, blocked
        # sign-in method, or an address outside the allowlist — and it is
        # raised before the duplicate check, so it never reveals whether the
        # address already has an account.
        raise HTTPException(status_code=403, detail=e.reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return _user_to_public(session, user)


@router.get("/{user_id}", response_model=UserPublic)
def read_user_by_id(
    user_id: uuid.UUID, session: SessionDep, current_user: CurrentUser
) -> Any:
    """
    Get a specific user by id.
    """
    user = session.get(User, user_id)
    if user is not None and user == current_user:
        return _user_to_public(session, user)
    if not current_user.is_superuser:
        raise HTTPException(
            status_code=403,
            detail="The user doesn't have enough privileges",
        )
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return _user_to_public(session, user)


@router.patch(
    "/{user_id}",
    dependencies=[Depends(get_current_active_superuser)],
    response_model=UserPublic,
)
async def update_user(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    user_id: uuid.UUID,
    user_in: UserUpdate,
) -> Any:
    """
    Update a user.
    """

    db_user = session.get(User, user_id)
    if not db_user:
        raise HTTPException(
            status_code=404,
            detail="The user with this id does not exist in the system",
        )
    if user_in.email:
        if UserService.email_in_use(
            session=session, email=user_in.email, exclude_user_id=user_id
        ):
            raise HTTPException(
                status_code=409, detail="User with this email already exists"
            )

    provided = user_in.model_dump(exclude_unset=True)
    role_provided = "role" in provided
    if role_provided and user_in.role not in VALID_USER_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role. Must be one of: {VALID_USER_ROLES}",
        )

    # ``is_active`` is a plain ``bool`` with a default of True, so a truthiness
    # check would read every PATCH that says nothing about it as "activate".
    # ``exclude_unset`` plus a before-snapshot is the same shape the role
    # transition eleven lines up uses, and for the same reason: what matters is
    # the transition, not the value.
    is_active_provided = "is_active" in provided
    previous_is_active = db_user.is_active

    previous_role = db_user.role
    db_user = UserService.update_user(session=session, db_user=db_user, user_in=user_in)

    if is_active_provided and db_user.is_active != previous_is_active:
        # Minted per-user keys are the user's alone, so deactivation revokes
        # them and reactivation mints fresh ones. Shared credentials are
        # untouched either way — see ``on_account_deactivated``.
        if db_user.is_active:
            AccountProvisioningService.on_account_reactivated(session, db_user)
        else:
            AccountProvisioningService.on_account_deactivated(session, db_user)

    if role_provided and db_user.role != previous_role:
        await RoleService._emit_role_changed(
            user_id=db_user.id,
            new_role=db_user.role,
            previous_role=previous_role,
            changed_by_user_id=current_user.id,
        )

    return _user_to_public(session, db_user)


@router.delete("/{user_id}", dependencies=[Depends(get_current_active_superuser)])
async def delete_user(
    session: SessionDep,
    current_user: CurrentUser,
    user_id: uuid.UUID,
    background_tasks: BackgroundTasks,
) -> Message:
    """
    Delete a user.
    """
    user = session.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user == current_user:
        raise HTTPException(
            status_code=403, detail="Super users are not allowed to delete themselves"
        )
    # Same two-step as ``delete_user_me``: snapshot the handles before the
    # cascade removes them, schedule the provider calls only once the deletion
    # has actually committed.
    revocations = AccountProvisioningService.on_account_deleted(
        session, user, actor_id=current_user.id
    )
    cleanup = UserDataCleanupService.snapshot(session, user.id)
    reshares = CredentialReshareService.snapshot_reshares_by(session, user.id)
    message_effects = await run_in_threadpool(_delete_account_rows, session, user)
    background_tasks.add_task(run_post_commit, message_effects)
    await CredentialReshareService.release_after_sharer_deleted(session, reshares)
    background_tasks.add_task(UserDataCleanupService.run, cleanup)
    key_provisioning_service.schedule_revocations(revocations)
    return Message(message="User deleted successfully")


# AI Service Credentials endpoints
@router.get("/me/ai-credentials/status", response_model=UserPublicWithAICredentials)
def get_ai_credentials_status(
    session: SessionDep,
    current_user: CurrentUser,
) -> UserPublicWithAICredentials:
    """
    Get AI credentials status (which keys are set, without revealing the keys).
    Checks the ai_credential table for default credentials of each type.
    """
    # Check for default credentials in ai_credential table
    anthropic_default = ai_credentials_service.get_default_for_type(
        session, current_user.id, AICredentialType.ANTHROPIC
    )
    minimax_default = ai_credentials_service.get_default_for_type(
        session, current_user.id, AICredentialType.MINIMAX
    )
    openai_compat_default = ai_credentials_service.get_default_for_type(
        session, current_user.id, AICredentialType.OPENAI_COMPATIBLE
    )
    openai_default = ai_credentials_service.get_default_for_type(
        session, current_user.id, AICredentialType.OPENAI
    )
    google_default = ai_credentials_service.get_default_for_type(
        session, current_user.id, AICredentialType.GOOGLE
    )

    # Built on top of the one ``UserPublic`` builder rather than beside it:
    # this response is a ``UserPublic`` plus five booleans, and hand-assembling
    # the base half is how the projections start disagreeing (a second
    # construction site is exactly what shipped ``has_passkey=False`` here and
    # a 500 on the private create route).
    return UserPublicWithAICredentials(
        **_user_to_public(session, current_user).model_dump(),
        has_anthropic_api_key=anthropic_default is not None,
        has_openai_api_key=openai_default is not None,
        has_google_ai_api_key=google_default is not None,
        has_minimax_api_key=minimax_default is not None,
        has_openai_compatible_api_key=openai_compat_default is not None,
        # The onboarding decision, not its ingredients. The dashboard used to
        # take it from ``has_anthropic_api_key`` alone, which cannot express
        # "a key is being minted for this person right now" and so put the
        # paste-a-key wall in front of someone about to be handed one. The
        # repair is a third state stated once, here — never a client that
        # fetches the memberships and folds them into the boolean itself.
        api_key_onboarding_state=key_provisioning_service.api_key_onboarding_state(
            session, current_user.id
        ),
    )


@router.get("/me/ai-credentials", response_model=AIServiceCredentials)
def get_ai_credentials(
    current_user: CurrentUser,
) -> AIServiceCredentials:
    """
    Get decrypted AI service credentials.
    SECURITY: Only returns to the credential owner.
    """
    credentials = ai_credentials_service.get_user_ai_credentials(user=current_user)
    if not credentials:
        return AIServiceCredentials()
    return credentials


@router.patch("/me/ai-credentials", response_model=Message)
def update_ai_credentials(
    *,
    session: SessionDep,
    current_user: CurrentUser,
    credentials_in: AIServiceCredentialsUpdate,
) -> Message:
    """
    Update AI service credentials (partial update).
    Creates AICredential records and sets them as defaults.
    Also syncs to user profile for backward compatibility.
    """
    ai_credentials_service.upsert_onboarding_credentials(
        session, current_user, credentials_in,
    )
    return Message(message="AI credentials updated successfully")


@router.delete("/me/ai-credentials", response_model=Message)
def delete_ai_credentials(
    *,
    session: SessionDep,
    current_user: CurrentUser,
) -> Message:
    """Delete all AI service credentials"""
    ai_credentials_service.delete_user_ai_credentials(session=session, user=current_user)
    return Message(message="AI credentials deleted successfully")
