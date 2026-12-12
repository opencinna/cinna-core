"""Message drafts: prepared by an agent or the CLI, sent only by their owner.

Invariants (plan J1-J6):

- Nothing leaves before approval: only :meth:`UserMessageDraftService.send`,
  called with the owner's user token, turns a draft into a message, through the
  one send path (:class:`UserMessageSendService`).
- A draft is its owner's only: every read and write filters on the owner, and
  anything else answers 404 ``Draft not found``.
- Agents don't read: drafting answers only ``{status, draft_id, message}``.
- Events and logs carry ids and states, never content.

Who may draft from a chat is :meth:`UserMessageDraftService.may_draft`. A
decision (send, decline, expiry) posts a ``[Cinna]`` continuation into the
chat that drafted it, in the decision's own commit. A CLI draft has no chat and
gets none.
"""
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from sqlalchemy import func
from sqlmodel import Session, col, delete, select

from app.core.config import settings
from app.core.db import create_session
from app.models.agents.agent import Agent
from app.models.environments.environment import AgentEnvironment
from app.models.messages.user_message import (
    UserMessageCreate,
    UserMessageFilePublic,
    UserMessageParticipant,
    UserMessageRole,
)
from app.models.messages.user_message_draft import (
    CLI_SOURCE_LABEL,
    SOURCE_LABEL_MAX_LENGTH,
    AgentMessageDraftCreate,
    RecipientState,
    UserMessageDraft,
    UserMessageDraftAgent,
    UserMessageDraftCreated,
    UserMessageDraftFile,
    UserMessageDraftInput,
    UserMessageDraftListItem,
    UserMessageDraftPublic,
    UserMessageDraftSend,
    UserMessageDraftSent,
    UserMessageDraftSource,
    UserMessageDraftsPublic,
    UserMessageDraftState,
    UserMessageDraftStatus,
    UserMessageDraftStatusFilter,
    UserMessageDraftUpdate,
)
from app.models.messages.user_message_send import UserMessageSend
from app.models.sessions.session import Session as ChatSession
from app.models.sessions.session import SessionMessage
from app.models.users.user import User
from app.services.agents import run_gate
from app.services.artifacts.artifact_ingest import IngestResult, SourceFile
from app.services.messages.user_message_draft_effects import DraftEffects, DraftEvent
from app.services.messages.user_message_errors import (
    UserMessageError,
    not_found,
    recipient_unavailable,
)
from app.services.messages.user_message_locks import lock_users
from app.services.messages.user_message_send_service import (
    UserMessageSendService,
    _hide_parameters,
)
from app.services.messages.user_message_service import UserMessageService
from app.services.messages.user_message_storage import UserMessageStorage
from app.services.messages.user_message_workspace import (
    pull_and_ingest,
    workspace_file_path,
)
from app.services.sessions.session_continuation import (
    post_cinna_notice,
    streaming_message_id,
)
from app.services.users.user_service import UserService

# Integration types whose chat gets a turn for a send or decline: someone is
# there (the owner's own A2A and desktop/mobile "external" chats). Others (schedule, task, webhook, channel) read the notice next turn.
_TURN_INTEGRATIONS = (None, "a2a", "external")
_EXPIRE_BATCH = 200
_CANDIDATES = 5
_FINAL_NOTE = (
    "Nothing has been sent yet. You'll get a [Cinna] message when they send or "
    "decline it; don't call messages_send again for this message."
)
# A CLI draft has no chat, so no continuation: don't promise one.
_CLI_FINAL_NOTE = (
    "Nothing has been sent yet. They approve or decline it in Cinna (web, desktop "
    "or mobile) and you won't be told the outcome here; don't call messages_send "
    "again for this message."
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _who(user: User) -> str:
    """``Name (email)``, or the email when there is no other name."""
    name = user.full_name or user.email
    return user.email if name == user.email else f"{name} ({user.email})"


def _participant(user: User) -> UserMessageParticipant:
    return UserMessageParticipant(id=user.id, name=user.full_name or user.email, email=user.email)


def _draft_not_found() -> UserMessageError:
    return UserMessageError(404, "Draft not found")


def _not_pending() -> UserMessageError:
    return UserMessageError(409, "draft_not_pending")


def _not_writable(draft: UserMessageDraft) -> UserMessageError:
    """409 for a write to a decided draft: expired by the job, or sent/declined."""
    if draft.status == UserMessageDraftStatus.EXPIRED:
        return UserMessageError(409, "draft_expired")
    return _not_pending()


class DraftRefusal(StrEnum):
    """Why a chat may not draft; the value is the API code."""

    INVALID_SESSION = "invalid_session"
    BUILDING_MODE = "building_mode"
    NOT_OWNER_RUN = "not_owner_run"

    @property
    def status(self) -> int:
        return 404 if self is DraftRefusal.INVALID_SESSION else 403


class DraftExpired(UserMessageError):
    """409 ``draft_expired``; the expiry itself has committed, with these effects."""

    def __init__(self, effects: DraftEffects) -> None:
        super().__init__(409, "draft_expired")
        self.effects = effects


@dataclass(frozen=True)
class DraftOrigin:
    """Who prepared a draft, and from where."""

    owner_id: uuid.UUID
    source: str
    source_label: str
    agent_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    agent_message_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Resolution:
    recipient: User | None
    state: str


class UserMessageDraftService:
    # ── Who may draft ──────────────────────────────────────────────

    @staticmethod
    def may_draft(
        db: Session, agent: Agent | None, chat: ChatSession | None, *, live: bool = True
    ) -> DraftRefusal | None:
        """None when this chat's agent may prepare a message now.

        ``live=False`` skips the lease check (rule 4), for offering the tool
        before the run starts; the call itself always checks it.
        """
        if (
            agent is None
            or chat is None
            or chat.agent_id != agent.id
            or chat.user_id != agent.owner_id
        ):
            return DraftRefusal.INVALID_SESSION
        if chat.mode != "conversation":
            return DraftRefusal.BUILDING_MODE
        last = db.exec(
            select(SessionMessage)
            .where(SessionMessage.session_id == chat.id, SessionMessage.role == "user")
            .order_by(col(SessionMessage.sequence_number).desc())
            .limit(1)
        ).first()
        if last is None or not run_gate.is_owner_batch([last], agent):
            return DraftRefusal.NOT_OWNER_RUN
        if live and (
            not run_gate.is_owner_running(agent.id)
            or run_gate.is_someone_else_running(agent.id)
        ):
            return DraftRefusal.NOT_OWNER_RUN
        return None

    # ── Recipient ──────────────────────────────────────────────────

    @staticmethod
    def _reply_counterpart(
        db: Session, owner_id: uuid.UUID, reply_to: uuid.UUID
    ) -> User:
        """The other participant of the message replied to."""
        held = UserMessageService.find_held(db, owner_id, reply_to)
        if held is None:
            raise not_found()
        message, side = held
        other_id = (
            message.recipient_id
            if side.role == UserMessageRole.SENDER
            else message.sender_id
        )
        other = db.get(User, other_id) if other_id else None
        if other is None or not other.is_active:
            raise recipient_unavailable()
        return other

    @classmethod
    def resolve(
        cls, db: Session, owner_id: uuid.UUID, to: str, reply_to: uuid.UUID | None
    ) -> Resolution:
        """Who ``to`` names, at draft time (§3.1)."""
        wanted = to.strip().lower()
        if reply_to is not None:
            other = cls._reply_counterpart(db, owner_id, reply_to)
            if wanted != other.email.lower() and wanted not in (other.full_name or "").lower():
                raise UserMessageError(400, "reply_recipient_mismatch")
            return Resolution(other, RecipientState.RESOLVED)

        by_email = db.exec(
            select(User).where(func.lower(User.email) == wanted, User.is_active == True)  # noqa: E712
        ).first()
        if by_email is not None:
            if by_email.id == owner_id:
                raise UserMessageError(400, "recipient_self")
            return Resolution(by_email, RecipientState.RESOLVED)
        hits = UserService.search_users(
            session=db, query=to, exclude_user_id=owner_id, limit=6
        )
        if len(hits) == 1:
            return Resolution(hits[0], RecipientState.RESOLVED)
        if hits:
            named = [user for user in hits if (user.full_name or "").lower() == wanted]
            if len(named) == 1:
                return Resolution(named[0], RecipientState.RESOLVED)
            return Resolution(None, RecipientState.AMBIGUOUS)
        return Resolution(None, RecipientState.UNKNOWN)

    @classmethod
    def _check_recipient(
        cls, db: Session, draft: UserMessageDraft, recipient_id: uuid.UUID
    ) -> None:
        """The owner's pick of a recipient, at edit time."""
        if recipient_id == draft.owner_id:
            raise UserMessageError(400, "recipient_self")
        recipient = db.get(User, recipient_id)
        if recipient is None or not recipient.is_active:
            raise recipient_unavailable()
        if draft.reply_to is not None:
            other = cls._reply_counterpart(db, draft.owner_id, draft.reply_to)
            if other.id != recipient_id:
                raise UserMessageError(400, "reply_recipient_mismatch")

    # ── Creating ───────────────────────────────────────────────────

    @staticmethod
    def pending_count(db: Session, owner_id: uuid.UUID) -> int:
        """The owner's drafts waiting for approval, past expiry excluded."""
        return db.exec(
            select(func.count())
            .select_from(UserMessageDraft)
            .where(
                UserMessageDraft.owner_id == owner_id,
                UserMessageDraft.status == UserMessageDraftStatus.PENDING,
                col(UserMessageDraft.expires_at) > _utc_now(),
            )
        ).one()

    @staticmethod
    def tool_result_text(
        resolution: Resolution, to: str, source: UserMessageDraftSource
    ) -> str:
        """The sentence the agent (or the CLI) reads (§4.5)."""
        final_note = (
            _CLI_FINAL_NOTE if source == UserMessageDraftSource.CLI else _FINAL_NOTE
        )
        if resolution.recipient is not None:
            return (
                f"Prepared a message to {_who(resolution.recipient)} for the user to "
                f"approve. {final_note}"
            )
        why = (
            f'several people match "{to}"'
            if resolution.state == RecipientState.AMBIGUOUS
            else f'nobody matches "{to}"'
        )
        return (
            f"Prepared a message for the user to approve; {why}, so they will "
            f"choose the recipient. {final_note}"
        )

    @classmethod
    def create(
        cls,
        db: Session,
        origin: DraftOrigin,
        data: UserMessageDraftInput,
        *,
        reply_to: uuid.UUID | None,
        ingest: Callable[[], IngestResult | None],
    ) -> tuple[UserMessageDraftCreated, DraftEffects]:
        """Store a pending draft; ``ingest`` brings its files into scratch."""
        if cls.pending_count(db, origin.owner_id) >= settings.USER_MESSAGE_MAX_PENDING_DRAFTS:
            raise UserMessageError(429, "too_many_drafts")
        resolution = cls.resolve(db, origin.owner_id, data.to, reply_to)
        text = cls.tool_result_text(resolution, data.to, origin.source)
        ingested = ingest()
        draft_id = uuid.uuid4()
        promoted = False
        try:
            # Check and insert under the owner's lock, so racing creates can't pass the cap.
            lock_users(db, origin.owner_id)
            if cls.pending_count(db, origin.owner_id) >= settings.USER_MESSAGE_MAX_PENDING_DRAFTS:
                raise UserMessageError(429, "too_many_drafts")
            now = _utc_now()
            db.add(
                UserMessageDraft(
                    id=draft_id,
                    owner_id=origin.owner_id,
                    source=origin.source,
                    agent_id=origin.agent_id,
                    session_id=origin.session_id,
                    agent_message_id=origin.agent_message_id,
                    source_label=origin.source_label[:SOURCE_LABEL_MAX_LENGTH],
                    to_text=data.to,
                    recipient_id=resolution.recipient.id if resolution.recipient else None,
                    recipient_state=resolution.state,
                    reply_to=reply_to,
                    title=data.title,
                    call_title=" ".join(data.title.split()),
                    summary=data.summary,
                    body=data.body,
                    created_at=now,
                    updated_at=now,
                    expires_at=now
                    + timedelta(seconds=settings.USER_MESSAGE_DRAFT_TTL_SECONDS),
                )
            )
            db.flush()
            for file in ingested.files if ingested else []:
                db.add(
                    UserMessageDraftFile(
                        draft_id=draft_id,
                        path=file["path"],
                        size=file["size"],
                        mime_type=file["mime"],
                        sha256=file["sha256"],
                    )
                )
            db.flush()
            if ingested is not None:
                UserMessageStorage.promote_draft(ingested.tmp_dir, draft_id)
                promoted = True
            db.commit()
        except BaseException as exc:
            db.rollback()
            if promoted:
                UserMessageStorage.remove_draft(draft_id)
            _hide_parameters(exc)
            raise
        finally:
            if ingested is not None:
                UserMessageStorage.discard_tmp(ingested.tmp_dir)
        event = DraftEvent(
            True, origin.owner_id, draft_id, origin.session_id, UserMessageDraftStatus.PENDING
        )
        return (
            UserMessageDraftCreated(draft_id=draft_id, message=text),
            DraftEffects(events=(event,)),
        )

    @classmethod
    def create_from_agent(
        cls,
        db: Session,
        *,
        agent: Agent,
        environment: AgentEnvironment,
        data: AgentMessageDraftCreate,
    ) -> tuple[UserMessageDraftCreated, DraftEffects]:
        """``POST /agent/messages/drafts``: the agent's ``messages_send``."""
        chat = db.get(ChatSession, data.session_id)
        refusal = cls.may_draft(db, agent, chat)
        if refusal is not None:
            raise UserMessageError(refusal.status, refusal.value)
        assert chat is not None
        if data.reply_to is not None and data.reply_to != chat.opened_message_id:
            raise UserMessageError(400, "reply_to_not_opened")
        paths = [workspace_file_path(path) for path in data.files]
        origin = DraftOrigin(
            owner_id=agent.owner_id,
            source=UserMessageDraftSource.AGENT,
            source_label=agent.name,
            agent_id=agent.id,
            session_id=chat.id,
            agent_message_id=streaming_message_id(db, chat.id),
        )
        return cls.create(
            db,
            origin,
            data,
            reply_to=data.reply_to,
            ingest=lambda: pull_and_ingest(environment, paths) if paths else None,
        )

    @classmethod
    def create_from_cli(
        cls,
        db: Session,
        *,
        owner: User,
        agent: Agent | None,
        data: UserMessageDraftInput,
        files: list[SourceFile],
    ) -> tuple[UserMessageDraftCreated, DraftEffects]:
        """The CLI's drafts: an account token (no agent) or a per-agent token."""
        origin = DraftOrigin(
            owner_id=owner.id,
            source=UserMessageDraftSource.CLI,
            source_label=agent.name if agent is not None else CLI_SOURCE_LABEL,
            agent_id=agent.id if agent is not None else None,
        )
        return cls.create(
            db,
            origin,
            data,
            reply_to=None,
            ingest=lambda: UserMessageSendService.ingest(files),
        )

    # ── Reading ────────────────────────────────────────────────────

    @staticmethod
    def _status(draft: UserMessageDraft, now: datetime) -> str:
        if draft.status == UserMessageDraftStatus.PENDING and draft.expires_at <= now:
            return UserMessageDraftStatus.EXPIRED
        return draft.status

    @classmethod
    def _present_fields(
        cls, db: Session, drafts: Sequence[UserMessageDraft]
    ) -> list[dict]:
        now = _utc_now()
        user_ids = {d.recipient_id for d in drafts if d.recipient_id}
        people = {
            user.id: _participant(user)
            for user in db.exec(select(User).where(col(User.id).in_(user_ids)))
        }
        agent_ids = {d.agent_id for d in drafts if d.agent_id}
        agents = {
            row[0]: UserMessageDraftAgent(id=row[0], name=row[1])
            for row in db.exec(
                select(Agent.id, Agent.name).where(col(Agent.id).in_(agent_ids))
            )
        }
        files: dict[uuid.UUID, list[UserMessageFilePublic]] = {}
        for file in db.exec(
            select(UserMessageDraftFile)
            .where(col(UserMessageDraftFile.draft_id).in_([d.id for d in drafts]))
            .order_by(col(UserMessageDraftFile.path))
        ):
            files.setdefault(file.draft_id, []).append(
                UserMessageFilePublic(
                    id=file.id, name=file.path, size=file.size, mime_type=file.mime_type
                )
            )
        return [
            {
                "id": d.id,
                "status": cls._status(d, now),
                "source": d.source,
                "agent": agents.get(d.agent_id) if d.agent_id else None,
                "session_id": d.session_id,
                "source_label": d.source_label,
                "to": d.to_text,
                "recipient": people.get(d.recipient_id) if d.recipient_id else None,
                "recipient_state": d.recipient_state,
                "reply_to": d.reply_to,
                "title": d.title,
                "call_title": d.call_title,
                "summary": d.summary,
                "files": files.get(d.id, []),
                "edited": d.edited,
                "message_id": d.message_id,
                "agent_message_id": d.agent_message_id,
                "created_at": d.created_at,
                "updated_at": d.updated_at,
                "expires_at": d.expires_at,
                "decided_at": d.decided_at,
            }
            for d in drafts
        ]

    @classmethod
    def present(cls, db: Session, draft: UserMessageDraft) -> UserMessageDraftPublic:
        fields = cls._present_fields(db, [draft])[0]
        candidates: list[UserMessageParticipant] = []
        if fields["status"] == UserMessageDraftStatus.PENDING:
            candidates = [
                _participant(user)
                for user in UserService.search_users(
                    session=db,
                    query=draft.to_text,
                    exclude_user_id=draft.owner_id,
                    limit=_CANDIDATES,
                )
            ]
        return UserMessageDraftPublic(**fields, body=draft.body, candidates=candidates)

    @staticmethod
    def _owned(
        db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID, *, lock: bool = False
    ) -> UserMessageDraft:
        statement = select(UserMessageDraft).where(
            UserMessageDraft.id == draft_id, UserMessageDraft.owner_id == owner_id
        )
        if lock:
            statement = statement.with_for_update()
        draft = db.exec(statement.execution_options(populate_existing=True)).first()
        if draft is None:
            raise _draft_not_found()
        return draft

    @classmethod
    def get(cls, db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID) -> UserMessageDraftPublic:
        return cls.present(db, cls._owned(db, owner_id, draft_id))

    @classmethod
    def list_drafts(
        cls,
        db: Session,
        owner_id: uuid.UUID,
        *,
        status: UserMessageDraftStatusFilter,
        session_id: uuid.UUID | None,
        agent_message_id: uuid.UUID | None,
        skip: int,
        limit: int,
    ) -> UserMessageDraftsPublic:
        """Newest first."""
        where = [col(UserMessageDraft.owner_id) == owner_id]
        if status == "pending":
            where += [
                col(UserMessageDraft.status) == UserMessageDraftStatus.PENDING,
                col(UserMessageDraft.expires_at) > _utc_now(),
            ]
        if session_id is not None:
            where.append(col(UserMessageDraft.session_id) == session_id)
        if agent_message_id is not None:
            where.append(col(UserMessageDraft.agent_message_id) == agent_message_id)
        drafts = db.exec(
            select(UserMessageDraft)
            .where(*where)
            .order_by(col(UserMessageDraft.created_at).desc(), col(UserMessageDraft.id).desc())
            .offset(skip)
            .limit(limit)
        ).all()
        count = db.exec(select(func.count()).select_from(UserMessageDraft).where(*where)).one()
        return UserMessageDraftsPublic(
            data=[UserMessageDraftListItem(**f) for f in cls._present_fields(db, drafts)],
            count=count,
        )

    @classmethod
    def get_file(
        cls, db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID, file_id: uuid.UUID
    ) -> tuple[Path, str]:
        """A draft's file on disk, and the name to download it as."""
        cls._owned(db, owner_id, draft_id)
        file = db.exec(
            select(UserMessageDraftFile).where(
                UserMessageDraftFile.id == file_id, UserMessageDraftFile.draft_id == draft_id
            )
        ).first()
        path = UserMessageStorage.draft_file_path(draft_id, file.path) if file else None
        if file is None or path is None:
            raise UserMessageError(404, "File not found")
        return path, file.path.rsplit("/", 1)[-1]

    @classmethod
    def cli_status(
        cls,
        db: Session,
        owner_id: uuid.UUID,
        draft_id: uuid.UUID,
        agent_id: uuid.UUID | None,
    ) -> UserMessageDraftState:
        """A CLI draft's outcome, for the token that made it; else 404."""
        draft = db.exec(
            select(UserMessageDraft).where(
                UserMessageDraft.id == draft_id,
                UserMessageDraft.owner_id == owner_id,
                UserMessageDraft.source == UserMessageDraftSource.CLI,
                UserMessageDraft.agent_id == agent_id
                if agent_id is not None
                else col(UserMessageDraft.agent_id).is_(None),
            )
        ).first()
        if draft is None:
            raise _draft_not_found()
        return UserMessageDraftState(draft_id=draft.id, status=cls._status(draft, _utc_now()))

    # ── Deciding ───────────────────────────────────────────────────

    @staticmethod
    def _continuation_text(
        draft: UserMessageDraft, status: str, recipient: User | None
    ) -> str:
        if status == UserMessageDraftStatus.SENT:
            who = _who(recipient) if recipient is not None else "the recipient"
            text = f'The user sent your message "{draft.title}" to {who}.'
            return text + (" They edited it before sending." if draft.edited else "")
        if status == UserMessageDraftStatus.DECLINED:
            return (
                f'The user declined your message "{draft.title}"; it was not sent. '
                "Don't send it again unless they ask."
            )
        return (
            f'Your message "{draft.title}" was not approved within 7 days and has '
            "expired; it was not sent. Prepare it again only if the user asks."
        )

    @classmethod
    def _decide(
        cls, db: Session, draft: UserMessageDraft, status: str, now: datetime
    ) -> DraftEffects:
        """Make ``draft`` final and post its continuation (uncommitted)."""
        draft.status = status
        draft.decided_at = now
        draft.updated_at = now
        turns: tuple[uuid.UUID, ...] = ()
        chat = db.get(ChatSession, draft.session_id) if draft.session_id else None
        if chat is not None and draft.continuation_message_id is None:
            recipient = db.get(User, draft.recipient_id) if draft.recipient_id else None
            notice = post_cinna_notice(
                db,
                chat.id,
                cls._continuation_text(draft, status, recipient),
                {
                    "kind": "message_draft",
                    "draft_id": str(draft.id),
                    "state": status,
                    "title": draft.title,
                    "message_id": str(draft.message_id)
                    if status == UserMessageDraftStatus.SENT and draft.message_id
                    else None,
                },
            )
            if notice is not None:
                draft.continuation_message_id = notice.id
                if (
                    status != UserMessageDraftStatus.EXPIRED
                    and chat.integration_type in _TURN_INTEGRATIONS
                ):
                    turns = (chat.id,)
        db.add(draft)
        return DraftEffects(
            events=(DraftEvent(False, draft.owner_id, draft.id, draft.session_id, status),),
            removed_draft_ids=(draft.id,),
            turn_session_ids=turns,
        )

    @classmethod
    def _expire_if_due(cls, db: Session, draft: UserMessageDraft) -> None:
        """Lazy expiry before a write: commit it, then answer 409 ``draft_expired``."""
        now = _utc_now()
        if not (draft.status == UserMessageDraftStatus.PENDING and draft.expires_at <= now):
            return
        locked = cls._owned(db, draft.owner_id, draft.id, lock=True)
        if locked.status != UserMessageDraftStatus.PENDING:
            db.rollback()
            raise _not_pending()
        effects = cls._decide(db, locked, UserMessageDraftStatus.EXPIRED, now)
        db.commit()
        raise DraftExpired(effects)

    @classmethod
    def _writable(
        cls, db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID
    ) -> UserMessageDraft:
        """The pending draft, locked; 409 when it isn't (expiring it on the way)."""
        draft = cls._owned(db, owner_id, draft_id, lock=True)
        cls._expire_if_due(db, draft)
        if draft.status != UserMessageDraftStatus.PENDING:
            db.rollback()
            raise _not_writable(draft)
        return draft

    @staticmethod
    def _apply_edits(
        db: Session, draft: UserMessageDraft, data: UserMessageDraftUpdate
    ) -> bool:
        """Apply the owner's edits to ``draft``; True when anything changed.

        Choosing the recipient of a draft that had none is not an edit.
        """
        edited = False
        if data.recipient_id is not None and data.recipient_id != draft.recipient_id:
            edited = draft.recipient_id is not None
            draft.recipient_id = data.recipient_id
            draft.recipient_state = RecipientState.RESOLVED
        for name in ("title", "summary", "body"):
            value = getattr(data, name)
            if value is not None and value != getattr(draft, name):
                setattr(draft, name, value)
                edited = True
        if data.remove_file_ids:
            removed = db.exec(
                delete(UserMessageDraftFile)
                .where(
                    col(UserMessageDraftFile.draft_id) == draft.id,
                    col(UserMessageDraftFile.id).in_(data.remove_file_ids),
                )
                .returning(col(UserMessageDraftFile.id))
            ).all()
            edited = edited or bool(removed)
        if edited:
            draft.edited = True
        return edited

    @classmethod
    def update(
        cls,
        db: Session,
        owner_id: uuid.UUID,
        draft_id: uuid.UUID,
        data: UserMessageDraftUpdate,
    ) -> tuple[UserMessageDraftPublic, DraftEffects]:
        """PATCH: edit a pending draft."""
        draft = cls._writable(db, owner_id, draft_id)
        if data.recipient_id is not None and data.recipient_id != draft.recipient_id:
            try:
                cls._check_recipient(db, draft, data.recipient_id)
            except UserMessageError:
                db.rollback()
                raise
        before = (draft.recipient_id, draft.title, draft.summary, draft.body)
        changed = cls._apply_edits(db, draft, data)
        changed = changed or before != (draft.recipient_id, draft.title, draft.summary, draft.body)
        if changed:
            draft.updated_at = _utc_now()
            db.add(draft)
        try:
            db.commit()
        except BaseException as exc:
            db.rollback()
            _hide_parameters(exc)
            raise
        effects = (
            DraftEffects(
                events=(
                    DraftEvent(
                        False, owner_id, draft.id, draft.session_id, draft.status
                    ),
                )
            )
            if changed
            else DraftEffects()
        )
        return cls.present(db, draft), effects

    @classmethod
    def decline(
        cls, db: Session, owner_id: uuid.UUID, draft_id: uuid.UUID
    ) -> tuple[UserMessageDraftPublic, DraftEffects]:
        """Decline a pending draft; declining again answers it unchanged."""
        draft = cls._owned(db, owner_id, draft_id, lock=True)
        if draft.status == UserMessageDraftStatus.DECLINED:
            db.rollback()
            return cls.present(db, draft), DraftEffects()
        cls._expire_if_due(db, draft)
        if draft.status != UserMessageDraftStatus.PENDING:
            db.rollback()
            raise _not_writable(draft)
        effects = cls._decide(db, draft, UserMessageDraftStatus.DECLINED, _utc_now())
        db.commit()
        return cls.present(db, draft), effects

    @classmethod
    def _replay(
        cls, db: Session, owner_id: uuid.UUID, draft: UserMessageDraft, client_ref: str
    ) -> UserMessageDraftSent | None:
        """The answer to a repeated send of a sent draft; None when it isn't one."""
        earlier = db.exec(
            select(UserMessageSend).where(
                UserMessageSend.sender_id == owner_id,
                UserMessageSend.client_ref == client_ref,
            )
        ).first()
        if earlier is None or earlier.message_id != draft.message_id:
            return None
        held = UserMessageService.find_held(db, owner_id, earlier.message_id)
        if held is None:  # the owner deleted it; never send it twice
            raise UserMessageError(409, "client_ref_used")
        return UserMessageDraftSent(
            draft=cls.present(db, draft),
            message=UserMessageService.present(db, [held])[0],
        )

    @classmethod
    def send(
        cls,
        db: Session,
        owner: User,
        draft_id: uuid.UUID,
        data: UserMessageDraftSend,
    ) -> tuple[UserMessageDraftSent, bool, DraftEffects]:
        """Send a draft through the one send path. Returns ``(sent, created, effects)``.

        Every send-service refusal passes through unchanged and leaves the
        draft pending.
        """
        draft = cls._owned(db, owner.id, draft_id)
        cls._expire_if_due(db, draft)
        if draft.status == UserMessageDraftStatus.SENT:
            replay = cls._replay(db, owner.id, draft, data.client_ref)
            if replay is not None:
                return replay, False, DraftEffects()
        if draft.status != UserMessageDraftStatus.PENDING:
            raise _not_writable(draft)
        seen_updated_at = draft.updated_at

        recipient_id = data.recipient_id or draft.recipient_id
        if recipient_id is None:
            raise UserMessageError(422, "recipient_required")
        payload = UserMessageCreate(
            client_ref=data.client_ref,
            recipient_id=recipient_id,
            title=data.title if data.title is not None else draft.title,
            summary=data.summary if data.summary is not None else draft.summary,
            body=data.body if data.body is not None else draft.body,
            reply_to=draft.reply_to,
        )
        removed = set(data.remove_file_ids)
        kept = [
            {"path": f.path, "size": f.size, "mime": f.mime_type, "sha256": f.sha256}
            for f in db.exec(
                select(UserMessageDraftFile).where(UserMessageDraftFile.draft_id == draft.id)
            ).all()
            if f.id not in removed
        ]
        ingested = cls._linked(db, owner.id, draft_id, kept)
        decided: list[DraftEffects] = []

        def before_commit(session: Session, message_id: uuid.UUID, now: datetime) -> None:
            decided.clear()
            locked = cls._owned(session, owner.id, draft_id, lock=True)
            if locked.status != UserMessageDraftStatus.PENDING:
                raise _not_writable(locked)
            if locked.updated_at != seen_updated_at:
                raise UserMessageError(409, "draft_changed")
            cls._apply_edits(
                session,
                locked,
                UserMessageDraftUpdate(
                    recipient_id=recipient_id,
                    title=payload.title,
                    summary=payload.summary,
                    body=payload.body,
                    remove_file_ids=list(removed),
                ),
            )
            locked.message_id = message_id
            decided.append(cls._decide(session, locked, UserMessageDraftStatus.SENT, now))

        result = UserMessageSendService.send_prepared(
            db,
            owner,
            payload,
            ingested,
            origin_session_id=draft.session_id,
            before_commit=before_commit,
        )
        draft = cls._owned(db, owner.id, draft_id)
        if not result.created:
            # The ref was already used: for this draft (a replay), or not.
            if draft.status == UserMessageDraftStatus.SENT and draft.message_id == result.message.id:
                return (
                    UserMessageDraftSent(draft=cls.present(db, draft), message=result.message),
                    False,
                    DraftEffects(),
                )
            raise UserMessageError(409, "client_ref_used")
        effects = DraftEffects(message=result.effects)
        for one in decided:
            effects = effects + one
        return (
            UserMessageDraftSent(draft=cls.present(db, draft), message=result.message),
            True,
            effects,
        )

    @classmethod
    def _linked(
        cls,
        db: Session,
        owner_id: uuid.UUID,
        draft_id: uuid.UUID,
        files: list[dict],
    ) -> IngestResult | None:
        """The draft's files as send scratch: hard links, no second copy."""
        if not files:
            return None
        try:
            tmp = UserMessageStorage.link_draft_to_tmp(draft_id, [f["path"] for f in files])
        except FileNotFoundError:
            # Decided meanwhile, and its folder already removed.
            if cls._owned(db, owner_id, draft_id).status != UserMessageDraftStatus.PENDING:
                raise _not_pending() from None
            raise
        return IngestResult(tmp_dir=tmp, files=files)

    # ── Expiry ─────────────────────────────────────────────────────

    @classmethod
    def expire_due(cls, db: Session | None = None) -> DraftEffects:
        """Expire the pending drafts past ``expires_at`` (one batch); commits.

        ``SKIP LOCKED``: a draft being decided right now is left to that
        decision, and a second worker is harmless. The caller runs the effects
        (:func:`run_draft_post_commit`); expiry never starts a turn.
        """
        if db is None:
            with create_session() as session:
                return cls.expire_due(session)
        now = _utc_now()
        drafts = db.exec(
            select(UserMessageDraft)
            .where(
                UserMessageDraft.status == UserMessageDraftStatus.PENDING,
                col(UserMessageDraft.expires_at) <= now,
            )
            .order_by(col(UserMessageDraft.expires_at))
            .limit(_EXPIRE_BATCH)
            .with_for_update(skip_locked=True)
        ).all()
        effects = DraftEffects()
        for draft in drafts:
            effects = effects + cls._decide(db, draft, UserMessageDraftStatus.EXPIRED, now)
        db.commit()
        return effects
