"""
ChannelIngestionService — single orchestration point for inbound session
work across A2A, App MCP, web-UI, and internal triggers.

Glue over existing primitives (`SessionService`, `AccessTokenService`,
`AppMCPRoutingService`); never re-implements message creation, stream
initiation, or DB inserts. See
`docs/drafts/channel-ingestion-service_plan.md`.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlmodel import Session as DBSession

from app.models import (
    Agent,
    ChannelAccessPolicy,
    IdentityGrant,
    IngestionResult,
    Session,
    SessionCreate,
    SessionSender,
)
from app.services.sessions.session_service import SessionService
from app.services.server_channels.channel_conversation_context_service import ChannelContextResult

logger = logging.getLogger(__name__)

_LOG_PREFIX = "[ChannelIngestion]"

#: Sender kinds that may own a session inside another user's workspace, and so
#: the kinds ``create_identity_session`` will build one for. An allowlist rather
#: than a comment, because the failure mode of the wrong kind is a *committed*
#: session owned by the wrong user — see that method's docstring.
#:
#: ``channel_caller`` joined in **Phase 3** of
#: ``docs/plans/channels_identity_unification/``, in the same change that taught
#: :meth:`ChannelIngestionService._select_session_owner_id` how a
#: ``channel_caller`` sender owns an identity session. Those two halves are one
#: edit by construction, and the reason is not symmetry: the allowlist without
#: the owner arm rejects a legitimate sender, while the owner arm without the
#: allowlist leaves a guard still claiming a rationale that has silently
#: expired — which is the worse of the two, because it reads as correct.
#:
#: The channel path does not actually *enter* through
#: ``create_identity_session``; it goes through ``ingest_inbound_message``,
#: the door that also carries the message and supports resume (plan §2.3). This
#: set is therefore not what admits it. It is kept in agreement with
#: ``_select_session_owner_id`` so the two can never disagree about which kinds
#: may own a session in somebody else's workspace.
_IDENTITY_SESSION_SENDER_KINDS: frozenset[str] = frozenset(
    {"mcp_caller", "channel_caller"}
)


class ChannelDecline(PermissionError):
    """An access decline that will recur identically on every retry.

    Every refusal in this module raises this, and so do the two invariant
    refusals in ``ChannelInboundService._ingest``. It is the marker a caller
    uses to tell "this sender is not allowed to do this" apart from "something
    went wrong while trying".

    **Why it subclasses ``PermissionError`` rather than replacing it.** Every
    existing ``except PermissionError`` handler — the A2A handler, the App MCP
    handler, the CLI routes, ``api/deps`` — keeps working untouched, so this
    is a raise-site change and nothing else. Behaviour is identical everywhere
    that does not opt in.

    **Why a bare ``PermissionError`` was not good enough.**
    ``ChannelInboundService._drain_parked`` classifies on the exception type to
    decide a *disposition*: a deterministic decline fails the binding (which
    then self-heals by re-routing), while anything else leaves the parked
    messages parked for a later attempt. ``PermissionError`` is a subclass of
    ``OSError``, so the moment real I/O runs under ``_ingest`` — attachment
    fetching is the near one — a disk or socket error would arrive at that
    handler wearing the marker for "this will never succeed", and a transient
    failure would silently drop a queue of parked messages and fail the thread.
    The classifier needs a type that only a *decision* can raise, and
    ``OSError`` is not it.

    The decline text is for logs and the binding's ``last_error`` only. What
    the sender is told is always the one generic refusal every other denial
    gets — a reply that named the reason would be an oracle.
    """


class NoActiveEnvironmentError(RuntimeError):
    """Raised by resolve_or_create_session when the agent has no active environment.

    A dedicated subclass (rather than bare RuntimeError) so callers can
    catch this specific failure mode without swallowing unrelated runtime errors.
    """


class ChannelIngestionService:
    """Stateless orchestration over `SessionService` for inbound channels."""

    @staticmethod
    async def ingest_inbound_message(
        *,
        db: DBSession,
        agent: Agent,
        sender: SessionSender,
        thread_key: UUID | None,
        content: str,
        integration_type: str,
        access_policy: ChannelAccessPolicy,
        get_fresh_db_session: Callable[[], Any],
        file_ids: list[UUID] | None = None,
        backend_base_url: str | None = None,
        answers_to_message_id: UUID | None = None,
        extra_session_kwargs: dict[str, Any] | None = None,
        uploader_user_id: UUID | None = None,
        redelivered_file_ids: set[UUID] | None = None,
        context: ChannelContextResult | None = None,
        context_binding_id: UUID | None = None,
        external_message_id: str | None = None,
        channel_reply_target: dict[str, Any] | None = None,
        client_message_id: str | None = None,
        dashboard_context: str | None = None,
        acting_user_id: UUID | None = None,
    ) -> IngestionResult:
        """Run the full inbound ingestion flow (plan §4.1).

        Orchestration only — every step delegates:
          1. `assert_access` — raises on denial.
          2. `resolve_or_create_session` — `(session, is_new_session)`.
          3. `SessionService.send_session_message` — message + stream kick.
          4. Map the dict return into an `IngestionResult`.

        ``extra_session_kwargs`` is forwarded to ``resolve_or_create_session``
        so callers can stamp create-time columns whitelisted by that helper
        (``access_token_id``, ``source_task_id``, ``email_thread_id``,
        ``sender_email``) and post-create columns / metadata listed in
        ``_STAMPABLE_COLUMNS``. Ignored on resume.

        Args:
            acting_user_id: The agent's owner, when the caller authenticated
                them (see ``run_gate``); external channels leave it out.
            dashboard_context: Already sanitised dashboard context
                (``dashboard_context.sanitize``), passed to
                ``send_session_message``; only for a session with a dashboard.
            uploader_user_id: Who actually uploaded the files in ``file_ids``,
                when that is not the session owner. **Never request data and
                never a value a caller computes from a payload.** There is
                exactly one non-``None`` caller — the server-channel inbound
                pipeline — and it passes an already-*enforced*
                ``binding.user_id``; the authorisation that this uploader may
                write into this session was established upstream by
                ``assert_access`` (step 1 below), which re-reads the whole
                grant on every message. This parameter answers *who uploaded
                these bytes*, not *may they*. ``None`` collapses to the
                session-owner behaviour every other caller has always had.
            redelivered_file_ids: The ids in ``file_ids`` that are a
                **redelivery of a message that already owns them**, and may
                therefore be re-attached although their status is no longer
                ``"temporary"``. Same single caller and the same discipline as
                ``uploader_user_id``: it names ids, it is not a mode, and every
                id outside the set is checked exactly as before. See
                ``MessageService.prepare_user_message_with_files``.
            client_message_id: Caller-supplied message id (A2A ``messageId``),
                stored on the user row and used to dedupe resends within the
                session. A duplicate comes back as ``action="duplicate"``.
        """
        # Step 1: access gating.
        ChannelIngestionService.assert_access(
            db=db, agent=agent, sender=sender, policy=access_policy
        )

        # Step 2: resolve or create the session.
        session, is_new_session = ChannelIngestionService.resolve_or_create_session(
            db=db,
            agent=agent,
            sender=sender,
            thread_key=thread_key,
            integration_type=integration_type,
            extra_session_kwargs=extra_session_kwargs,
            # The same policy step 1 just gated on. ``_select_session_owner_id``
            # needs the grant object itself, not the fact that a check passed —
            # see its ``channel_caller`` arm.
            access_policy=access_policy,
        )

        # Step 3: delegate message creation + stream initiation. For A2A
        # scoped tokens carry the access_token_id forward so slash commands
        # (e.g. /files) can render token-signed links.
        access_token_id: UUID | None = None
        if sender.kind == "a2a_caller" and access_policy.require_access_token_scope:
            try:
                access_token_id = UUID(access_policy.require_access_token_scope.sub)
            except (TypeError, ValueError):
                access_token_id = None

        result = await SessionService.send_session_message(
            session_id=session.id,
            user_id=session.user_id,
            content=content,
            file_ids=file_ids,
            answers_to_message_id=answers_to_message_id,
            get_fresh_db_session=get_fresh_db_session,
            initiate_streaming=True,
            agent_id=None,  # session is already resolved
            access_token_id=access_token_id,
            backend_base_url=backend_base_url,
            integration_type=integration_type if is_new_session else None,
            uploader_user_id=uploader_user_id,
            redelivered_file_ids=redelivered_file_ids,
            channel_context=context,
            context_binding_id=context_binding_id,
            external_message_id=external_message_id,
            channel_reply_target=channel_reply_target,
            client_message_id=client_message_id,
            dashboard_context=dashboard_context,
            acting_user_id=acting_user_id,
        )

        # Step 4: map the dict return into `IngestionResult`. `message` is a
        # passthrough of `send_session_message`'s `"message"` key — populated
        # for both error and command_executed paths so callers don't need to
        # re-query the session to recover command response text.
        action = result.get("action")
        message_id = result.get("message_id")
        message = result.get("message")
        # "duplicate" stored nothing and kicked nothing: not initiating.
        streaming_initiated = action in ("streaming", "pending")

        return IngestionResult(
            session=session,
            message_id=message_id,
            is_new_session=is_new_session,
            streaming_initiated=streaming_initiated,
            action=action,
            message=message,
            duplicate_pending=bool(result.get("pending")) if action == "duplicate" else False,
        )

    # ------------------------------------------------------------------
    # Session resolution / creation.
    # ------------------------------------------------------------------

    @staticmethod
    def resolve_or_create_session(
        *,
        db: DBSession,
        agent: Agent,
        sender: SessionSender,
        thread_key: UUID | None,
        integration_type: str | None,
        extra_session_kwargs: dict[str, Any] | None = None,
        access_policy: ChannelAccessPolicy | None = None,
    ) -> tuple[Session, bool]:
        """Resolve an existing session or create a new one (plan §4.2).

        Returns `(session, is_new_session)`. On resume, verifies the
        sender matches the existing session per the §4.2 sender-kind table.
        On create, picks the owner and stamps post-create extras (caller_id,
        identity_caller_id, session_metadata) per the same table.

        ``access_policy`` is the same object the caller gated on, forwarded to
        :meth:`_select_session_owner_id`. It is **not** a second access check
        and does not re-run one; it is the evidence a single owner arm needs to
        see before it will honour an ``identity_owner_id`` override. Optional
        because most callers have no identity story at all — and safe to omit,
        because omitting it can only make that arm *refuse*: no policy means no
        grant, and no grant means the override is rejected.
        """
        extra_kwargs = dict(extra_session_kwargs or {})

        if thread_key is not None:
            existing = SessionService.get_session(db, thread_key)
            if existing is None:
                raise ValueError(f"Session not found: {thread_key}")
            ChannelIngestionService._verify_resume_sender(existing, sender)
            return existing, False

        session_owner_id = ChannelIngestionService._select_session_owner_id(
            agent=agent,
            sender=sender,
            extra_session_kwargs=extra_kwargs,
            policy=access_policy,
        )

        session_data = SessionCreate(
            agent_id=agent.id,
            title=extra_kwargs.pop("title", None),
            mode=extra_kwargs.pop("mode", "conversation"),
            guest_share_id=extra_kwargs.pop("guest_share_id", None),
            webapp_share_id=extra_kwargs.pop("webapp_share_id", None),
            dashboard_block_id=extra_kwargs.pop("dashboard_block_id", None),
        )

        # Named args supported by SessionService.create_session.
        create_kwargs: dict[str, Any] = {
            key: extra_kwargs.pop(key)
            for key in (
                "access_token_id",
                "source_task_id",
                "email_thread_id",
                "sender_email",
            )
            if key in extra_kwargs
        }

        # Everything else is a post-create stamp (see `_stamp_new_session`).
        post_create_stamps = extra_kwargs

        session = SessionService.create_session(
            db_session=db,
            user_id=session_owner_id,
            data=session_data,
            integration_type=integration_type,
            **create_kwargs,
        )
        if session is None:
            raise NoActiveEnvironmentError(
                "Failed to create session — agent has no active environment"
            )

        ChannelIngestionService._stamp_new_session(
            db=db,
            session=session,
            post_create_stamps=post_create_stamps,
        )

        logger.info(
            "%s created new session %s for agent %s (sender.kind=%s, integration_type=%s)",
            _LOG_PREFIX,
            session.id,
            agent.id,
            sender.kind,
            integration_type,
        )
        return session, True

    @staticmethod
    def create_identity_session(
        *,
        db: DBSession,
        agent: Agent,
        sender: SessionSender,
        grant: IdentityGrant,
        integration_type: str,
        mode: str = "conversation",
        session_metadata_extra: dict[str, Any] | None = None,
    ) -> Session:
        """Create a session in the identity **owner's** space for a foreign caller.

        The one place identity sessions are built. It used to live inline in
        ``AppMCPRequestHandler._create_identity_session``, which made "a caller
        may hold a session inside somebody else's workspace" an App-MCP-only
        capability; any surface that wanted it would have had to rebuild the
        ownership and stamping rules, and a surface that rebuilt them slightly
        differently is the failure this consolidates away.

        Ownership is the non-obvious part and does not change here:
        ``session.user_id`` is the **identity owner** (the agent runs in their
        space, on their credentials) while ``identity_caller_id`` records who
        is talking. That inversion is why the grant exists and why
        ``assert_access`` re-reads it.

        ``sender`` is a parameter rather than built here because it is the one
        thing that genuinely differs per surface: App MCP passes
        ``SessionSender.from_app_mcp(caller, identity_caller_user_id=caller)``,
        and a channel passes ``SessionSender.from_channel(...)``.
        ``integration_type`` is likewise the caller's to choose — App MCP
        identity sessions stay ``"identity_mcp"``.

        **Where the grant is actually verified.** ``assert_access`` consults
        ``policy.identity_grant`` on both its ``channel_caller`` and its
        ``mcp_caller`` arms, so the call below is a live check whichever
        surface built the sender. The ``mcp_caller`` arm gained it when the
        ``AppAgentRoute`` family was deleted: that arm used to rest on "the
        routing layer verified the caller has a route to this agent", and with
        no routes left the only thing that can authorise a session on somebody
        else's agent is the grant. App MCP additionally re-verifies identity
        per message on *resume*, in ``_check_identity_session_validity``, which
        checks liveness only — the two are complementary, not redundant.

        Raises ``PermissionError`` when the sender kind is unsupported or a
        consulted grant does not re-verify, and ``NoActiveEnvironmentError``
        when the agent has no live environment.

        **The supported kinds are named in ``_IDENTITY_SESSION_SENDER_KINDS``,
        and the check is up front.** ``_select_session_owner_id`` consumes
        ``identity_owner_id`` on the ``mcp_caller`` and ``channel_caller`` arms
        only. A sender whose arm honors no owner override would reach the body,
        create and **commit** a session owned by the caller, and only then trip
        ``_stamp_new_session``'s unknown-key ``ValueError``: a wrong session
        that already exists, plus an unhandled error. Rejecting the kind before
        any write turns that tripwire into a guard — which is why that set and
        the owner arms are edited together, never one without the other.

        **The channel path does not come through here.** Phase 3 routes an
        identity-selected channel message through ``ingest_inbound_message``
        (plan §2.3), the door that also carries the message text and supports
        resume — neither of which this method does. ``channel_caller`` is on
        the allowlist so the two lists agree, not because a channel calls this.
        """
        if sender.kind not in _IDENTITY_SESSION_SENDER_KINDS:
            raise ChannelDecline(
                f"identity session not supported for sender kind {sender.kind!r} "
                f"(supported: {sorted(_IDENTITY_SESSION_SENDER_KINDS)})"
            )

        caller_id = sender.platform_user_id
        if caller_id is None:
            raise ChannelDecline(
                "identity session requires a sender with a platform_user_id"
            )

        # One policy object, handed to both steps. ``assert_access`` decides
        # whether the grant is live; ``_select_session_owner_id`` needs the very
        # same grant to let the owner override through. Building it twice would
        # let the two disagree about which claim is being honoured.
        policy = ChannelAccessPolicy(
            expected_owner_id=agent.owner_id,
            identity_grant=grant,
        )
        ChannelIngestionService.assert_access(
            db=db,
            agent=agent,
            sender=sender,
            policy=policy,
        )
        session, _ = ChannelIngestionService.resolve_or_create_session(
            db=db,
            agent=agent,
            sender=sender,
            thread_key=None,
            integration_type=integration_type,
            access_policy=policy,
            extra_session_kwargs={
                "mode": mode,
                # Owner of the session is the identity owner, not the agent
                # owner (consumed by ``_select_session_owner_id``).
                "identity_owner_id": grant.owner_id,
                # Post-create stamping of identity-specific columns; all three
                # are already in ``_STAMPABLE_COLUMNS``.
                "identity_caller_id": caller_id,
                "identity_binding_id": grant.binding_id,
                "identity_binding_assignment_id": grant.assignment_id,
                "session_metadata_extra": session_metadata_extra or {},
            },
        )
        return session

    @staticmethod
    def assert_access(
        *,
        db: DBSession,
        agent: Agent,
        sender: SessionSender,
        policy: ChannelAccessPolicy,
    ) -> None:
        """Per-kind access check (plan §4.3). Raises on denial.

        ``db`` is required rather than opened here. The ``channel_caller`` arm
        re-reads the identity rows behind ``policy.identity_grant``, and an
        access check that quietly opened its own connection would be deciding
        on a different snapshot from the one the caller is about to create the
        session in — the honest signature is the one that says it reads.
        """
        kind = sender.kind

        if kind == "webui_user":
            if policy.require_owner_match:
                if policy.expected_owner_id is None:
                    raise ChannelDecline(
                        "webui_user requires expected_owner_id when require_owner_match=True"
                    )
                if not (
                    agent.owner_id
                    == policy.expected_owner_id
                    == sender.platform_user_id
                ):
                    raise ChannelDecline(
                        "webui_user owner mismatch: "
                        f"agent.owner_id={agent.owner_id}, "
                        f"expected_owner_id={policy.expected_owner_id}, "
                        f"sender.platform_user_id={sender.platform_user_id}"
                    )
            return

        if kind == "task_executor":
            # Real check, not a fast-path — replicates session_service.py:1250.
            if policy.expected_owner_id is None:
                raise ChannelDecline("task_executor requires policy.expected_owner_id")
            if policy.expected_owner_id != sender.platform_user_id:
                raise ChannelDecline(
                    "task_executor sender does not match expected owner: "
                    f"expected_owner_id={policy.expected_owner_id}, "
                    f"sender.platform_user_id={sender.platform_user_id}"
                )
            return

        if kind == "channel_caller":
            # Same trust shape as `task_executor`: the channel pipeline resolved
            # the sender to their own platform user, and the session must be
            # created/resumed under exactly that user. Never a fast-path — a
            # channel that mis-resolves the sender is denied here.
            if policy.expected_owner_id is None:
                raise ChannelDecline(
                    "channel_caller requires policy.expected_owner_id"
                )
            # Three-way structural invariant, deliberately stricter than
            # `task_executor`: the agent must be the SENDER'S OWN install.
            # Channel routing resolves agents two ways — the caller's installed
            # agents, or a fresh auto-install for the caller — so a legitimate
            # channel agent is always owned by the sender. Asserting it here
            # (rather than trusting the routing layer) means a router that can
            # return someone else's agent can never hand an external caller a
            # session inside another user's workspace *by accident*.
            if (
                agent.owner_id
                == policy.expected_owner_id
                == sender.platform_user_id
            ):
                return

            # The one deliberate exception: an identity grant. Reaching another
            # person's agent is the whole point of identity, so the invariant
            # above cannot be the only door — but the grant does not *weaken*
            # it, because every fact behind the grant is re-read here. The
            # routing decision that produced it and this call are separated by
            # a worker-thread hop and possibly an auto-install wait; the owner
            # may have revoked in between.
            #
            # ``policy.expected_owner_id`` is not compared separately on this
            # arm, and does not need to be: condition 6 below pins
            # ``binding.owner_id == agent.owner_id == grant.owner_id``, and the
            # arm above already established ``expected_owner_id`` is not None.
            # A seventh check tying the two together would be free — it is left
            # out only because the six are the agreed contract, and an
            # authorization check whose condition list drifts from its spec is
            # worse than one that is merely minimal.
            grant = policy.identity_grant
            if grant is None:
                raise ChannelDecline(
                    "channel_caller invariant violated: "
                    f"agent.owner_id={agent.owner_id}, "
                    f"expected_owner_id={policy.expected_owner_id}, "
                    f"sender.platform_user_id={sender.platform_user_id}"
                )

            from app.services.identity.identity_service import IdentityService

            denial = IdentityService.verify_identity_access(
                db,
                owner_id=grant.owner_id,
                binding_id=grant.binding_id,
                assignment_id=grant.assignment_id,
                caller_user_id=sender.platform_user_id,
                agent_id=agent.id,
            )
            if denial:
                raise ChannelDecline(
                    f"channel_caller identity grant rejected: {denial}"
                )
            return

        if kind == "a2a_caller":
            # Scope checks for resume run in `_verify_resume_sender`; new-session
            # token-to-agent allowance is enforced by the routing layer before
            # reaching the service (plan §4.3, §7.4).
            return

        if kind == "mcp_caller":
            # This arm used to lean on ``require_caller_in_route`` — "the App
            # MCP routing layer verified the caller has a route to this agent"
            # — and check nothing but a non-null ``platform_user_id``. With the
            # ``AppAgentRoute`` family deleted there is no route to have been
            # verified, so the guarantee is restated in terms of what actually
            # authorises the session: **the caller owns the agent, or an
            # identity grant says otherwise.**
            #
            # The grant check is the ``channel_caller`` arm's, called rather
            # than copied. A second implementation of "is this identity claim
            # still live" is the thing this file exists to prevent, and the six
            # conditions are the agreed contract for that question on every
            # surface.
            #
            # What this deliberately does NOT do is adopt ``channel_caller``'s
            # three-way ``expected_owner_id`` invariant. App MCP has never
            # satisfied it — its callers hold sessions on agents whose owner is
            # the agent's owner, with ``expected_owner_id`` set from the agent
            # rather than from the sender — so importing it here would be a
            # behaviour change wearing a refactor's clothes.
            if sender.platform_user_id is None:
                raise ChannelDecline(
                    "mcp_caller missing platform_user_id "
                    "(routing layer should have rejected this)"
                )
            if agent.owner_id == sender.platform_user_id:
                return

            grant = policy.identity_grant
            if grant is None:
                raise ChannelDecline(
                    "mcp_caller on a foreign agent with no identity grant: "
                    f"agent.owner_id={agent.owner_id}, "
                    f"sender.platform_user_id={sender.platform_user_id}"
                )

            from app.services.identity.identity_service import IdentityService

            denial = IdentityService.verify_identity_access(
                db,
                owner_id=grant.owner_id,
                binding_id=grant.binding_id,
                assignment_id=grant.assignment_id,
                caller_user_id=sender.platform_user_id,
                agent_id=agent.id,
            )
            if denial:
                raise ChannelDecline(
                    f"mcp_caller identity grant rejected: {denial}"
                )
            return

        if kind == "system_trigger":
            # Fastpath only after asserting the structural invariant — not a skip.
            if not policy.allow_system_trigger_fastpath:
                raise ChannelDecline(
                    "system_trigger requires policy.allow_system_trigger_fastpath=True"
                )
            if not (
                policy.expected_owner_id
                == agent.owner_id
                == sender.platform_user_id
            ):
                raise ChannelDecline(
                    "system_trigger invariant violated: "
                    f"policy.expected_owner_id={policy.expected_owner_id}, "
                    f"agent.owner_id={agent.owner_id}, "
                    f"sender.platform_user_id={sender.platform_user_id}"
                )
            return

        if kind == "platform_user":
            # Reader-fallback / test kind. Opportunistic owner check.
            if (
                policy.require_owner_match
                and policy.expected_owner_id is not None
                and policy.expected_owner_id != sender.platform_user_id
            ):
                raise ChannelDecline(
                    "platform_user owner mismatch: "
                    f"expected_owner_id={policy.expected_owner_id}, "
                    f"sender.platform_user_id={sender.platform_user_id}"
                )
            return

        # `anonymous` is reserved for future use; not supported in Phase 1.
        raise ChannelDecline(f"sender kind not supported in Phase 1: {kind!r}")

    # ------------------------------------------------------------------
    # Internal helpers.
    # ------------------------------------------------------------------

    @staticmethod
    def _select_session_owner_id(
        *,
        agent: Agent,
        sender: SessionSender,
        extra_session_kwargs: dict[str, Any],
        policy: ChannelAccessPolicy | None = None,
    ) -> UUID:
        """Pick `Session.user_id` per the §4.2 sender-kind table.

        ``policy`` is the caller's access policy, and the ``channel_caller``
        arm below requires the grant on it before it will place a session in
        anyone but the sender's space. Nothing else reads it.
        """
        kind = sender.kind

        if kind == "webui_user":
            # Routes may override (e.g. guest-share owner != session caller).
            override = extra_session_kwargs.pop("session_owner_id", None)
            return override or agent.owner_id

        if kind == "task_executor":
            # The executing human — matches today's input_task_service.py:803.
            if sender.platform_user_id is None:
                raise ValueError("task_executor sender must carry platform_user_id")
            return sender.platform_user_id

        if kind == "channel_caller":
            # Normally the external sender's own account: a channel session
            # owned by anyone but the sender would let one external caller
            # reach another user's installs.
            if sender.platform_user_id is None:
                raise ValueError("channel_caller sender must carry platform_user_id")

            # The one exception, added in Phase 3 of
            # ``docs/plans/channels_identity_unification/``: identity routing.
            # The agent belongs to the identity OWNER and runs in their space on
            # their credentials, so the session is theirs — the sender is
            # recorded as ``identity_caller_id`` instead. Session ownership is
            # the inversion the whole feature turns on; see
            # ``create_identity_session``.
            #
            # **The override is admitted only in the presence of the grant that
            # authorizes it, and that is a structural requirement, not a
            # convention.** An earlier version reasoned that ``assert_access``
            # must already have run and therefore the ``== agent.owner_id`` tie
            # was enough. That was true of the callers of the day and of no
            # caller in particular: ``resolve_or_create_session`` is public, has
            # callers outside the channel pipeline, and a future one that built
            # a ``channel_caller`` sender with ``identity_owner_id ==
            # agent.owner_id`` and skipped the access check would have got a
            # *committed* session inside the agent owner's space with nothing
            # verified. Requiring the grant object here means the arm cannot be
            # satisfied without the thing that authorizes it — the same reason
            # ``_IDENTITY_SESSION_SENDER_KINDS`` and this method are edited as
            # one halves-that-move-together pair, applied one level further out.
            #
            # The three ids are pinned to each other, not merely present:
            # ``grant.owner_id == agent.owner_id == identity_owner_id``. A grant
            # naming a different owner than the agent's is not evidence for this
            # override, and ``assert_access`` — which re-reads all six identity
            # conditions, including ``binding.owner_id == agent.owner_id ==
            # grant.owner_id`` — is still what makes it live rather than merely
            # well-shaped.
            # Annotated because ``extra_session_kwargs`` is ``dict[str, Any]``,
            # and the pinning below is this arm's whole point: without a
            # declared type the popped value is ``Any`` and the identity of the
            # three ids is checked against something the type system has
            # stopped looking at. The ``mcp_caller`` arm reuses this binding.
            identity_owner_id: UUID | None = extra_session_kwargs.pop(
                "identity_owner_id", None
            )
            if identity_owner_id is None:
                return sender.platform_user_id
            grant = policy.identity_grant if policy is not None else None
            if grant is None:
                raise ChannelDecline(
                    "channel_caller identity_owner_id requires an identity "
                    "grant on the access policy: "
                    f"identity_owner_id={identity_owner_id}"
                )
            if not (grant.owner_id == agent.owner_id == identity_owner_id):
                raise ChannelDecline(
                    "channel_caller identity owner mismatch: "
                    f"identity_owner_id={identity_owner_id}, "
                    f"agent.owner_id={agent.owner_id}, "
                    f"grant.owner_id={grant.owner_id}"
                )
            return identity_owner_id

        if kind == "a2a_caller":
            # External A2A target types (e.g. identity_mcp, external) own
            # the session under a non-owner user; honor an explicit override
            # when supplied. Core A2A passes nothing and falls back to the
            # agent owner (caller is stamped via access_token_id, not user_id).
            override = extra_session_kwargs.pop("session_owner_id", None)
            return override or agent.owner_id

        if kind == "system_trigger":
            # Cron-fired / handover paths run in the agent owner's space.
            return agent.owner_id

        if kind == "mcp_caller":
            # identity_mcp: session is owned by the identity owner, not the
            # caller. Held to exactly the same structural standard as the
            # ``channel_caller`` arm above, and for the reason spelled out
            # there: this method is reached through the public
            # ``resolve_or_create_session``, so "``assert_access`` must have
            # run first" is a property of today's single caller
            # (``create_identity_session``), not of the arm. Requiring the
            # grant object means the override cannot be taken without the
            # thing that authorizes it.
            #
            # Behaviour is unchanged for that caller: it builds one
            # ``ChannelAccessPolicy`` carrying the same ``grant`` it passes as
            # ``identity_owner_id=grant.owner_id``, and ``assert_access`` has
            # already re-read ``binding.owner_id == agent.owner_id ==
            # grant.owner_id``. The three ids are pinned to each other here,
            # not merely present.
            identity_owner_id = extra_session_kwargs.pop("identity_owner_id", None)
            if identity_owner_id is None:
                return agent.owner_id
            grant = policy.identity_grant if policy is not None else None
            if grant is None:
                raise ChannelDecline(
                    "mcp_caller identity_owner_id requires an identity "
                    "grant on the access policy: "
                    f"identity_owner_id={identity_owner_id}"
                )
            if not (grant.owner_id == agent.owner_id == identity_owner_id):
                raise ChannelDecline(
                    "mcp_caller identity owner mismatch: "
                    f"identity_owner_id={identity_owner_id}, "
                    f"agent.owner_id={agent.owner_id}, "
                    f"grant.owner_id={grant.owner_id}"
                )
            return identity_owner_id

        if kind == "platform_user":
            return sender.platform_user_id or agent.owner_id

        if kind == "anonymous":
            # Guest-share anonymous caller. The route is the only path that
            # builds this kind today; it always supplies
            # `session_owner_id=agent.owner_id` as the override so the session
            # is created in the owner's space.
            override = extra_session_kwargs.pop("session_owner_id", None)
            return override or agent.owner_id

        raise ChannelDecline(f"sender kind not supported in Phase 1: {kind!r}")

    @staticmethod
    def _verify_resume_sender(
        existing: Session, sender: SessionSender
    ) -> None:
        """Verify a resumed session matches the sender (plan §4.2 table).

        Raises `PermissionError` on mismatch.
        """
        kind = sender.kind

        # `channel_caller` resumes like `task_executor`: the bound session must
        # belong to the sender's own user. The channel's thread binding already
        # pins the session id, so this is the second gate on the same fact.
        if kind in ("webui_user", "task_executor", "platform_user", "channel_caller"):
            if existing.user_id != sender.platform_user_id:
                # **One narrow exception, and only for ``channel_caller``.** An
                # identity-routed channel session is owned by the identity
                # OWNER by design (plan §2.3), so this mismatch is the normal
                # shape of every message after the first — without the
                # exception the second message in an HR thread is refused,
                # permanently. It is permitted only when the session names this
                # very sender as its identity caller; nothing wider, and in
                # particular never "the session has an identity caller".
                #
                # This is a *linkage* check, not the authorization. The
                # authorization is `assert_access`, which runs BEFORE this
                # method on every message (`ingest_inbound_message` step 1,
                # ahead of `resolve_or_create_session`) and re-reads the whole
                # grant reconstructed from this row — so a revoked sender is
                # refused regardless of what this arm concludes.
                #
                # **Two independent gates, and it is worth being exact about
                # which covers what — an under-claiming comment on a security
                # boundary invites the wrong one being removed.** The exception
                # is self-standing: its condition compares
                # `existing.identity_caller_id` against the sender on the
                # session row itself, so a deliberately mismatched
                # `(binding, user)` pair — binding owned by X, session owned by
                # HR with `identity_caller_id = X`, called with a sender whose
                # `platform_user_id` is Z — fails the comparison and raises
                # here, with no help from anything upstream.
                #
                # The upstream thread-ownership invariant is what protects the
                # **unchanged non-identity arm** above (`existing.user_id ==
                # sender.platform_user_id`), where the binding pinning
                # `session_id` plus "the sender is the binding's user" is the
                # whole argument. That invariant is enforced, not merely
                # assumed: `ChannelInboundService._ingest` refuses a
                # `user.id != binding.user_id` pair at its own entry, which is
                # where every channel path into this method meets.
                if not (
                    kind == "channel_caller"
                    and existing.identity_caller_id is not None
                    and existing.identity_caller_id == sender.platform_user_id
                ):
                    raise ChannelDecline(
                        f"session.user_id={existing.user_id} does not match "
                        f"sender.platform_user_id={sender.platform_user_id} "
                        f"(kind={kind})"
                    )
            return

        if kind == "mcp_caller":
            # MCP-style resume is handled at the channel edge — App MCP's
            # `_try_resume_session` performs a strict (integration_type,
            # caller-column) match before any service call, and no
            # production path reaches the service with thread_key != None
            # for an mcp_caller sender. If a new MCP channel ever needs
            # service-level resume verification, reintroduce the
            # caller_id / identity_caller_id branch here.
            raise ChannelDecline(
                "mcp_caller resume is not handled by ChannelIngestionService; "
                "channels must perform their own resume verification "
                "(see app_mcp_request_handler._try_resume_session)"
            )

        if kind == "a2a_caller":
            # AccessTokenService.can_access_session runs at the caller's edge
            # (A2A handler's _parse_session_scope). Best-effort lineage check
            # here: external_id should match either the session's
            # access_token_id or the owner's user_id.
            if existing.access_token_id is not None:
                token_id_str = str(existing.access_token_id)
                if (
                    sender.external_id != token_id_str
                    and sender.external_id != str(existing.user_id)
                ):
                    raise ChannelDecline(
                        "a2a_caller resume mismatch: "
                        f"session.access_token_id={existing.access_token_id}, "
                        f"sender.external_id={sender.external_id}"
                    )
            return

        if kind == "system_trigger":
            # System triggers do not resume — every cron fire is a fresh
            # session. If a `thread_key` reaches the service for this kind
            # it is a caller bug.
            raise ChannelDecline(
                "system_trigger does not support thread_key (resume); "
                "every trigger fires a fresh session"
            )

        raise ChannelDecline(f"sender kind not supported in Phase 1: {kind!r}")

    # Columns that callers may stamp directly via `extra_session_kwargs`.
    # Mirrors what A2A's `_stamp_new_session` overrides and App MCP's
    # `_resolve_session` / `_create_identity_session` do today.
    _STAMPABLE_COLUMNS: tuple[str, ...] = (
        "caller_id",
        "identity_caller_id",
        "identity_binding_id",
        "identity_binding_assignment_id",
        # User messages: the message a chat was opened from, and the mark that
        # the chat carries another person's words (an opened message, an
        # outside task). Stamped before the first turn can start.
        "opened_message_id",
        "outside_origin",
    )

    @staticmethod
    def _stamp_new_session(
        *,
        db: DBSession,
        session: Session,
        post_create_stamps: dict[str, Any],
    ) -> None:
        """Consolidated post-create stamping (plan §4.2)."""
        if not post_create_stamps:
            return

        changed = False
        for column in ChannelIngestionService._STAMPABLE_COLUMNS:
            value = post_create_stamps.pop(column, None)
            if value is not None:
                setattr(session, column, value)
                changed = True

        metadata_extra = post_create_stamps.pop("session_metadata_extra", None)
        if metadata_extra:
            session.session_metadata = {
                **(session.session_metadata or {}),
                **metadata_extra,
            }
            changed = True

        if post_create_stamps:
            raise ValueError(
                f"Unknown post-create stamping keys: {sorted(post_create_stamps)}"
            )

        if changed:
            db.add(session)
            db.commit()
            db.refresh(session)


__all__ = [
    "ChannelDecline",
    "ChannelIngestionService",
    "NoActiveEnvironmentError",
]
