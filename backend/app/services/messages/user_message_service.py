"""User messages: list, read, update, delete, mute, and what outlives an account.

Sending is in :mod:`.user_message_send_service`.

Two invariants hold everywhere here. Access is holding a
:class:`UserMessageSide` row; without one the message does not exist (404).
And nothing one side does is visible to the other: a response is built from
the caller's own side row only.
"""
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, exists, func, or_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from sqlmodel import Session, col, delete, select

from app.core.config import settings
from app.models.messages.user_message import (
    UserMessage,
    UserMessageBox,
    UserMessageFile,
    UserMessageFilePublic,
    UserMessageListItem,
    UserMessageParticipant,
    UserMessagePublic,
    UserMessageRole,
    UserMessageSide,
    UserMessagesPublic,
    UserMessageThreadPublic,
    UserMessageUpdate,
)
from app.models.messages.user_message_draft import (
    UserMessageDraft,
    UserMessageDraftStatus,
)
from app.models.messages.user_message_mute import (
    UserMessageMute,
    UserMessageMutePublic,
    UserMessageMutesPublic,
)
from app.models.messages.user_message_send import UserMessageSend
from app.models.users.user import User
from app.services.messages.user_message_errors import UserMessageError, not_found
from app.services.messages.user_message_locks import lock_users, user_locks
from app.services.messages.user_message_post_commit import (
    UserMessageEffects,
    UserMessageRef,
)
from app.services.messages.user_message_storage import UserMessageStorage

LEDGER_RETENTION = timedelta(days=30)

Held = tuple[UserMessage, UserMessageSide]


def _participant(user_id: uuid.UUID, full_name: str | None, email: str) -> UserMessageParticipant:
    return UserMessageParticipant(id=user_id, name=full_name or email, email=email)


def _in_box(box: UserMessageBox) -> list[Any]:
    if box == "archived":
        return [col(UserMessageSide.archived_at).is_not(None)]
    role = UserMessageRole.RECIPIENT if box == "inbox" else UserMessageRole.SENDER
    return [
        col(UserMessageSide.role) == role,
        col(UserMessageSide.archived_at).is_(None),
    ]


class UserMessageService:
    # ── Building responses ─────────────────────────────────────────

    @classmethod
    def _present_fields(cls, session: Session, held: Sequence[Held]) -> list[dict[str, Any]]:
        """The fields of each message as the owner of its side sees it, minus the body."""
        message_ids = [message.id for message, _ in held]
        user_ids = {
            user_id
            for message, _ in held
            for user_id in (message.sender_id, message.recipient_id)
            if user_id
        }
        people = {
            row[0]: _participant(*row)
            for row in session.exec(
                select(User.id, User.full_name, User.email).where(
                    col(User.id).in_(user_ids)
                )
            )
        }
        files: dict[uuid.UUID, list[UserMessageFilePublic]] = {}
        for file in session.exec(
            select(UserMessageFile)
            .where(col(UserMessageFile.message_id).in_(message_ids))
            .order_by(col(UserMessageFile.path))
        ):
            files.setdefault(file.message_id, []).append(
                UserMessageFilePublic(
                    id=file.id, name=file.path, size=file.size, mime_type=file.mime_type
                )
            )
        reply_origins = cls._reply_origins(session, held)
        return [
            {
                "id": message.id,
                "thread_id": message.thread_id,
                "reply_to": message.reply_to,
                "sender": people.get(message.sender_id) if message.sender_id else None,
                "recipient": people.get(message.recipient_id)
                if message.recipient_id
                else None,
                "title": message.title,
                "summary": message.summary,
                "files": files.get(message.id, []),
                "created_at": message.created_at,
                "updated_at": side.updated_at,
                "read_at": side.read_at,
                "handled_at": side.handled_at,
                "archived": side.archived_at is not None,
                "origin_session_id": side.origin_session_id
                if side.role == UserMessageRole.SENDER
                else None,
                "reply_to_origin_session_id": reply_origins.get(
                    (side.user_id, message.reply_to)
                )
                if side.role == UserMessageRole.RECIPIENT and message.reply_to
                else None,
            }
            for message, side in held
        ]

    @staticmethod
    def _reply_origins(
        session: Session, held: Sequence[Held]
    ) -> dict[tuple[uuid.UUID, uuid.UUID], uuid.UUID]:
        """For received replies: the chat that drafted the message they answer.

        Keyed by ``(user, replied-to message)`` and read from that user's own
        sender side, so nothing of the other side is disclosed.
        """
        wanted = {
            (side.user_id, message.reply_to)
            for message, side in held
            if side.role == UserMessageRole.RECIPIENT and message.reply_to
        }
        if not wanted:
            return {}
        rows = session.exec(
            select(
                UserMessageSide.user_id,
                UserMessageSide.message_id,
                UserMessageSide.origin_session_id,
            ).where(
                col(UserMessageSide.user_id).in_({user for user, _ in wanted}),
                col(UserMessageSide.message_id).in_({mid for _, mid in wanted}),
                col(UserMessageSide.role) == UserMessageRole.SENDER,
                col(UserMessageSide.origin_session_id).is_not(None),
            )
        ).all()
        return {
            (user_id, message_id): origin
            for user_id, message_id, origin in rows
            if origin is not None and (user_id, message_id) in wanted
        }

    @classmethod
    def present(cls, session: Session, held: Sequence[Held]) -> list[UserMessagePublic]:
        return [
            UserMessagePublic(**fields, body=message.body)
            for fields, (message, _) in zip(
                cls._present_fields(session, held), held, strict=True
            )
        ]

    # ── Reading ────────────────────────────────────────────────────

    @staticmethod
    def find_held(session: Session, user_id: uuid.UUID, message_id: uuid.UUID) -> Held | None:
        """The message and the caller's side, as committed now; None if they hold none."""
        return session.exec(
            select(UserMessage, UserMessageSide)
            .join(UserMessageSide, col(UserMessageSide.message_id) == UserMessage.id)
            .where(UserMessage.id == message_id, UserMessageSide.user_id == user_id)
            .execution_options(populate_existing=True)
        ).first()

    @classmethod
    def _held(cls, session: Session, user_id: uuid.UUID, message_id: uuid.UUID) -> Held:
        held = cls.find_held(session, user_id, message_id)
        if held is None:
            raise not_found()
        return held

    @classmethod
    def get(cls, session: Session, user_id: uuid.UUID, message_id: uuid.UUID) -> UserMessagePublic:
        return cls.present(session, [cls._held(session, user_id, message_id)])[0]

    @classmethod
    def get_thread(
        cls, session: Session, user_id: uuid.UUID, thread_id: uuid.UUID
    ) -> UserMessageThreadPublic:
        """The thread's messages the caller still holds, oldest first."""
        held = session.exec(
            select(UserMessage, UserMessageSide)
            .join(UserMessageSide, col(UserMessageSide.message_id) == UserMessage.id)
            .where(UserMessage.thread_id == thread_id, UserMessageSide.user_id == user_id)
            .order_by(col(UserMessage.created_at), col(UserMessage.id))
        ).all()
        if not held:
            raise not_found()
        return UserMessageThreadPublic(data=cls.present(session, held), count=len(held))

    @classmethod
    def get_file(
        cls,
        session: Session,
        user_id: uuid.UUID,
        message_id: uuid.UUID,
        file_id: uuid.UUID,
    ) -> tuple[Path, str]:
        """An attached file on disk, and the name to download it as."""
        cls._held(session, user_id, message_id)
        file = session.exec(
            select(UserMessageFile).where(
                UserMessageFile.id == file_id, UserMessageFile.message_id == message_id
            )
        ).first()
        path = UserMessageStorage.file_path(message_id, file.path) if file else None
        if file is None or path is None:
            raise UserMessageError(404, "File not found")
        return path, file.path.rsplit("/", 1)[-1]

    @classmethod
    def list_messages(
        cls,
        session: Session,
        user_id: uuid.UUID,
        *,
        box: UserMessageBox,
        updated_since: datetime | None,
        updated_since_id: uuid.UUID | None,
        skip: int | None,
        limit: int,
    ) -> UserMessagesPublic:
        """Newest first, or ascending by ``(updated_at, id)`` with a cursor."""
        if updated_since is None and updated_since_id is not None:
            raise UserMessageError(422, "updated_since_id requires updated_since")
        if updated_since is not None and skip is not None:
            raise UserMessageError(422, "skip cannot be combined with updated_since")

        updated_at = col(UserMessageSide.updated_at)
        message_id = col(UserMessageSide.message_id)
        where = [col(UserMessageSide.user_id) == user_id, *_in_box(box)]
        order_by: tuple[Any, ...] = (
            col(UserMessage.created_at).desc(),
            col(UserMessage.id).desc(),
        )
        if updated_since is not None:
            if updated_since.tzinfo is None:
                updated_since = updated_since.replace(tzinfo=UTC)
            after = updated_at > updated_since
            if updated_since_id is not None:
                after = or_(
                    after,
                    and_(updated_at == updated_since, message_id > updated_since_id),
                )
            where.append(after)
            order_by = (updated_at, message_id)

        held = session.exec(
            select(UserMessage, UserMessageSide)
            .join(UserMessageSide, message_id == UserMessage.id)
            .where(*where)
            .options(defer(UserMessage.body))  # type: ignore[arg-type]
            .order_by(*order_by)
            .offset(skip or 0)
            .limit(limit)
        ).all()
        count = session.exec(
            select(func.count()).select_from(UserMessageSide).where(*where)
        ).one()
        waiting_count = session.exec(
            select(func.count())
            .select_from(UserMessageSide)
            .where(
                col(UserMessageSide.user_id) == user_id,
                *_in_box("inbox"),
                col(UserMessageSide.handled_at).is_(None),
            )
        ).one()
        drafts_pending_count = session.exec(
            select(func.count())
            .select_from(UserMessageDraft)
            .where(
                col(UserMessageDraft.owner_id) == user_id,
                col(UserMessageDraft.status) == UserMessageDraftStatus.PENDING,
                col(UserMessageDraft.expires_at) > datetime.now(UTC),
            )
        ).one()
        return UserMessagesPublic(
            data=[
                UserMessageListItem(**fields)
                for fields in cls._present_fields(session, held)
            ],
            count=count,
            waiting_count=waiting_count,
            drafts_pending_count=drafts_pending_count,
        )

    # ── The caller's own side ──────────────────────────────────────

    @staticmethod
    def mark_handled(side: UserMessageSide, now: datetime) -> bool:
        """Set what is still unset; False when nothing changed. Needs the user's lock."""
        if side.handled_at is not None:
            return False
        side.handled_at = now
        side.read_at = side.read_at or now
        side.updated_at = now
        return True

    @classmethod
    def update(
        cls,
        session: Session,
        user_id: uuid.UUID,
        message_id: uuid.UUID,
        data: UserMessageUpdate,
    ) -> tuple[UserMessagePublic, UserMessageEffects]:
        with user_locks(session, user_id) as now:
            message, side = cls._held(session, user_id, message_id)
            if (data.read or data.handled) and side.role != UserMessageRole.RECIPIENT:
                raise UserMessageError(400, "recipient_only")
            changed = bool(data.handled) and cls.mark_handled(side, now)
            if data.read and side.read_at is None:
                side.read_at = now
                changed = True
            if data.archived is not None and data.archived != (
                side.archived_at is not None
            ):
                side.archived_at = now if data.archived else None
                changed = True
            if changed:
                side.updated_at = now
                session.add(side)
                session.flush()
            public = cls.present(session, [(message, side)])[0]
        updated = (UserMessageRef(user_id, message_id),) if changed else ()
        return public, UserMessageEffects(updated=updated)

    @classmethod
    def delete(
        cls, session: Session, user_id: uuid.UUID, message_id: uuid.UUID
    ) -> UserMessageEffects:
        """Drop the caller's copy; purge the message when it was the last one."""
        message, _ = cls._held(session, user_id, message_id)
        # Both participants: two simultaneous deletes must not each see the
        # other as still holding a copy.
        with user_locks(session, user_id, message.sender_id, message.recipient_id):
            message, side = cls._held(session, user_id, message_id)
            session.delete(side)
            session.flush()
            purged = not session.exec(
                select(exists().where(col(UserMessageSide.message_id) == message_id))
            ).one()
            if purged:
                session.delete(message)
        return UserMessageEffects(
            updated=(UserMessageRef(user_id, message_id),),
            purged_message_ids=(message_id,) if purged else (),
        )

    # ── Mutes ──────────────────────────────────────────────────────

    @staticmethod
    def list_mutes(session: Session, user_id: uuid.UUID) -> UserMessageMutesPublic:
        rows = session.exec(
            select(UserMessageMute.created_at, User.id, User.full_name, User.email)
            .join(User, col(User.id) == UserMessageMute.muted_user_id)
            .where(UserMessageMute.user_id == user_id)
            .order_by(col(UserMessageMute.created_at).desc(), col(User.id))
        ).all()
        data = [
            UserMessageMutePublic(user=_participant(*person), created_at=created_at)
            for created_at, *person in rows
        ]
        return UserMessageMutesPublic(data=data, count=len(data))

    @staticmethod
    def mute(session: Session, user_id: uuid.UUID, muted_user_id: uuid.UUID) -> None:
        """Idempotent. Affects later arrivals only; moves no message."""
        if muted_user_id == user_id:
            raise UserMessageError(400, "You cannot mute yourself")
        if session.get(User, muted_user_id) is None:
            raise UserMessageError(404, "User not found")
        try:
            session.exec(
                insert(UserMessageMute)
                .values(
                    user_id=user_id,
                    muted_user_id=muted_user_id,
                    created_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing()
            )
            session.commit()
        except IntegrityError as exc:
            # The account is being deleted: the row is still there to read, but
            # its deletion commits before this insert can reference it.
            session.rollback()
            raise UserMessageError(404, "User not found") from exc

    @staticmethod
    def unmute(session: Session, user_id: uuid.UUID, muted_user_id: uuid.UUID) -> None:
        """Idempotent. Moves no message."""
        session.exec(
            delete(UserMessageMute).where(
                col(UserMessageMute.user_id) == user_id,
                col(UserMessageMute.muted_user_id) == muted_user_id,
            )
        )
        session.commit()

    @staticmethod
    def is_muted(session: Session, user_id: uuid.UUID, sender_id: uuid.UUID) -> bool:
        return (
            session.exec(
                select(UserMessageMute.user_id).where(
                    UserMessageMute.user_id == user_id,
                    UserMessageMute.muted_user_id == sender_id,
                )
            ).first()
            is not None
        )

    # ── Account deletion and cleanup ───────────────────────────────

    @staticmethod
    def before_account_delete(session: Session, user_id: uuid.UUID) -> UserMessageEffects:
        """Prepare the deletion of ``user_id``; commits nothing.

        The delete itself only cascades the user's sides away and nulls them as
        a participant. This purges the messages nobody else holds, and moves
        the other sides' ``updated_at`` so that cursor clients see the null.

        The locks are held until the caller commits, so the caller must run
        this on a worker thread and await nothing before that (see
        :mod:`.user_message_locks`). Call it before any other write of the
        deletion: finding a new counterpart after locking rolls the
        transaction back to take the locks again, and that would undo them.
        """
        took_part = select(UserMessage.id).where(
            or_(
                col(UserMessage.sender_id) == user_id,
                col(UserMessage.recipient_id) == user_id,
            )
        )
        others_copies = (
            col(UserMessageSide.message_id).in_(took_part),
            col(UserMessageSide.user_id) != user_id,
        )
        while True:
            counterparts = set(
                session.exec(
                    select(UserMessageSide.user_id).where(*others_copies).distinct()
                ).all()
            )
            now = lock_users(session, user_id, *counterparts)
            # Someone who first wrote while the locks were awaited is not
            # locked. Locking more now would break the sorted order, so
            # release everything and start over.
            current = set(
                session.exec(
                    select(UserMessageSide.user_id).where(*others_copies).distinct()
                ).all()
            )
            if current <= counterparts:
                break
            session.rollback()

        bumped = session.exec(
            update(UserMessageSide)
            .where(*others_copies)
            .values(updated_at=now)
            .returning(col(UserMessageSide.user_id), col(UserMessageSide.message_id))
            .execution_options(synchronize_session=False)
        ).all()
        purged = session.exec(
            delete(UserMessage)
            .where(
                col(UserMessage.id).in_(took_part),
                col(UserMessage.id).not_in(
                    select(UserMessageSide.message_id).where(*others_copies)
                ),
            )
            .returning(col(UserMessage.id))
            .execution_options(synchronize_session=False)
        ).all()
        return UserMessageEffects(
            updated=tuple(UserMessageRef(*row) for row in bumped),
            purged_message_ids=tuple(row[0] for row in purged),
        )

    @staticmethod
    def sweep(session: Session) -> None:
        """Remove what crashes and direct SQL deletes leave behind. Idempotent."""
        session.exec(
            delete(UserMessage).where(
                ~exists().where(col(UserMessageSide.message_id) == UserMessage.id)
            )
        )
        session.exec(
            delete(UserMessageSend).where(
                col(UserMessageSend.created_at) < datetime.now(UTC) - LEDGER_RETENTION,
                # The sender's own copy, not the message: whether the recipient
                # deleted theirs must not decide what a retry answers.
                ~exists().where(
                    col(UserMessageSide.message_id) == UserMessageSend.message_id,
                    col(UserMessageSide.user_id) == UserMessageSend.sender_id,
                ),
            )
        )
        # Decided drafts are kept a while for the owner's history, then go.
        decided_before = datetime.now(UTC) - timedelta(
            days=settings.USER_MESSAGE_DRAFT_RETENTION_DAYS
        )
        session.exec(
            delete(UserMessageDraft).where(
                col(UserMessageDraft.status) != UserMessageDraftStatus.PENDING,
                func.coalesce(
                    col(UserMessageDraft.decided_at), col(UserMessageDraft.updated_at)
                )
                < decided_before,
            )
        )
        session.commit()

        UserMessageStorage.sweep_stale_tmp()
        for message_id in UserMessageStorage.stale_message_dirs():
            found = session.exec(
                select(UserMessage.id).where(UserMessage.id == message_id)
            ).first()
            if found is None:
                UserMessageStorage.remove_message(message_id)
        # A draft's folder outlives it only by a crash: missing or decided.
        for draft_id in UserMessageStorage.stale_draft_dirs():
            status = session.exec(
                select(UserMessageDraft.status).where(UserMessageDraft.id == draft_id)
            ).first()
            if status != UserMessageDraftStatus.PENDING:
                UserMessageStorage.remove_draft(draft_id)
