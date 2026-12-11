# User Messages: technical reference

Business rules: [user_messages.md](user_messages.md).

## Data model (`backend/app/models/messages/`, migration `c062bfcfd728`)

- `UserMessage` (`user_message.py`): `id`, `thread_id` (own id for a first message), `reply_to`, `sender_id` / `recipient_id` (nullable, ON DELETE SET NULL), `title`, `summary`, `body` (Text), `created_at`.
- `UserMessageFile`: `message_id`, `path`, `size`, `mime_type`, `sha256`.
- `UserMessageSide`: one row per participant: `message_id`, `user_id`, `role` (sender|recipient), `updated_at` (the sync cursor), `read_at`, `handled_at`, `archived_at`. Deleting a copy deletes the row.
- `UserMessageSend` (`user_message_send.py`): idempotency ledger `(sender_id, client_ref)` unique, `content_hash`, `message_id`, `created_at`; also the rate-limit count.
- `UserMessageMute` (`user_message_mute.py`): `(user_id, muted_user_id)`.
- Schemas: `UserMessageCreate`, `UserMessagePublic` (with `body`), `UserMessageListItem` (without), `UserMessagesPublic {data, count, waiting_count}`, `UserMessageThreadPublic`, `UserMessageUpdate`, `UserMessageMutesPublic`.

## Routes (`backend/app/api/routes/user_messages.py`, prefix `/api/v1/messages`, user token, sync handlers)

| Route | Notes |
|---|---|
| `POST /api/v1/messages/` | multipart: form `payload` (JSON `{client_ref, recipient_id, title, summary, body, reply_to?}`) + repeated `files` (file name = relative path). 201; 200 for a retry. 400 `recipient_self`, `reply_recipient_mismatch`, refused file; 404 `recipient_unavailable`; 409 `client_ref_conflict` (other content), `client_ref_used` (same content, sender deleted it); 413/422 limits; 429 `rate_limited` with `Retry-After` |
| `GET /api/v1/messages/` | `box=inbox\|sent\|archived`, `limit` 1-100 (default 50), `skip`, or the cursor `updated_since` + `updated_since_id` (ascending `(updated_at, id)`; with `skip`: 422; `updated_since_id` alone: 422). No `body`. Deletions are not in the delta |
| `GET /api/v1/messages/{id}` | full message; does not mark read |
| `GET /api/v1/messages/{id}/files/{file_id}` | always `attachment`, `nosniff`, `private, no-store` |
| `GET /api/v1/messages/threads/{thread_id}` | messages the caller still holds, oldest first |
| `PATCH /api/v1/messages/{id}` | `read: true`, `handled: true` (recipient only: 400 `recipient_only`), `archived: bool`; first write wins; a no-op moves nothing |
| `DELETE /api/v1/messages/{id}` | caller's copy; purge when none left |
| `GET /api/v1/messages/mutes`, `PUT` / `DELETE /api/v1/messages/mutes/{user_id}` | idempotent; 400 for oneself |

A stranger's or deleted message is 404 `Message not found`. Registration in `backend/app/api/main.py`; `/mutes` and `/threads` are declared above `/{id}`.

## Services (`backend/app/services/messages/`)

- `user_message_send_service.py` `UserMessageSendService.send/_store`: cheap unlocked limit pre-check, ingest, then under the user locks: ledger replay, `reply_to` checks (marks the original handled when the caller is its recipient), recipient check, limit (counted in the DB from the ledger; only created messages count), insert (muted: the recipient side starts archived), promote files. `IntegrityError` on the unique ledger key redoes the locked part once.
- `user_message_service.py` `UserMessageService`: list/get/thread/file, `update`, `delete`, mutes, `before_account_delete`, `sweep` (orphans, ledger rows older than 30 days whose sender copy is gone, stale scratch and folders without a row; called from `file_cleanup_scheduler.run_cleanup`).
- `user_message_locks.py`: per-user `pg_advisory_xact_lock` in sorted order; timestamps come from `clock_timestamp()` after the lock so cursor clients cannot skip a late commit. Nothing may await while a lock is held, so account deletion runs on a worker thread.
- `user_message_storage.py`: `<USER_MESSAGE_STORAGE_DIR>/<message_id>/<path>` with `.tmp/<uuid>/` scratch on the same filesystem; `file_path` refuses symlinks and escapes.
- `user_message_errors.py`: `UserMessageError(status, detail)` and `user_message_errors()` mapping it to HTTP.
- `user_message_post_commit.py` (`UserMessageEffects`, `run_post_commit`, run as a background task) and `user_message_notifier.py`: emit `user_message_received` / `user_message_updated` (`meta {message_id}` only) and the email.
- File ingest reuses `services/artifacts/artifact_ingest.py` through the keyword-only `limits`, `storage`, `refuse_excluded` and `allowed_prefixes` parameters (defaults keep artifact behaviour). `UserMessageSendService` passes `_ALLOWED_PREFIXES = ("app-data/storage/",)`: `excluded_prefix` judges a path under such a prefix by the A10 rules on the remainder, so only the `app-data/` rule is lifted. The refusal message is `These files cannot be uploaded: <record, ...>`, each record the file or its excluded folder with a trailing `/`.

## Events, email, discovery

- `EventType.USER_MESSAGE_RECEIVED` / `USER_MESSAGE_UPDATED` (`models/events/event.py`), sent to the holder's `user_{id}` room only. A send emits `updated` to the sender, a reply a second `updated` for the original, PATCH/DELETE `updated` to the caller, account deletion `updated` to each surviving holder. Frontend: `EventTypes` in `frontend/src/services/eventService.ts`.
- Email: `NotificationType.USER_MESSAGE` in `notification_catalog.py` (label "Messages", immediate, on by default, template `user_message.mjml`, `dedup_scope="message_id"`, `throttle_bucket="user_message"`). Context is `project_name`, `sender_name`, `title`, `link` (`{FRONTEND_HOST}/message/{id}`); name and title are escaped in the template, and control and bidi characters are stripped from the subject. The notifier skips the email when `EmailConfirmationService.is_outbound_email_allowed(sender)` is false, and a muted arrival gets none.
- `backend/app/main.py`: `"messages": 1` in `/.well-known/cinna-desktop`.
- `account_api_proxy_policy.py`: `messages` is a denied path for `cinna api`.

## Configuration and infrastructure

`USER_MESSAGE_STORAGE_DIR` (`/app/data/messages`, a persisted mount: `HOST_USER_MESSAGE_STORAGE_DIR` in `docker-compose.yml`), `USER_MESSAGE_MAX_FILES` 20, `_MAX_FILE_BYTES` 25 MiB, `_MAX_TOTAL_BYTES` 50 MiB, `_MAX_BODY_BYTES` 200 KB, `_SENDS_PER_HOUR` 30 (`core/config.py`). The body cap for `POST /api/v1/messages` is in `core/artifact_upload_limit_middleware.py` (total plus overhead); `frontend/nginx.conf` allows 55m for that path only.

## Web page (`frontend/src/components/Messages/`, routes `/messages` and `/message/$messageId`)

- `routes/_layout/messages.tsx` (search `box`, `page`), `routes/_layout/message/$messageId.tsx`. Sidebar entry "Messages" with a count badge and 60 s refetch (`Sidebar/AppSidebar.tsx`, `Sidebar/Main.tsx` `badge`); live invalidation on both events.
- `MessagesList.tsx` (30 per page, server-paged), `MessagePage.tsx`, `MessageComposer.tsx` (one `client_ref` per composed reply, kept across retries), `messageFormat.ts` (`replyContent`), `MutedPeopleSheet.tsx`, `messageQueries.ts` (query keys, `useWaitingMessageCount`), `MessagePrivacyNote.tsx`.
- **Body rendering is a security boundary** (`MessageMarkdown.tsx`, `messageMarkdown.worker.ts`). The body is parsed and sanitised (`remark-parse`, `remark-gfm`, `remark-rehype`, `rehype-sanitize`; no raw HTML) in a Web Worker. The page gives the worker 10 s to load and 2 s to parse, then terminates it; a tree over the node, depth or character caps, or a very long word, also falls back. The fallback is plain text. Images become links; only absolute `http(s)` links, opened with `noopener noreferrer`. `vite.config.ts` aliases `decode-named-character-reference` to its non-browser build because the worker has no `document`.
