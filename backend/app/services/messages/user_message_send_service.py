"""Sending a user message: idempotent, rate limited, all or nothing.

Order (a refused or failed send leaves no row and no file):

1. ingest the files into scratch, before any lock;
2. lock both participants, then check: retry, ``reply_to``, recipient, limit;
3. write the rows, promote the scratch folder, commit.

A retry is recognised before anything else is checked, so it still succeeds at
the send limit or after the recipient was deactivated. Only a message actually
created counts towards the limit.

:meth:`UserMessageSendService.send_prepared` is the same send for files that are
already ingested: a draft's, hard-linked into scratch. A draft send also writes
its own rows in the same transaction (``before_commit``).
"""
import errno
import hashlib
import json
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, StatementError
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.messages.user_message import (
    UserMessage,
    UserMessageCreate,
    UserMessageFile,
    UserMessagePublic,
    UserMessageRole,
    UserMessageSide,
)
from app.models.messages.user_message_send import UserMessageSend
from app.models.users.user import User
from app.services.artifacts.artifact_ingest import (
    ArtifactIngestError,
    ArtifactIngestService,
    FilesSource,
    IngestLimits,
    IngestResult,
    SourceFile,
)
from app.services.messages.user_message_errors import (
    UserMessageError,
    not_found,
    recipient_unavailable,
)
from app.services.messages.user_message_locks import user_locks
from app.services.messages.user_message_post_commit import (
    UserMessageEffects,
    UserMessageRef,
)
from app.services.messages.user_message_service import UserMessageService
from app.services.messages.user_message_storage import UserMessageStorage

SEND_LIMIT_WINDOW = timedelta(hours=1)
# A message may attach files from the agent's storage folder (D14), nothing else of app-data/.
ALLOWED_PREFIXES = ("app-data/storage/",)

# Called inside the participants' locks, right before the commit, with the new
# message's id and the write time. Raising rolls the whole send back.
BeforeCommit = Callable[[Session, uuid.UUID, datetime], None]


@dataclass(frozen=True)
class SendResult:
    message: UserMessagePublic
    # False for a retry, which gets the first message back.
    created: bool
    effects: UserMessageEffects


def _content_hash(payload: UserMessageCreate, files: list[dict[str, Any]]) -> str:
    """Identifies what is sent; the order of the files does not matter."""
    content = {
        "recipient_id": str(payload.recipient_id),
        "title": payload.title,
        "summary": payload.summary,
        "body": payload.body,
        "reply_to": str(payload.reply_to) if payload.reply_to else None,
        "files": sorted([file["path"], file["sha256"]] for file in files),
    }
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _hide_parameters(exc: BaseException) -> None:
    """Keep the title and body out of the text of a statement error and its causes."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, StatementError):
            exc.hide_parameters = True
        exc = exc.__cause__ or exc.__context__  # type: ignore[assignment]


class UserMessageSendService:
    @classmethod
    def send(
        cls,
        session: Session,
        sender: User,
        payload: UserMessageCreate,
        files: list[SourceFile],
    ) -> SendResult:
        if payload.recipient_id == sender.id:
            raise UserMessageError(400, "recipient_self")
        # Unlocked, so it only saves reading the files; checked again below.
        if cls._find_send(session, sender.id, payload.client_ref) is None:
            cls._check_limit(session, sender.id, datetime.now(UTC))
        return cls.send_prepared(session, sender, payload, cls.ingest(files))

    @classmethod
    def send_prepared(
        cls,
        session: Session,
        sender: User,
        payload: UserMessageCreate,
        ingested: IngestResult | None,
        *,
        origin_session_id: uuid.UUID | None = None,
        before_commit: BeforeCommit | None = None,
    ) -> SendResult:
        """Send with files already in scratch; always discards that scratch.

        ``origin_session_id`` goes on the sender's side row only. On a retry
        (same ``client_ref``) ``before_commit`` is not called.
        """
        sender_id = sender.id
        try:
            if payload.recipient_id == sender_id:
                raise UserMessageError(400, "recipient_self")
            content_hash = _content_hash(payload, ingested.files if ingested else [])
            store = {
                "origin_session_id": origin_session_id,
                "before_commit": before_commit,
            }
            try:
                return cls._store(
                    session, sender_id, payload, content_hash, ingested, **store
                )
            except IntegrityError:
                # The unique (sender, client_ref) as a backstop: the same send
                # landed meanwhile, so this one is now a retry.
                return cls._store(
                    session, sender_id, payload, content_hash, ingested, **store
                )
        finally:
            if ingested is not None:
                UserMessageStorage.discard_tmp(ingested.tmp_dir)

    @staticmethod
    def ingest(files: list[SourceFile]) -> IngestResult | None:
        """Validate the files into a fresh scratch folder (send rules); None without files."""
        if not files:
            return None
        limits = IngestLimits(
            max_revision_bytes=settings.USER_MESSAGE_MAX_TOTAL_BYTES,
            max_revision_files=settings.USER_MESSAGE_MAX_FILES,
            max_file_bytes=settings.USER_MESSAGE_MAX_FILE_BYTES,
            max_ratio=1,  # zip sources only
        )
        try:
            return ArtifactIngestService.ingest(
                FilesSource(files),
                limits=limits,
                storage=UserMessageStorage,
                refuse_excluded=True,
                allowed_prefixes=ALLOWED_PREFIXES,
            )
        except ArtifactIngestError as exc:
            raise UserMessageError(exc.status, exc.message) from exc
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                raise UserMessageError(400, "File name is too long") from exc
            raise

    @classmethod
    def _store(
        cls,
        session: Session,
        sender_id: uuid.UUID,
        payload: UserMessageCreate,
        content_hash: str,
        ingested: IngestResult | None,
        *,
        origin_session_id: uuid.UUID | None,
        before_commit: BeforeCommit | None,
    ) -> SendResult:
        message_id = uuid.uuid4()
        promoted = False
        try:
            with user_locks(session, sender_id, payload.recipient_id) as now:
                # Deleted while this send waited for the lock: the insert
                # below would hit the foreign key.
                if not session.exec(
                    select(User.id).where(User.id == sender_id)
                ).first():
                    raise UserMessageError(404, "User not found")
                earlier = cls._find_send(session, sender_id, payload.client_ref)
                if earlier is not None:
                    return cls._replay(session, earlier, content_hash)
                replied_to = cls._replied_to(session, sender_id, payload)
                cls._check_recipient(session, payload.recipient_id)
                cls._check_limit(session, sender_id, now)

                muted = UserMessageService.is_muted(
                    session, payload.recipient_id, sender_id
                )
                message = UserMessage(
                    id=message_id,
                    thread_id=replied_to[0].thread_id if replied_to else message_id,
                    reply_to=payload.reply_to,
                    sender_id=sender_id,
                    recipient_id=payload.recipient_id,
                    title=payload.title,
                    summary=payload.summary,
                    body=payload.body,
                    created_at=now,
                )
                session.add(message)
                session.flush()  # the rows below reference it
                own_side = UserMessageSide(
                    message_id=message_id,
                    user_id=sender_id,
                    role=UserMessageRole.SENDER,
                    updated_at=now,
                    origin_session_id=origin_session_id,
                )
                session.add(own_side)
                session.add(
                    UserMessageSide(
                        message_id=message_id,
                        user_id=payload.recipient_id,
                        role=UserMessageRole.RECIPIENT,
                        updated_at=now,
                        archived_at=now if muted else None,
                    )
                )
                session.add(
                    UserMessageSend(
                        sender_id=sender_id,
                        client_ref=payload.client_ref,
                        content_hash=content_hash,
                        message_id=message_id,
                        created_at=now,
                    )
                )
                for file in ingested.files if ingested else []:
                    session.add(
                        UserMessageFile(
                            message_id=message_id,
                            path=file["path"],
                            size=file["size"],
                            mime_type=file["mime"],
                            sha256=file["sha256"],
                        )
                    )
                updated = [UserMessageRef(sender_id, message_id)]
                if replied_to is not None:
                    original, side = replied_to
                    if (
                        side.role == UserMessageRole.RECIPIENT
                        and UserMessageService.mark_handled(side, now)
                    ):
                        session.add(side)
                        updated.append(UserMessageRef(sender_id, original.id))
                session.flush()
                if before_commit is not None:
                    before_commit(session, message_id, now)
                    session.flush()
                public = UserMessageService.present(session, [(message, own_side)])[0]
                if ingested is not None:
                    UserMessageStorage.promote(ingested.tmp_dir, message_id)
                    promoted = True
        except BaseException as exc:
            if promoted:
                UserMessageStorage.remove_message(message_id)
            _hide_parameters(exc)
            raise
        return SendResult(
            message=public,
            created=True,
            effects=UserMessageEffects(
                received=None
                if muted
                else UserMessageRef(payload.recipient_id, message_id),
                updated=tuple(updated),
            ),
        )

    # ── Checks ─────────────────────────────────────────────────────

    @staticmethod
    def _find_send(
        session: Session, sender_id: uuid.UUID, client_ref: str
    ) -> UserMessageSend | None:
        return session.exec(
            select(UserMessageSend).where(
                UserMessageSend.sender_id == sender_id,
                UserMessageSend.client_ref == client_ref,
            )
        ).first()

    @staticmethod
    def _replay(
        session: Session, earlier: UserMessageSend, content_hash: str
    ) -> SendResult:
        if earlier.content_hash != content_hash:
            raise UserMessageError(409, "client_ref_conflict")
        held = UserMessageService.find_held(
            session, earlier.sender_id, earlier.message_id
        )
        if held is None:  # the sender deleted it; never send it twice
            raise UserMessageError(409, "client_ref_used")
        return SendResult(
            message=UserMessageService.present(session, [held])[0],
            created=False,
            effects=UserMessageEffects(),
        )

    @staticmethod
    def _replied_to(
        session: Session, sender_id: uuid.UUID, payload: UserMessageCreate
    ) -> tuple[UserMessage, UserMessageSide] | None:
        """The message replied to and the sender's side of it."""
        if payload.reply_to is None:
            return None
        held = UserMessageService.find_held(session, sender_id, payload.reply_to)
        if held is None:
            raise not_found()
        original, side = held
        other_id = (
            original.recipient_id
            if side.role == UserMessageRole.SENDER
            else original.sender_id
        )
        if other_id is None:
            raise recipient_unavailable()
        if other_id != payload.recipient_id:
            raise UserMessageError(400, "reply_recipient_mismatch")
        return held

    @staticmethod
    def _check_recipient(session: Session, recipient_id: uuid.UUID) -> None:
        if not session.exec(
            select(User.is_active).where(User.id == recipient_id)
        ).first():
            raise recipient_unavailable()

    @staticmethod
    def _check_limit(session: Session, sender_id: uuid.UUID, now: datetime) -> None:
        sent, oldest = session.exec(
            select(func.count(), func.min(UserMessageSend.created_at)).where(
                UserMessageSend.sender_id == sender_id,
                col(UserMessageSend.created_at) > now - SEND_LIMIT_WINDOW,
            )
        ).one()
        if sent < settings.USER_MESSAGE_SENDS_PER_HOUR:
            return
        wait = (oldest + SEND_LIMIT_WINDOW - now) if oldest else SEND_LIMIT_WINDOW
        raise UserMessageError(
            429,
            "rate_limited",
            headers={"Retry-After": str(max(1, math.ceil(wait.total_seconds())))},
        )
