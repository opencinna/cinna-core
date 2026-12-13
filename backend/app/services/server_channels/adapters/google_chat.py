"""Google Chat channel adapter.

Trust chain, stated plainly because everything downstream rests on it: the
bearer JWT on the webhook proves *Google Chat* sent the event — issuer
``chat@system.gserviceaccount.com``, RS256 against Google's published JWKS,
audience pinned to this channel's GCP project number. The sender email inside
the payload is then trusted *transitively from Google*, the same tier the
email integration extends to IMAP. Verification is the first thing that
happens and it fails closed.

Outbound uses the Chat REST API with a ``chat.bot`` access token minted from
the channel's service-account JSON via the JWT-bearer grant. That is done with
PyJWT (already a dependency) rather than pulling in ``google-auth`` for one
signed assertion. Tokens are cached per channel until shortly before expiry.

Three verbs are used: ``create`` for replies and notices, ``patch`` to rewrite
a progress notice in place — including the last rewrite, which puts the agent's
own answer into the notice's slot — and ``delete`` for the rare turn that ends
with nothing to say. The last two are app-auth-restricted to messages this app
posted, which is all the pipeline ever asks of them.

``delete`` is deliberately off the common path: Chat renders a deleted message
as a "Message deleted by its author" tombstone, so clearing the notice once the
reply was posted beneath it put one of those above every single answer.

Every create and patch carries ``markupSyntax``, chosen per channel by
``config.markup_syntax`` (:meth:`GoogleChatAdapter.markup_syntax`). The default,
``markdown``, sends agent text as Markdown (``MARKUP_SYNTAX_MARKDOWN``) after a
light sanitise (``google_chat_markdown``), so headings, tables and numbered
lists render natively. ``chat`` is the fallback: the text is translated to
Chat's own markup (``google_chat_format``) and sent with
``MARKUP_SYNTAX_CHAT``. Both modes send the field explicitly, because the
console default for new apps is Markdown and an omitted field would get Chat
markup parsed as Markdown. The webhook's synchronous response always uses the
``chat`` form (:meth:`GoogleChatAdapter.build_sync_response`).

Every outbound call passes the shared egress guard.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, ClassVar, Literal

import anyio.to_thread
import httpx
import jwt as pyjwt
from fastapi import Request

from app.core.config import settings
from app.core.security import (
    GoogleCertsUnavailable,
    decrypt_field,
    verify_google_signed_jwt,
)
from app.models import ServerChannel
from app.services.common.egress_guard import EgressBlockedError, assert_url_allowed
from app.services.files.file_storage_service import FileStorageService
from app.services.server_channels.adapters.base import (
    QUOTED_SNAPSHOT_AUTHOR_MAX_CHARS,
    QUOTED_SNAPSHOT_MAX_CHARS,
    ChannelAdapter,
    ChannelAttachmentRef,
    ChannelAttachmentUnavailable,
    ChannelCapabilities,
    ChannelCapabilityUnsupported,
    ChannelConfigError,
    ChannelError,
    ChannelInboundMessage,
    ChannelLinkButton,
    ChannelMessageRef,
    ChannelReplaceResult,
    ChannelReplyTarget,
    ChannelSendError,
    ChannelVerificationError,
    ConversationShape,
)
from app.services.server_channels.adapters.chat_text_chunking import chunk_text
from app.services.server_channels.adapters.google_chat_format import markdown_to_chat
from app.services.server_channels.adapters.google_chat_markdown import (
    markdown_for_chat,
)

logger = logging.getLogger(__name__)

_LOG_PREFIX = "[GoogleChat]"

# Chat signs interaction events with this service account. Distinct issuer AND
# distinct key set from the accounts.google.com set used for user ID tokens —
# the JWKS URL must be the /jwk/ form; the /metadata/x509/ sibling serves a
# {kid: PEM} map that Authlib cannot decode.
_CHAT_ISSUER = "chat@system.gserviceaccount.com"
_CHAT_JWKS_URL = (
    "https://www.googleapis.com/service_accounts/v1/jwk/chat@system.gserviceaccount.com"
)
_CHAT_API_BASE = "https://chat.googleapis.com/v1"
# Media download base. **Hardcoded**, and the reason it is a constant rather
# than something built from the event: an ``attachmentDataRef.resourceName`` is
# attacker-influenced data, so it is only ever a *path segment* appended here,
# never a URL in its own right. See :meth:`GoogleChatAdapter.fetch_attachment`.
_CHAT_MEDIA_BASE = "https://chat.googleapis.com/v1/media"
_CHAT_READ_SCOPE = "https://www.googleapis.com/auth/chat.app.messages.readonly"
_CHAT_BOT_SCOPE = "https://www.googleapis.com/auth/chat.bot"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"

# Chat's hard per-message limit is 4096 characters.
_MAX_MESSAGE_CHARS = 4096
# File link buttons: label is the filename clamped to this many characters,
# and the follow-up "Attached: …" text is clamped to leave room for the
# asker's mention and the widgets within one message.
_MAX_BUTTON_LABEL_CHARS = 40
_MAX_FOLLOW_UP_TEXT_CHARS = 1000

# ``config.markup_syntax``: how outbound text is rendered and which
# ``markupSyntax`` every create and patch carries. Missing or ``None`` means
# ``markdown``; only the literal ``"chat"`` selects the fallback.
MarkupSyntax = Literal["markdown", "chat"]
_MARKUP_SYNTAX_FIELD: dict[str, str] = {
    "markdown": "MARKUP_SYNTAX_MARKDOWN",
    "chat": "MARKUP_SYNTAX_CHAT",
}

# Outbound retry policy: 3 attempts, short exponential backoff. Best-effort by
# design — a persistent queue is a listed future enhancement.
_SEND_ATTEMPTS = 3
_SEND_BACKOFF_SECONDS = (0.5, 1.5)

# The shape a Chat media ``resourceName`` may have, and nothing else. Chat's
# tokens are base64url-ish, sometimes with resource-path separators in them, so
# the alphabet is letters, digits and ``- _ . / = + ~``. Everything a URL could
# be steered with is absent by construction: no ``:`` (a scheme), no leading
# ``/`` and no ``//`` (an authority), no ``?`` or ``#`` (query or fragment), no
# ``%`` (an encoded separator), no whitespace, no backslash. ``..`` is refused
# separately, since the alphabet alone would allow it.
_MEDIA_RESOURCE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9\-_.=+~]*(?:/[A-Za-z0-9\-_.=+~]+)*$"
)
_MEDIA_RESOURCE_MAX_CHARS = 2048
# How many redirects a media download may follow before it gives up. Chat
# media does not serve the bytes itself — it hands out a redirect to a signed
# URL on another Google origin — so the chain is followed, but a cross-origin
# hop leaves this app's bearer token behind (:meth:`_resolve_redirect`), and no
# hop of any kind may be plain ``http``. Exhausting the count is an
# ``upstream_error``, not an exception.
_MEDIA_MAX_REDIRECTS = 3
# Upper bound on how many attachment refs one event may produce. Not a policy
# cap — that is ``CHANNEL_ATTACHMENT_MAX_PER_MESSAGE``, applied downstream —
# just a ceiling on the work parsing does for a payload claiming thousands.
_MAX_PARSED_ATTACHMENTS = 1000

# Per-process access-token cache: channel_id -> (token, absolute_expiry).
# Refreshed early by the skew so a token never expires mid-flight.
_bot_token_cache: dict[str, tuple[str, float]] = {}
_TOKEN_SKEW_SECONDS = 120
_read_capability_cache: dict[str, tuple[bool, float]] = {}
_READ_CAPABILITY_TTL = 300
_app_user_cache: dict[str, str] = {}
_read_failure_cache: dict[tuple[str, str], float] = {}


def _clamp_with_ellipsis(value: str, limit: int) -> str:
    """``value`` cut to ``limit`` characters, the last one ``…`` when cut."""
    return value if len(value) <= limit else value[: limit - 1] + "…"


class GoogleChatAdapter(ChannelAdapter):
    """Google Chat app (HTTPS endpoint) transport."""

    channel_type: ClassVar[str] = "google_chat"
    display_name: ClassVar[str] = "Google Chat"

    @property
    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(
            supports_conversations=True,
            supports_threads=True,
            supports_quote_reply=True,
            supports_inbound_quote=True,
            supports_message_fetch=True,
            supports_thread_history=True,
            supports_progress_updates=True,
            # ``spaces.messages.patch`` and ``spaces.messages.delete``, both
            # with app auth and both restricted to messages this app posted —
            # which is all the pipeline ever asks of them. Together they are
            # what ``supports_status_notice`` derives from, and what lets one
            # progress notice be rewritten in place and then removed instead of
            # three of them piling up above the answer.
            supports_message_edit=True,
            supports_message_delete=True,
            # Every create and patch carries ``markupSyntax``: Markdown by
            # default (sanitised, ``google_chat_markdown``), or the channel's
            # ``chat`` fallback, translated on the way out
            # (``google_chat_format``). Either way agents write Markdown.
            supports_markdown=True,
            max_message_chars=_MAX_MESSAGE_CHARS,
            supports_sync_reply=True,
            # Chat carries attachments as media *handles*, not bytes, so this
            # declaration comes with :meth:`fetch_attachment` — the one place
            # this platform makes an outbound request on data an external
            # sender chose. Everything that bounds it is in §4.2 of the plan
            # and restated on that method.
            supports_inbound_attachments=True,
            # Agent-attached files go out as ``openLink`` buttons in an
            # ``accessoryWidgets`` patch on the reply (app auth only).
            supports_link_buttons=True,
        )

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    def validate_config(self, config: dict[str, Any]) -> None:
        """Require a numeric ``project_number`` — it is the JWT audience.

        Validated at create/update because a wrong value here does not fail
        loudly at configuration time, it silently rejects every inbound event
        later, which is a miserable thing to debug.
        """
        project_number = str((config or {}).get("project_number") or "").strip()
        if not project_number:
            raise ChannelConfigError(
                "Google Chat requires 'project_number' — the GCP project number "
                "of the Chat app, used as the webhook JWT audience."
            )
        if not project_number.isdigit():
            raise ChannelConfigError(
                "'project_number' must be the numeric GCP project number "
                "(not the project ID)."
            )

        phrase = config.get("reply_here_phrase", "reply here")
        if (
            not isinstance(phrase, str)
            or not phrase.strip()
            or len(phrase) > 64
            or phrase.strip().startswith("/")
            or "\n" in phrase
            or "\r" in phrase
        ):
            raise ChannelConfigError(
                "'reply_here_phrase' must be 1–64 characters on one line and must not start with '/'."
            )
        if not isinstance(config.get("thread_backfill_enabled", True), bool):
            raise ChannelConfigError("'thread_backfill_enabled' must be a boolean.")
        syntax = config.get("markup_syntax")
        if syntax is not None and syntax not in _MARKUP_SYNTAX_FIELD:
            raise ChannelConfigError("'markup_syntax' must be 'markdown' or 'chat'.")

    @staticmethod
    def markup_syntax(channel: ServerChannel | Any) -> MarkupSyntax:
        """The channel's outbound syntax. ``"chat"`` only when configured so.

        Never raises: it is read on outbound paths, where ``channel.config``
        can be a lazy reload on an expired instance, and a formatting choice
        must never fail a delivery. Anything unreadable is ``"markdown"``.
        """
        try:
            config = getattr(channel, "config", None) or {}
            if isinstance(config, dict) and config.get("markup_syntax") == "chat":
                return "chat"
        except Exception:  # noqa: BLE001 — see the docstring
            pass
        return "markdown"

    @staticmethod
    def _render_text(syntax: MarkupSyntax, text: str) -> str:
        """Agent Markdown as the given syntax sends it. Total, like both renderers."""
        if syntax == "chat":
            return markdown_to_chat(text)
        return markdown_for_chat(text)

    def _render(self, channel: ServerChannel | Any, text: str) -> str:
        return self._render_text(self.markup_syntax(channel), text)

    def render_outbound(self, channel: ServerChannel, text: str) -> str:
        """What ``text`` becomes on the wire, without the asker mention."""
        return self._render(channel, text)

    def outbound_renderer(self, channel: ServerChannel) -> Callable[[str], str]:
        """:meth:`render_outbound` with the syntax resolved once, channel not kept."""
        syntax = self.markup_syntax(channel)
        return lambda text: self._render_text(syntax, text)

    def repeats_table_header(self, channel: ServerChannel) -> bool:
        """Markdown mode repeats a split table's header; Chat markup has no tables."""
        return self.markup_syntax(channel) == "markdown"

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    async def verify_inbound(
        self, request: Request, channel: ServerChannel, body: bytes
    ) -> ChannelInboundMessage:
        """Verify the bearer JWT, then parse the event. Nothing before this."""
        token = self._extract_bearer_token(request)
        if not token:
            raise ChannelVerificationError("Missing Authorization bearer token")

        project_number = str((channel.config or {}).get("project_number") or "").strip()
        if not project_number:
            # Misconfiguration, not an attack — but still fail closed: without
            # an audience we cannot tell this channel's events from any other
            # Chat app's.
            raise ChannelVerificationError(
                f"Channel {channel.id} has no project_number configured"
            )

        try:
            claims = await verify_google_signed_jwt(
                token,
                audience=project_number,
                issuers=[_CHAT_ISSUER],
                certs_url=_CHAT_JWKS_URL,
            )
        except GoogleCertsUnavailable as exc:
            # A JWKS outage is not a forgery, but we cannot verify, so we deny.
            # Logged distinctly so ops can tell "Google is down" from "someone
            # is probing us".
            logger.error(
                "%s JWKS fetch failed for channel %s: %s", _LOG_PREFIX, channel.id, exc
            )
            raise ChannelVerificationError(
                "Unable to verify request signature"
            ) from exc

        if claims is None:
            raise ChannelVerificationError("Invalid Chat request signature")

        try:
            event = json.loads(body)
        except (ValueError, TypeError) as exc:
            raise ChannelVerificationError("Malformed event payload") from exc
        if not isinstance(event, dict):
            raise ChannelVerificationError("Malformed event payload")

        return self._parse_event(event)

    @staticmethod
    def _extract_bearer_token(request: Request) -> str | None:
        header = request.headers.get("authorization") or ""
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer":
            return None
        return value.strip() or None

    def _parse_event(self, event: dict[str, Any]) -> ChannelInboundMessage:
        """Normalize a verified Chat interaction event.

        Only ``MESSAGE`` from a HUMAN sender with a verified email is routable.
        Everything else authentic — the bot's own posts, membership changes,
        card clicks — is ``ignored`` and acked, never an error: a non-2xx
        response makes Chat retry the event indefinitely.
        """
        event_type = event.get("type")

        if event_type == "ADDED_TO_SPACE":
            return ChannelInboundMessage(event_kind="added_to_space", raw=event)

        if event_type != "MESSAGE":
            return ChannelInboundMessage(event_kind="ignored", raw=event)

        message = event.get("message") or {}
        sender = message.get("sender") or {}

        # Bot senders (including our own posts echoed back) must never route.
        if (sender.get("type") or "").upper() != "HUMAN":
            return ChannelInboundMessage(event_kind="ignored", raw=event)

        # `argumentText` is the text with the bot @-mention already stripped by
        # Chat; `text` is the raw form including the mention.
        text = (message.get("argumentText") or message.get("text") or "").strip()
        attachments = self._parse_attachments(message)
        if not text and not attachments:
            # Relaxed from `if not text`: a message that is nothing but a file
            # is a real message, and dropping it silently was the sender
            # watching their upload disappear. Only the *empty* event is
            # ignored now. Every other ignore condition is untouched, and in
            # particular the bot-sender guard above still runs first — the
            # app's own posts can never route, attachment or not.
            return ChannelInboundMessage(event_kind="ignored", raw=event)

        sender_email = (sender.get("email") or "").strip() or None
        # `sender_email` stays None for a consumer-Gmail (non-Workspace) sender.
        # That is deliberately NOT a verification failure: the event is
        # authentic, a non-2xx would make Chat retry it forever, and the
        # resulting 403 storm would drown the throttled audit signal for
        # genuine probing. The pipeline sees the missing address and replies
        # with the standard access-denied text instead.
        thread = message.get("thread") or {}
        thread_key = thread.get("name") or None
        if not thread_key:
            # Chat assigns a thread to every message; absence means a payload
            # shape we don't understand, and the binding key is mandatory.
            return ChannelInboundMessage(event_kind="ignored", raw=event)

        space = event.get("space") or message.get("space") or {}
        space_type = space.get("spaceType") or space.get("type")
        kind = (
            "dm"
            if space_type in ("DM", "DIRECT_MESSAGE")
            else "group"
            if space_type in ("SPACE", "ROOM", "GROUP_CHAT")
            else "unknown"
        )
        quoted_id = self._same_space_quote(message, space.get("name"))
        quoted_text, quoted_author = self._quoted_snapshot(message, quoted_id)
        return ChannelInboundMessage(
            event_kind="message",
            conversation_key=space.get("name"),
            conversation_kind=kind,
            quoted_message_id=quoted_id,
            quoted_message_text=quoted_text,
            quoted_message_author=quoted_author,
            conversation_hints={
                "space_threading_state": space.get("spaceThreadingState"),
                "conversation_kind": kind,
                "message_last_update_time": message.get("lastUpdateTime")
                or message.get("createTime"),
                "quote_requires_same_thread": bool(message.get("threadReply")),
            },
            is_thread_summon=bool(message.get("threadReply")),
            sender_email=sender_email,
            sender_display_name=(sender.get("displayName") or "").strip() or None,
            external_user_id=sender.get("name") or sender_email,
            thread_key=thread_key,
            text=text,
            external_message_id=message.get("name") or None,
            attachments=attachments,
            raw=event,
        )

    def interpret_conversation_hints(self, hints: dict[str, Any]) -> ConversationShape:
        kind = hints.get("conversation_kind")
        state = hints.get("space_threading_state") or hints.get("spaceThreadingState")
        # A DM's existing transport thread remains the reply address.
        threaded = state == "THREADED_MESSAGES"
        known = (
            state in ("THREADED_MESSAGES", "GROUPED_MESSAGES", "UNTHREADED_MESSAGES")
            or kind == "dm"
        )
        return ConversationShape(
            is_threaded=threaded or kind == "dm",
            is_group=kind == "group",
            can_reply_in_thread=threaded or kind == "dm",
            can_start_thread=False,
            is_known=known,
        )

    @staticmethod
    def cached_read_capabilities(channel: ServerChannel) -> dict[str, bool]:
        cached = _read_capability_cache.get(str(channel.id))
        allowed = cached is not None and cached[1] > time.time() and cached[0]
        return {"supports_message_fetch": allowed, "supports_thread_history": allowed}

    async def resolve_read_capabilities(
        self, channel: ServerChannel, conversation_key: str | None = None
    ) -> dict[str, bool]:
        failure_key = (str(channel.id), conversation_key or "")
        if _read_failure_cache.get(failure_key, 0) > time.time():
            return {"supports_message_fetch": False, "supports_thread_history": False}
        cached = _read_capability_cache.get(str(channel.id))
        if cached is not None and cached[1] > time.time():
            return self.cached_read_capabilities(channel)
        if conversation_key and re.fullmatch(
            r"spaces/[A-Za-z0-9_-]+", conversation_key
        ):
            try:
                await self._read_resource(
                    channel, f"{conversation_key}/messages", {"pageSize": 1}
                )
            except Exception:
                _read_failure_cache[failure_key] = time.time() + _READ_CAPABILITY_TTL
                return {
                    "supports_message_fetch": False,
                    "supports_thread_history": False,
                }
        return self.cached_read_capabilities(channel)

    async def _read_resource(
        self,
        channel: ServerChannel,
        resource: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Only resource names validated by the caller can reach this fixed host.
        token = await self._mint_access_token(
            channel, self._load_credentials(channel), scope=_CHAT_READ_SCOPE
        )
        url = assert_url_allowed(f"{_CHAT_API_BASE}/{resource}")
        async with httpx.AsyncClient(
            timeout=settings.CHANNEL_CONTEXT_FETCH_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as client:
            response = await client.get(
                url, params=params, headers={"Authorization": f"Bearer {token}"}
            )
            if response.status_code in (401, 403):
                conversation_key = "/".join(resource.split("/")[:2])
                _read_failure_cache[(str(channel.id), conversation_key)] = (
                    time.time() + _READ_CAPABILITY_TTL
                )
                raise ChannelCapabilityUnsupported("history_unavailable")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ChannelCapabilityUnsupported("history_unavailable")
            _read_capability_cache[str(channel.id)] = (
                True,
                time.time() + _READ_CAPABILITY_TTL,
            )
            return payload

    @staticmethod
    def _same_space_quote(
        message: dict[str, Any], conversation_key: str | None = None
    ) -> str | None:
        """A quote chain must stay inside the triggering conversation.

        A ``quotedMessageMetadata`` that is not an object reads as "no quote",
        like any other shape this does not expect: the quote is optional
        context and must never fail the parse of the message carrying it.
        """
        metadata = message.get("quotedMessageMetadata")
        quoted_id = metadata.get("name") if isinstance(metadata, dict) else None
        if not isinstance(quoted_id, str) or not re.fullmatch(
            r"spaces/[A-Za-z0-9_-]+/messages/[A-Za-z0-9_.-]+", quoted_id
        ):
            return None
        source_space = (
            conversation_key or str(message.get("name", "")).split("/messages/", 1)[0]
        )
        return quoted_id if quoted_id.startswith(f"{source_space}/messages/") else None

    @staticmethod
    def _quoted_snapshot(
        message: dict[str, Any], quoted_id: str | None
    ) -> tuple[str | None, str | None]:
        """``(text, author)`` from the event's quoted-message snapshot, bounded.

        Google sends ``quotedMessageMetadata.quotedMessageSnapshot`` with the
        quoted message's ``text`` and ``sender``. ``sender`` is the author's
        display *name* — a string with no email, type or stable id — so it is
        kept as a label only and never used to identify anyone.

        Returns ``(None, None)`` unless the id already passed the same-space
        rule (``quoted_id`` is what :meth:`_same_space_quote` accepted), the
        quote is a reply rather than a ``FORWARD`` (forwards are cross-space by
        nature), and the snapshot carries non-blank text. The author is ``None``
        whenever the text is.

        **Total.** A payload shape this does not expect is "no snapshot", which
        is exactly today's behaviour; it must never cost the message itself.
        """
        if not quoted_id:
            return None, None
        try:
            metadata = message.get("quotedMessageMetadata")
            if not isinstance(metadata, dict):
                return None, None
            snapshot = metadata.get("quotedMessageSnapshot")
            if not isinstance(snapshot, dict):
                return None, None
            if metadata.get("quoteType") not in (
                None,
                "QUOTE_TYPE_UNSPECIFIED",
                "REPLY",
            ):
                return None, None
            raw_text = snapshot.get("text")
            if not isinstance(raw_text, str) or not raw_text.strip():
                return None, None
            text = _clamp_with_ellipsis(raw_text.strip(), QUOTED_SNAPSHOT_MAX_CHARS)
            raw_author = snapshot.get("sender")
            author = (
                _clamp_with_ellipsis(
                    " ".join(raw_author.split()), QUOTED_SNAPSHOT_AUTHOR_MAX_CHARS
                )
                if isinstance(raw_author, str)
                else ""
            )
            return text, author or None
        except Exception:  # noqa: BLE001 — see "Total" above
            return None, None

    def _message_ref(
        self, message: dict[str, Any], channel: ServerChannel
    ) -> ChannelMessageRef:
        sender = message.get("sender") or {}
        created = None
        try:
            created = datetime.fromisoformat(
                message.get("createTime", "").replace("Z", "+00:00")
            )
        except (ValueError, TypeError):
            pass
        # Other bots are third parties too: BOT alone never proves this app authored it.
        app_user = _app_user_cache.get(str(getattr(channel, "id", "")))
        return ChannelMessageRef(
            message_id=message["name"],
            author_display_name=sender.get("displayName")
            or sender.get("name")
            or "Unknown",
            author_external_id=sender.get("name") or "",
            author_email=sender.get("email"),
            text=message.get("text") or "",
            created_at=created,
            quoted_message_id=self._same_space_quote(message),
            attachments=self._parse_attachments(message),
            is_platform_authored=sender.get("type") == "BOT"
            and sender.get("name") == app_user,
        )

    async def fetch_message(
        self, channel: ServerChannel, message_id: str
    ) -> ChannelMessageRef | None:
        if not re.fullmatch(
            r"spaces/[A-Za-z0-9_-]+/messages/[A-Za-z0-9_.-]+", message_id
        ):
            raise ChannelCapabilityUnsupported("invalid_message_reference")
        try:
            message = await self._read_resource(channel, message_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        if message.get("name") != message_id:
            raise ChannelCapabilityUnsupported("message_reference_mismatch")
        return self._message_ref(message, channel)

    async def fetch_thread_history(
        self,
        channel: ServerChannel,
        thread_key: str,
        limit: int,
        before_message_id: str | None = None,
    ) -> list[ChannelMessageRef]:
        if not re.fullmatch(
            r"spaces/[A-Za-z0-9_-]+/threads/[A-Za-z0-9_.-]+", thread_key
        ):
            raise ChannelCapabilityUnsupported("invalid_thread_reference")
        if limit <= 0:
            return []
        space = self._space_from_thread_key(thread_key)
        filter_text = f"thread.name = {thread_key}"
        if before_message_id:
            if not before_message_id.startswith(f"{space}/messages/"):
                raise ChannelCapabilityUnsupported("invalid_message_reference")
            before = await self.fetch_message(channel, before_message_id)
            if before is None or before.created_at is None:
                raise ChannelCapabilityUnsupported("history_boundary_unavailable")
            filter_text += f' AND createTime < "{before.created_at.isoformat()}"'
        params: dict[str, Any] = {
            "pageSize": min(limit, 1000),
            "orderBy": "createTime DESC",
            "filter": filter_text,
        }
        messages: list[ChannelMessageRef] = []
        tokens: set[str] = set()
        while len(messages) < limit:
            page = await self._read_resource(channel, f"{space}/messages", params)
            for message in page.get("messages", []):
                if message.get("name") and not message.get("deleteTime"):
                    messages.append(self._message_ref(message, channel))
                    if len(messages) == limit:
                        break
            token = page.get("nextPageToken")
            if not token or token in tokens:
                break
            tokens.add(token)
            params["pageToken"] = token
        return messages

    @staticmethod
    def _parse_attachments(
        message: dict[str, Any],
    ) -> tuple[ChannelAttachmentRef, ...]:
        """Normalize ``message.attachment[]`` into transport-agnostic refs.

        Nothing is fetched here and nothing is validated here — this runs
        inside webhook verification, long before the pipeline knows whether the
        sender may send anything at all (plan §4.1). All it does is say what
        the event claimed, and for each entry which of the three shapes it is:

        * an uploaded file → ``handle`` = ``attachmentDataRef.resourceName``,
          resolvable later by :meth:`fetch_attachment`;
        * a **Drive** file → ``unavailable_reason="drive_file"``, and it is
          *never* fetched: the app has no Drive credential and no user consent
          to act on one (§4.2). Carried rather than dropped so the sender is
          told instead of left wondering why their file was ignored;
        * neither → ``unavailable_reason="no_content"``.

        ``contentName`` and ``contentType`` are sender-supplied and stay
        verbatim; sanitisation and MIME resolution belong to the materialiser.
        """
        refs: list[ChannelAttachmentRef] = []
        # ``isinstance`` before the slice, not just ``or []``: a truthy
        # non-list — an object, a string — would make ``[:1000]`` raise a
        # ``TypeError`` (or, for a string, silently iterate characters). This
        # runs inside webhook verification, so a raise is a 500 that Google
        # then *retries*, which is exactly the failure class the rest of this
        # path works to avoid. The whole field is untrusted shape, verified
        # signature or not; the entries below already say so one line down.
        raw_attachments = message.get("attachment")
        if not isinstance(raw_attachments, list):
            raw_attachments = []

        # Sliced: a verified event may still carry an absurd ``attachment[]``,
        # and there is no reason to build 10k refs for a message the
        # materialiser caps at ``CHANNEL_ATTACHMENT_MAX_PER_MESSAGE`` before it
        # fetches anything. Far above any real message, so nothing legitimate
        # is truncated here.
        for entry in raw_attachments[:_MAX_PARSED_ATTACHMENTS]:
            if not isinstance(entry, dict):
                continue
            filename = str(entry.get("contentName") or "").strip() or "attachment"
            mime_type = str(entry.get("contentType") or "").strip() or None
            source = str(entry.get("source") or "").strip().upper()

            data_ref = entry.get("attachmentDataRef")
            resource = (
                str((data_ref or {}).get("resourceName") or "").strip()
                if isinstance(data_ref, dict)
                else ""
            )

            if source == "DRIVE_FILE" or (entry.get("driveDataRef") and not resource):
                refs.append(
                    ChannelAttachmentRef(
                        filename=filename,
                        mime_type=mime_type,
                        unavailable_reason="drive_file",
                    )
                )
                continue

            refs.append(
                ChannelAttachmentRef(
                    filename=filename,
                    mime_type=mime_type,
                    handle=resource or None,
                    unavailable_reason=None if resource else "no_content",
                )
            )
        return tuple(refs)

    # ------------------------------------------------------------------
    # Attachments
    # ------------------------------------------------------------------

    async def fetch_attachment(
        self, channel: ServerChannel, ref: ChannelAttachmentRef
    ) -> bytes:
        """Download one Chat attachment's bytes with this app's own bot token.

        **This is the platform making a server-side request on data an
        external sender chose**, so every gate in plan §4.2 applies and none of
        them is advisory:

        * the URL is built from the hardcoded :data:`_CHAT_MEDIA_BASE` plus the
          ``resourceName`` as a **path segment** — the handle is never used as
          a URL;
        * the handle is shape-validated *before* a round trip is spent on it
          (:meth:`_media_url`), the same posture :meth:`_message_url` already
          takes for message ids;
        * the built URL goes through ``assert_url_allowed`` — the SSRF guard,
          which every other outbound call in this adapter also passes;
        * the read is **streamed against a byte ceiling**
          (``channel_attachment_max_file_bytes``), so a response that lies in
          its ``Content-Length`` cannot exhaust memory: the ceiling aborts the
          read mid-stream;
        * redirects are followed — Chat media redirects to a signed URL on a
          different Google origin, so refusing to leave the origin would break
          every real download — but **a cross-origin hop drops the
          ``Authorization`` header**, so this app's bearer token never reaches
          a host that is not the Chat API (:meth:`_resolve_redirect`). Every
          hop must be ``https`` and must pass ``assert_url_allowed``, and the
          chain is bounded by :data:`_MEDIA_MAX_REDIRECTS`.

        Raises only :class:`ChannelAttachmentUnavailable`, per the base
        contract, with a coarse sender-safe reason. **Nothing here logs the URL
        (it carries the media token) and nothing logs the bytes** (§4.4) — the
        log line is the reason class and the sanitised filename.
        """
        if ref.unavailable_reason:
            raise ChannelAttachmentUnavailable(ref.unavailable_reason)
        if not ref.handle:
            raise ChannelAttachmentUnavailable("no_content")

        # ``_media_url`` ends in ``assert_url_allowed``, whose rebind defence
        # calls ``socket.getaddrinfo`` — a BLOCKING syscall. This coroutine
        # runs inside the materialiser's task group under ``move_on_after``,
        # and a blocking call cannot be cancelled by a deadline: a slow
        # resolver would stall the whole event loop past it, on the
        # synchronous webhook path. So it goes to a worker thread.
        url = await anyio.to_thread.run_sync(self._media_url, ref.handle)
        ceiling = settings.channel_attachment_max_file_bytes
        timeout = float(settings.CHANNEL_ATTACHMENT_FETCH_TIMEOUT_SECONDS)

        try:
            credentials = self._load_credentials(channel)
        except ChannelSendError as exc:
            logger.warning(
                "%s Cannot fetch attachment '%s' on channel %s: %s",
                _LOG_PREFIX,
                self._safe_name(ref.filename),
                channel.id,
                exc,
            )
            raise ChannelAttachmentUnavailable("upstream_error") from exc

        # Two attempts at most, and the second only for 401/403: a token this
        # process cached may have been revoked or rotated behind its back.
        # Mirrors what ``_request_with_retries`` does for the Chat API, minus
        # the backoff — a media download is on the synchronous webhook path.
        for attempt in range(2):
            try:
                access_token = await self._mint_access_token(channel, credentials)
            except Exception as exc:  # noqa: BLE001 — see below
                # Deliberately broad. A rotated or corrupt service-account blob
                # is the likeliest real cause of a fetch failing, and it does
                # not surface as ``ChannelSendError``: ``pyjwt.encode`` raises
                # out of ``cryptography`` on a malformed key, and the token
                # endpoint's ``response.json()`` / ``expires_in`` parsing raise
                # ``ValueError``. Letting any of those escape would hand the
                # materialiser's backstop a failure whose reason text this
                # method is the only place able to write.
                logger.warning(
                    "%s Could not mint a token to fetch attachment '%s' on "
                    "channel %s: %s",
                    _LOG_PREFIX,
                    self._safe_name(ref.filename),
                    channel.id,
                    exc,
                )
                raise ChannelAttachmentUnavailable("upstream_error") from exc

            try:
                return await self._download_media(
                    url=url,
                    access_token=access_token,
                    ceiling=ceiling,
                    timeout=timeout,
                )
            except ChannelAttachmentUnavailable as exc:
                retryable = exc.reason == "forbidden" and attempt == 0
                if not retryable:
                    logger.warning(
                        "%s Attachment '%s' on channel %s unavailable: %s",
                        _LOG_PREFIX,
                        self._safe_name(ref.filename),
                        channel.id,
                        exc.reason,
                    )
                    raise
                # Drop the cached token and try exactly once more.
                self.invalidate_token_cache(channel.id)

        raise ChannelAttachmentUnavailable("upstream_error")

    async def _download_media(
        self, *, url: str, access_token: str, ceiling: int, timeout: float
    ) -> bytes:
        """Stream one media URL into memory, stopping at ``ceiling`` bytes.

        Split out of :meth:`fetch_attachment` so the retry decision (which
        needs the *reason*) is not tangled with the transfer. Redirects are
        followed manually — ``follow_redirects=False`` on the client is what
        makes that possible — up to :data:`_MEDIA_MAX_REDIRECTS`, each hop
        vetted by :meth:`_resolve_redirect`, which also says whether the
        bearer token may still ride along.
        """
        current = url
        # The bot token goes out only while the request is still on the Chat
        # API's own origin. :meth:`_resolve_redirect` clears this the first
        # time the chain leaves it, and it never comes back on: a later hop
        # that happens to land back on a "same origin as the previous hop"
        # must not resurrect a credential already left behind.
        send_authorization = True
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for _ in range(_MEDIA_MAX_REDIRECTS + 1):
                headers = (
                    {"Authorization": f"Bearer {access_token}"}
                    if send_authorization
                    else {}
                )
                try:
                    # No ``params``: the URL already carries ``alt=media``,
                    # and passing them again would REPLACE the query of a
                    # redirect target — which is how a signed download URL
                    # loses the signature that makes it work.
                    async with client.stream(
                        "GET",
                        current,
                        headers=headers,
                    ) as response:
                        if response.is_redirect:
                            current, keep_authorization = await self._resolve_redirect(
                                response, current
                            )
                            send_authorization = (
                                send_authorization and keep_authorization
                            )
                            continue
                        if response.status_code >= 400:
                            raise ChannelAttachmentUnavailable(
                                self._fetch_reason(response.status_code)
                            )
                        buffer = bytearray()
                        async for chunk in response.aiter_bytes():
                            buffer.extend(chunk)
                            if len(buffer) > ceiling:
                                # Abort mid-stream: the response may be lying
                                # about its length, and buffering to find out
                                # is the exhaustion this ceiling prevents.
                                raise ChannelAttachmentUnavailable("too_large")
                        return bytes(buffer)
                except httpx.TimeoutException as exc:
                    raise ChannelAttachmentUnavailable("timeout") from exc
                except httpx.HTTPError as exc:
                    raise ChannelAttachmentUnavailable("upstream_error") from exc

        # The chain outlived :data:`_MEDIA_MAX_REDIRECTS`. A coarse reason, not
        # a raw exception escaping the ``ChannelAttachmentUnavailable``-only
        # contract of :meth:`fetch_attachment`.
        raise ChannelAttachmentUnavailable("upstream_error")

    @staticmethod
    async def _resolve_redirect(
        response: httpx.Response, current: str
    ) -> tuple[str, bool]:
        """Vet one redirect hop; say whether the bearer token may follow it.

        Returns ``(target_url, keep_authorization)``.

        Chat media does not hand back the bytes itself — it answers with a
        redirect to a signed URL on a *different* Google origin
        (``googleusercontent.com``, ``storage.googleapis.com``). Refusing to
        leave the origin, which an earlier draft of this method did, therefore
        fails every real download rather than only the hostile ones. So the
        hop is followed. What does not follow it is the credential:

        **A cross-origin redirect is followed with the ``Authorization``
        header STRIPPED, and that strip is load-bearing — do not "simplify"
        this back into an unconditional header pass-through.** The header
        carries this channel's ``chat.bot`` access token, a credential for the
        whole Chat API on that channel, and the target host is named by the
        *response*, not by this code. The signed URL authenticates itself
        through its own query signature and has no use for the token; sending
        it anyway would post a live API credential to whatever host the
        response chose. That is the leak this branch exists to prevent.

        Same **scheme and host and port** — a genuinely same-origin hop, which
        is what an ordinary Chat-side redirect looks like — keeps the header.
        Anything else, including a host that merely differs by port, is
        cross-origin and loses it. Nothing here trusts the target: stripping
        the credential is not permission, it is only the reduction of what a
        bad target could take.

        Three rules hold on **both** branches:

        * **``https`` or nothing.** A ``Location`` of ``http://…`` is refused
          outright, same origin or not. ``egress_guard.ALLOWED_SCHEMES`` is
          ``("http", "https")``, so ``assert_url_allowed`` will **not** stop a
          downgrade — this check is the only one that does. Stripping the
          token does not make cleartext acceptable: the payload is someone's
          file, and on a same-origin hop the token is still attached.
        * **``assert_url_allowed`` on every hop.** "Same origin as a URL that
          passed once" is not the same statement as "allowed" — DNS can answer
          differently on the second lookup, which is the whole point of the
          rebind defence — and a cross-origin target has never been checked at
          all. It is the SSRF guard, and it is what keeps a redirect from
          steering this request at a private address.
        * **a bounded chain.** :data:`_MEDIA_MAX_REDIRECTS` in the caller.

        ``httpx.InvalidURL`` is caught explicitly: it does **not** subclass
        ``httpx.HTTPError``, so the caller's handler would not have caught it
        and it would have escaped :meth:`fetch_attachment`, whose contract is
        to raise nothing but :class:`ChannelAttachmentUnavailable`. A
        ``Location`` header of ``http://[::bad`` is enough to reach it.
        """
        location = response.headers.get("location") or ""
        if not location:
            raise ChannelAttachmentUnavailable("upstream_error")
        try:
            target_url = response.url.join(location)
            current_url = httpx.URL(current)
        except (httpx.InvalidURL, UnicodeError, ValueError, TypeError) as exc:
            raise ChannelAttachmentUnavailable("upstream_error") from exc
        if target_url.scheme != "https":
            raise ChannelAttachmentUnavailable("upstream_error")
        same_origin = (
            target_url.scheme == current_url.scheme
            and target_url.host == current_url.host
            and target_url.port == current_url.port
        )
        try:
            # Blocking DNS again — same reasoning as in ``fetch_attachment``.
            allowed = await anyio.to_thread.run_sync(
                assert_url_allowed, str(target_url)
            )
        except EgressBlockedError as exc:
            raise ChannelAttachmentUnavailable("upstream_error") from exc
        return allowed, same_origin

    @staticmethod
    def _fetch_reason(status_code: int) -> str:
        """Map an HTTP status onto a coarse, sender-safe reason token.

        Coarse on purpose: the sender reads this in their own transcript, and
        the difference between Google's 429 and its 503 is the operator's
        problem, not theirs.
        """
        if status_code == 404:
            return "not_found"
        if status_code in (401, 403):
            return "forbidden"
        return "upstream_error"

    @staticmethod
    def _media_url(resource_name: str) -> str:
        """Shape-validate a media ``resourceName`` and build its download URL.

        The whole point is to refuse malformed input **before** spending a
        round trip on it — the same reasoning as :meth:`_message_url`, with a
        sharper edge: this value came from an external sender, so the check is
        also what keeps it a path segment rather than a URL. ``..``, a scheme,
        an authority, a query, a fragment and percent-encoding are all rejected
        (see :data:`_MEDIA_RESOURCE_RE`), and the result still goes through
        ``assert_url_allowed`` afterwards.
        """
        token = (resource_name or "").strip()
        if (
            not token
            or len(token) > _MEDIA_RESOURCE_MAX_CHARS
            or ".." in token
            or not _MEDIA_RESOURCE_RE.match(token)
        ):
            raise ChannelAttachmentUnavailable("invalid_handle")
        try:
            # ``alt=media`` asks for the bytes rather than the media metadata,
            # and it is baked in here so the download never has to re-apply a
            # query to a URL it followed a redirect to.
            return assert_url_allowed(f"{_CHAT_MEDIA_BASE}/{token}?alt=media")
        except EgressBlockedError as exc:
            raise ChannelAttachmentUnavailable("upstream_error") from exc

    @staticmethod
    def _safe_name(filename: str) -> str:
        """The only form of a sender-supplied filename that reaches a log.

        §4.4: fetch failures log the reason class and the *sanitised* filename,
        never the URL (it carries the media token) and never the bytes. The
        same sanitiser the materialiser will use on the way to disk, so what an
        operator reads in the log is what they will find on disk.
        """
        return FileStorageService.sanitize_filename(filename or "attachment")[:120]

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def send_message(
        self, channel: ServerChannel, thread_key: str | ChannelReplyTarget, text: str
    ) -> str | None:
        """Post ``text`` into ``thread_key``, chunking and retrying as needed.

        ``text`` arrives as CommonMark — that is what agents write and what
        every pipeline notice is authored in — and is rendered for the
        channel's ``markup_syntax`` here, at the edge (sanitised Markdown, or
        the ``chat`` translation), because that is a fact about this transport
        and nothing above it should have to know Chat's dialect. Chunking runs
        on the *rendered* text: the limit applies to what is actually sent.

        Returns the platform id of the LAST chunk sent.
        """
        if not text:
            return None
        return await self._post_chunks(
            channel,
            thread_key,
            self._addressed_chunks(text, thread_key, self.markup_syntax(channel)),
        )

    async def replace_message(
        self,
        channel: ServerChannel,
        thread_key: str | ChannelReplyTarget,
        external_message_id: str,
        text: str,
    ) -> ChannelReplaceResult:
        """Deliver ``text`` **into** an existing message of ours.

        The status notice's endgame: the message that has been saying "working
        on your message…" is rewritten to hold the agent's actual answer, so
        the thread shows one bot message rather than a notice, a deletion
        tombstone, and a reply.

        Chunked, unlike :meth:`update_message` — this is a delivery and the
        text is an agent's, so it can be any length. The first chunk replaces
        the named message; the rest are posted after it in the ordinary way.

        Falls back to a plain send if the patch fails, which is the case that
        matters in practice: the notice may have been deleted by hand, or its
        id may have gone stale. Losing the slot is cosmetic; losing the answer
        is not. The fallback re-sends the **untranslated** ``text``, because
        ``send_message`` renders and running ``markdown_to_chat`` over
        already-translated markup would corrupt it (Chat's ``*bold*`` reads
        back as Markdown italics). In Markdown mode the renderer is idempotent,
        so either input would be safe there.

        That fallback is why the return is a ``ChannelReplaceResult`` rather
        than an id: it turns a failure into a success *before the caller can
        see it*, and the caller's next move — release the status notice id or
        keep it — depends on which of the two happened. ``replaced=False``
        says the named message is still standing and still says whatever it
        said. See :class:`ChannelReplaceResult`.

        **Once the patch lands, ``replaced=True`` is not negotiable — even if
        the remaining chunks fail to post.** Ownership of that message
        transferred at the patch: it holds the answer now, whatever happens
        next. Letting a failed remainder raise reported the *pre-patch*
        ``replaced=False`` to ``ChannelOutboundService._deliver`` (it is bound
        before the ``try``), which kept the notice id on the binding — and 45
        seconds later the pending-flush loop patched "working on your
        message…" over a delivered reply, the exact overwrite this result type
        exists to prevent. So a remainder failure is swallowed and logged, and
        the deliberate cost is that a **truncated** reply is reported as
        delivered. That is strictly better than a complete reply being patched
        away next turn, and the warning keeps it diagnosable.
        """
        if not text:
            return ChannelReplaceResult(message_id=None, replaced=False)
        if not external_message_id:
            return ChannelReplaceResult(
                message_id=await self.send_message(channel, thread_key, text),
                replaced=False,
            )

        chunks = self._addressed_chunks(text, thread_key, self.markup_syntax(channel))
        try:
            await self._patch_text(channel, external_message_id, chunks[0])
        except ChannelError:
            logger.warning(
                "%s Could not deliver into message %s — posting instead",
                _LOG_PREFIX,
                external_message_id,
                exc_info=True,
            )
            return ChannelReplaceResult(
                message_id=await self.send_message(channel, thread_key, text),
                replaced=False,
            )

        if len(chunks) == 1:
            return ChannelReplaceResult(message_id=external_message_id, replaced=True)
        try:
            rest = await self._post_chunks(channel, thread_key, chunks[1:])
        except ChannelError:
            # The patch already landed: the notice now holds chunk 0 of the
            # answer. Letting this raise reported ``replaced=False`` to
            # ``_deliver`` — which then KEPT the notice id on the binding while
            # the message already held the reply, so the next turn's "working
            # on your message…" was patched straight over it. See the
            # docstring's last paragraph.
            logger.warning(
                "%s Delivered into message %s but could not post the "
                "remaining %d chunk(s) — the reply is truncated",
                _LOG_PREFIX,
                external_message_id,
                len(chunks) - 1,
                exc_info=True,
            )
            rest = None
        return ChannelReplaceResult(
            message_id=rest or external_message_id, replaced=True
        )

    async def update_message(
        self,
        channel: ServerChannel,
        thread_key: str | ChannelReplyTarget,
        external_message_id: str,
        text: str,
    ) -> None:
        """Rewrite a message this app posted, in place.

        ``external_message_id`` is a message resource name
        (``spaces/AAA/messages/BBB``) as returned by :meth:`send_message`. App
        auth can only patch the app's own messages, which is the only thing the
        pipeline asks for — the status notice it posted itself.

        Oversized text is **truncated rather than chunked**: a patch addresses
        exactly one message, and silently spilling the remainder into a second
        one would leave a message the caller does not know the id of. That is
        the difference from :meth:`replace_message`, which is a delivery and
        does chunk. Progress notices are one short line, so the cap here is a
        backstop, not a path anything travels.
        """
        if not external_message_id:
            return
        syntax = self.markup_syntax(channel)
        await self._patch_text(
            channel,
            external_message_id,
            self._address_asker(self._render_text(syntax, text), thread_key, syntax)[
                :_MAX_MESSAGE_CHARS
            ],
        )

    async def _post_chunks(
        self,
        channel: ServerChannel,
        thread_key: str | ChannelReplyTarget,
        chunks: list[str],
    ) -> str | None:
        """Post pre-rendered, pre-chunked text. Returns the last message id.

        Takes chunks rather than text so :meth:`replace_message` can post the
        *remainder* of an already-rendered body without running the markdown
        translation a second time over its own output.
        """
        syntax = self.markup_syntax(channel)
        target = self._resolve_target(thread_key)
        url = self._create_url(target, thread_key)
        last_id: str | None = None

        async with httpx.AsyncClient(timeout=30.0) as client:
            access_token = await self._mint_access_token(
                channel, self._load_credentials(channel)
            )
            for chunk in chunks:
                payload, params = self._create_payload(target, chunk, syntax)
                created = await self._create_message(
                    client=client,
                    url=url,
                    payload=payload,
                    params=params,
                    access_token=access_token,
                    channel=channel,
                )
                last_id = created.get("name") or last_id

        return last_id

    def _resolve_target(
        self, thread_key: str | ChannelReplyTarget
    ) -> ChannelReplyTarget:
        """Normalise a bare thread key or a reply target into a target."""
        target = (
            thread_key
            if isinstance(thread_key, ChannelReplyTarget)
            else ChannelReplyTarget(
                conversation_key=self._space_from_thread_key(thread_key) or "",
                thread_key=thread_key,
                mode="thread_reply",
            )
        )
        if target.transport_hint:
            # Old bindings and DMs retain their exact pre-conversation address.
            target = replace(
                target,
                conversation_key=self._space_from_thread_key(target.transport_hint)
                or target.conversation_key,
                thread_key=target.transport_hint,
                mode="thread_reply",
            )
        return target

    @staticmethod
    def _create_url(
        target: ChannelReplyTarget, thread_key: str | ChannelReplyTarget
    ) -> str:
        """``spaces.messages.create`` URL for ``target``'s space, validated."""
        space = target.conversation_key
        if not re.fullmatch(r"spaces/[A-Za-z0-9_-]+", space):
            raise ChannelSendError(
                f"Cannot derive space from thread_key {thread_key!r}"
            )
        return assert_url_allowed(f"{_CHAT_API_BASE}/{space}/messages")

    def _create_payload(
        self,
        target: ChannelReplyTarget,
        text: str,
        syntax: MarkupSyntax,
        *,
        address_asker: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Body and query params of one ``spaces.messages.create``.

        The one builder for every create: reply chunks and the file-links
        follow-up. ``text`` is already rendered; the asker's mention is added
        here unless it already opens the text, or ``address_asker`` is off (the
        file-links follow-up lands right after a reply that already pinged).
        """
        payload: dict[str, Any] = {
            "text": self._address_asker(text, target, syntax) if address_asker else text,
            "markupSyntax": _MARKUP_SYNTAX_FIELD[syntax],
        }
        params: dict[str, Any] = {}
        if target.mode == "thread_reply" and target.thread_key:
            payload["thread"] = {"name": target.thread_key}
            params["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
        elif (
            target.mode == "quote_reply"
            and target.reply_to_message_id
            and target.reply_to_last_update_time
        ):
            payload["quotedMessageMetadata"] = {
                "name": target.reply_to_message_id,
                "lastUpdateTime": target.reply_to_last_update_time,
            }
        return payload, params

    async def _create_message(
        self,
        *,
        client: httpx.AsyncClient,
        url: str,
        payload: dict[str, Any],
        params: dict[str, Any],
        access_token: str,
        channel: ServerChannel,
    ) -> dict[str, Any]:
        """POST one create; retry once without the quote if Chat rejects it."""
        try:
            return await self._request_with_retries(
                client=client,
                method="POST",
                url=url,
                params=params,
                payload=payload,
                access_token=access_token,
                channel=channel,
            )
        except ChannelSendError as exc:
            # Quotes require the current edit timestamp and may become
            # unavailable after the event. Keep delivery useful when
            # Chat rejects just the quote, never retry uncertain sends.
            cause = exc.__cause__
            if (
                "quotedMessageMetadata" not in payload
                or not isinstance(cause, httpx.HTTPStatusError)
                or cause.response.status_code not in (400, 403, 404)
            ):
                raise
            payload.pop("quotedMessageMetadata")
            return await self._request_with_retries(
                client=client,
                method="POST",
                url=url,
                params=params,
                payload=payload,
                access_token=access_token,
                channel=channel,
            )

    @staticmethod
    def _accessory_widgets(
        buttons: Sequence[ChannelLinkButton],
    ) -> list[dict[str, Any]]:
        """One ``buttonList`` accessory widget holding a button per link."""
        return [
            {
                "buttonList": {
                    "buttons": [
                        {
                            "text": _clamp_with_ellipsis(
                                button.label, _MAX_BUTTON_LABEL_CHARS
                            ),
                            "icon": {"materialIcon": {"name": "download"}},
                            "onClick": {"openLink": {"url": button.url}},
                        }
                        for button in buttons
                    ]
                }
            }
        ]

    async def attach_link_buttons(
        self,
        channel: ServerChannel,
        external_message_id: str,
        buttons: Sequence[ChannelLinkButton],
    ) -> None:
        """``spaces.messages.patch`` with ``updateMask=accessoryWidgets``.

        The body is only ``accessoryWidgets``: text is untouched, so no
        ``markupSyntax`` (which must never be in the mask anyway). Requires
        app authentication, which is the only auth this channel uses.
        """
        url = self._message_url(external_message_id)
        async with httpx.AsyncClient(timeout=30.0) as client:
            access_token = await self._mint_access_token(
                channel, self._load_credentials(channel)
            )
            await self._request_with_retries(
                client=client,
                method="PATCH",
                url=url,
                params={"updateMask": "accessoryWidgets"},
                payload={"accessoryWidgets": self._accessory_widgets(buttons)},
                access_token=access_token,
                channel=channel,
            )

    async def send_link_buttons(
        self,
        channel: ServerChannel,
        thread_key: str | ChannelReplyTarget,
        text: str,
        buttons: Sequence[ChannelLinkButton],
    ) -> str | None:
        """One ``create`` carrying ``text`` (CommonMark) and the buttons."""
        syntax = self.markup_syntax(channel)
        target = self._resolve_target(thread_key)
        url = self._create_url(target, thread_key)
        rendered = self._render_text(syntax, text)
        payload, params = self._create_payload(
            target, rendered[:_MAX_FOLLOW_UP_TEXT_CHARS], syntax, address_asker=False
        )
        payload["accessoryWidgets"] = self._accessory_widgets(buttons)
        async with httpx.AsyncClient(timeout=30.0) as client:
            access_token = await self._mint_access_token(
                channel, self._load_credentials(channel)
            )
            created = await self._create_message(
                client=client,
                url=url,
                payload=payload,
                params=params,
                access_token=access_token,
                channel=channel,
            )
        return created.get("name") or None

    def _addressed_chunks(
        self, text: str, target: str | ChannelReplyTarget, syntax: MarkupSyntax
    ) -> list[str]:
        rendered = self._render_text(syntax, text)
        markdown = syntax == "markdown"
        prefix = self._address_asker("", target, syntax)
        if not prefix:
            return self._chunk(rendered, markdown=markdown)
        chunks = [
            prefix + chunk
            for chunk in chunk_text(
                rendered, _MAX_MESSAGE_CHARS - len(prefix), markdown=markdown
            )
        ]
        if rendered.startswith(prefix.rstrip(" ")):
            # The reply already opens with the asker's mention: the first
            # chunk keeps it as written rather than gaining a second one.
            chunks[0] = chunks[0][len(prefix) :]
        return chunks

    @staticmethod
    def _address_asker(
        text: str, target: str | ChannelReplyTarget | None, syntax: MarkupSyntax
    ) -> str:
        """Prefix the asker's mention, in the form ``syntax`` documents.

        Markdown: ``<chat-user data-user="users/{id}">``; Chat markup:
        ``<users/{id}>``. The fullmatch guard is what makes the id safe to
        interpolate into the attribute. Agent-written mentions are left alone
        in both modes; a reply already opening with the asker's mention is not
        given a second one.
        """
        if (
            isinstance(target, ChannelReplyTarget)
            and target.asker_external_id
            and re.fullmatch(r"users/[A-Za-z0-9_-]+", target.asker_external_id)
        ):
            if syntax == "markdown":
                mention = f'<chat-user data-user="{target.asker_external_id}">'
            else:
                mention = f"<{target.asker_external_id}>"
            if not text.startswith(mention):
                return f"{mention} {text}"
        return text

    @staticmethod
    def _message_url(external_message_id: str) -> str:
        """Validate a message resource name and build its API URL.

        ``spaces/AAA/messages/BBB`` is the only shape Chat's ``patch`` and
        ``delete`` address, and the only shape ``send_message`` ever returns —
        so anything else is a caller holding an id that did not come from here.
        Refusing it loudly beats appending it to the API base and issuing a
        request that can only 404, which is a network round trip spent
        discovering something the string itself already said.
        """
        parts = (external_message_id or "").split("/")
        if len(parts) < 4 or parts[0] != "spaces" or parts[2] != "messages":
            raise ChannelSendError(
                f"{external_message_id!r} is not a Chat message resource name"
            )
        return assert_url_allowed(f"{_CHAT_API_BASE}/{external_message_id}")

    async def _patch_text(
        self, channel: ServerChannel, external_message_id: str, text: str
    ) -> None:
        """``spaces.messages.patch`` with ``updateMask=text``, already rendered.

        ``markupSyntax`` rides in the body next to ``text``; it is never part
        of the update mask.
        """
        url = self._message_url(external_message_id)
        async with httpx.AsyncClient(timeout=30.0) as client:
            access_token = await self._mint_access_token(
                channel, self._load_credentials(channel)
            )
            await self._request_with_retries(
                client=client,
                method="PATCH",
                url=url,
                params={"updateMask": "text"},
                payload={
                    "text": text,
                    "markupSyntax": _MARKUP_SYNTAX_FIELD[self.markup_syntax(channel)],
                },
                access_token=access_token,
                channel=channel,
            )

    async def delete_message(
        self,
        channel: ServerChannel,
        thread_key: str | ChannelReplyTarget,
        external_message_id: str,
    ) -> None:
        """Remove a message this app posted. Already-gone is success."""
        if not external_message_id:
            return
        url = self._message_url(external_message_id)
        async with httpx.AsyncClient(timeout=30.0) as client:
            access_token = await self._mint_access_token(
                channel, self._load_credentials(channel)
            )
            await self._request_with_retries(
                client=client,
                method="DELETE",
                url=url,
                params=None,
                payload=None,
                access_token=access_token,
                channel=channel,
                # A notice someone deleted by hand, or one this app already
                # removed on a retried tick, is the outcome the caller wanted.
                # Raising would record a delivery failure on the binding for a
                # thread that is in exactly the right state.
                tolerate_missing=True,
            )

    async def _request_with_retries(
        self,
        *,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        payload: dict[str, Any] | None,
        access_token: str,
        channel: ServerChannel,
        tolerate_missing: bool = False,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(_SEND_ATTEMPTS):
            try:
                response = await client.request(
                    method,
                    url,
                    params=params,
                    json=payload,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                response.raise_for_status()
                try:
                    result = response.json() or {}
                    sender = result.get("sender") or {}
                    if (
                        method in ("POST", "PATCH")
                        and sender.get("type") == "BOT"
                        and sender.get("name")
                    ):
                        _app_user_cache[str(channel.id)] = sender["name"]
                    return result
                except ValueError:
                    # DELETE answers with an empty body.
                    return {}
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                status = exc.response.status_code
                if tolerate_missing and status == 404:
                    return {}
                # 4xx other than 429 will not become correct by retrying.
                if status != 429 and 400 <= status < 500:
                    break
            except httpx.HTTPError as exc:
                last_exc = exc

            if attempt < len(_SEND_BACKOFF_SECONDS):
                await self._sleep(_SEND_BACKOFF_SECONDS[attempt])

        raise ChannelSendError(
            f"Chat {method} failed for channel {channel.id} after "
            f"{_SEND_ATTEMPTS} attempts: {last_exc}"
        ) from last_exc

    @staticmethod
    async def _sleep(seconds: float) -> None:
        import asyncio

        await asyncio.sleep(seconds)

    def _chunk(self, text: str, *, markdown: bool = False) -> list[str]:
        """Split at this transport's message limit, preferring a newline.

        The splitting itself lives in :mod:`chat_text_chunking`, shared with
        the streaming relay so the two cannot drift on "where may a Chat
        message be cut"; the adapter only supplies its own limit, and whether
        the text is sanitised Markdown (``markdown=True``) or translated.
        """
        return chunk_text(text, _MAX_MESSAGE_CHARS, markdown=markdown)

    @staticmethod
    def _space_from_thread_key(thread_key: str) -> str | None:
        """``spaces/AAA/threads/BBB`` -> ``spaces/AAA``."""
        parts = (thread_key or "").split("/")
        if len(parts) >= 2 and parts[0] == "spaces" and parts[1]:
            return f"spaces/{parts[1]}"
        return None

    # ------------------------------------------------------------------
    # Credentials
    # ------------------------------------------------------------------

    @staticmethod
    def _load_credentials(channel: ServerChannel) -> dict[str, Any]:
        """Decrypt the stored service-account JSON.

        Never logged, never returned — the only consumer is the token mint.
        """
        if not channel.encrypted_secrets:
            raise ChannelSendError(
                f"Channel {channel.id} has no outbound credentials configured"
            )
        try:
            data = json.loads(decrypt_field(channel.encrypted_secrets))
        except Exception as exc:  # noqa: BLE001 — corrupt blob is unrecoverable
            raise ChannelSendError(
                f"Channel {channel.id} outbound credentials could not be decrypted"
            ) from exc
        if not isinstance(data, dict):
            raise ChannelSendError(
                f"Channel {channel.id} outbound credentials are not a JSON object"
            )
        return data

    async def _mint_access_token(
        self,
        channel: ServerChannel,
        credentials: dict[str, Any],
        *,
        scope: str = _CHAT_BOT_SCOPE,
    ) -> str:
        """Mint (or reuse) a ``chat.bot`` access token via the JWT-bearer grant."""
        cache_key = (
            str(channel.id) if scope == _CHAT_BOT_SCOPE else f"{channel.id}:{scope}"
        )
        now = time.time()
        cached = _bot_token_cache.get(cache_key)
        if cached is not None and cached[1] - _TOKEN_SKEW_SECONDS > now:
            return cached[0]

        client_email = credentials.get("client_email")
        private_key = credentials.get("private_key")
        if not client_email or not private_key:
            raise ChannelSendError(
                f"Channel {channel.id} service account JSON is missing "
                "client_email/private_key"
            )
        token_uri = credentials.get("token_uri") or _DEFAULT_TOKEN_URI

        issued = int(now)
        assertion = pyjwt.encode(
            {
                "iss": client_email,
                "scope": scope,
                "aud": token_uri,
                "iat": issued,
                "exp": issued + 3600,
            },
            private_key,
            algorithm="RS256",
            headers=(
                {"kid": credentials["private_key_id"]}
                if credentials.get("private_key_id")
                else None
            ),
        )

        url = assert_url_allowed(token_uri)
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                url,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
            )
            response.raise_for_status()
            data = response.json()

        access_token = data.get("access_token")
        if not access_token:
            raise ChannelSendError("Google token endpoint returned no access_token")
        expires_in = int(data.get("expires_in") or 3600)
        _bot_token_cache[cache_key] = (access_token, now + expires_in)
        return access_token

    @staticmethod
    def invalidate_token_cache(channel_id: Any) -> None:
        """Drop a cached token — called when a channel's secrets are rotated."""
        _bot_token_cache.pop(str(channel_id), None)
        _bot_token_cache.pop(f"{channel_id}:{_CHAT_READ_SCOPE}", None)
        _read_capability_cache.pop(str(channel_id), None)
        _app_user_cache.pop(str(channel_id), None)
        for failure_key in list(_read_failure_cache):
            if failure_key[0] == str(channel_id):
                _read_failure_cache.pop(failure_key, None)

    # ------------------------------------------------------------------
    # Setup / sync response
    # ------------------------------------------------------------------

    def get_setup_instructions(
        self, channel: ServerChannel, webhook_url: str | None
    ) -> tuple[dict[str, str], list[str]]:
        """Return ``(details, steps)`` for the admin setup panel.

        ``details`` deliberately does NOT repeat ``webhook_url``: it already
        travels in ``ChannelSetupInstructions.webhook_url``, its own field, and
        the same value in a dedicated field and a free-form map means every
        consumer has to filter one of them out. ``webhook_url`` stays a
        parameter because the contract offers it to adapters that want to build
        a copyable example from it.
        """
        project_number = str((channel.config or {}).get("project_number") or "")
        details = {
            "Audience (GCP project number)": project_number or "(not set)",
            "Bot scope": _CHAT_BOT_SCOPE,
            "Optional history read scope": _CHAT_READ_SCOPE,
            "Connection type": "HTTPS endpoint",
        }
        steps = [
            "In Google Cloud Console, enable the Google Chat API for your project.",
            "Open Chat API > Configuration and give the app a name, avatar and "
            "description.",
            "Under Functionality, enable 'Receive 1:1 messages' and "
            "'Join spaces and group conversations'.",
            "Under Connection settings choose 'HTTPS endpoint URL' and paste the "
            "webhook URL above.",
            "Under Visibility, make the app available to the people or groups who "
            "should be able to reach your agents.",
            "Save, then create a service account with the Chat Bot role, download "
            "its JSON key, and paste it into this channel's service-account field.",
            "For quoted context and thread history, obtain Google Workspace administrator approval for "
            "chat.app.messages.readonly. Existing apps must be approved again for this added scope. "
            "The app must be a member of the space; capability verification occurs on a message from that space.",
            "Cinna sends Markdown with every message, so the console 'Markup syntax' "
            "setting does not matter. Switch this channel to Chat markup if "
            "formatting misbehaves.",
            "Use 'Test outbound' here to confirm the credential works, then message "
            "the bot from Google Chat.",
        ]
        return details, steps

    def build_sync_response(
        self, text: str | None, thread_key: str | ChannelReplyTarget | None = None
    ) -> dict[str, Any]:
        """Render the webhook's own HTTP response as a message.

        ``thread`` is not decoration. A Chat app's synchronous response with no
        ``thread`` is posted as a **new top-level message in the space** — so
        without this the pipeline's first word to a sender ("working on it", or
        a denial) appeared outside the conversation it was answering, while
        every later message, posted through :meth:`send_message` with an
        explicit ``thread.name``, appeared inside it. One reply in the room and
        the rest in a thread, from the same exchange.

        ``thread_key`` is ``None`` only for the ``added_to_space`` welcome,
        which genuinely has no thread yet and is correct as a space-level post.

        Always Chat markup, sent as ``MARKUP_SYNTAX_CHAT``: there is no channel
        here to read ``markup_syntax`` from, and the response only carries
        short platform notices.
        """
        if not text:
            return {}
        body: dict[str, Any] = {
            "text": self._address_asker(markdown_to_chat(text), thread_key, "chat")[
                :_MAX_MESSAGE_CHARS
            ],
            "markupSyntax": _MARKUP_SYNTAX_FIELD["chat"],
        }
        if isinstance(thread_key, ChannelReplyTarget):
            if thread_key.transport_hint:
                body["thread"] = {"name": thread_key.transport_hint}
            elif thread_key.mode == "thread_reply" and thread_key.thread_key:
                body["thread"] = {"name": thread_key.thread_key}
            elif (
                thread_key.mode == "quote_reply"
                and thread_key.reply_to_message_id
                and thread_key.reply_to_last_update_time
            ):
                body["quotedMessageMetadata"] = {
                    "name": thread_key.reply_to_message_id,
                    "lastUpdateTime": thread_key.reply_to_last_update_time,
                }
        elif thread_key:
            body["thread"] = {"name": thread_key}
        return body


__all__ = ["GoogleChatAdapter"]
