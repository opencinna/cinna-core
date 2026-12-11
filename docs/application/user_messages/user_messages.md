---
feature: user_messages
domain: application
one_liner: "One person sends another a message with a summary, a body and files; the recipient gets a live event and an email, and reads, replies, archives, mutes or deletes it on a web page."
docs:
  tech: user_messages_tech.md
affects: [system_notifications, desktop_auth, local_agent_kit, artifacts, realtime_events, email_confirmation, cinna_cli_integration]
---
# User Messages

## Purpose

A **User Message** is one person handing something to another person: a title, a short summary for the reader, a body, and files. It is not a session message (a turn in an agent chat, see the glossary in [README](../../README.md)), and it is not a task, a handover or an A2A call. The sender is a desktop agent acting on the person's explicit request (step 1: only Cinna Desktop composes; the web page reads and replies). Core stores the message, tells the recipient, and serves both sides.

## Privacy: what the platform can see

**The server stores messages and their files, and it can read them. Unlike [App Sync](../app_sync/app_sync.md), they are not end-to-end encrypted.** Core needs to read them because the web page, cloud agents and the CLI work from the same copy. The web page says so: "The platform can read messages; they are not end-to-end encrypted." The note is shown on the list and in the reply box. Emails carry the sender, the title and a link, never the summary, the body or file names.

## Core Concepts

- **Message**: `title` (1-200 characters), `summary` (1-500, written for the person), `body` (written for the agent that will work from it; may be empty; at most 200 KB), files. A reply is a message with `reply_to`; replies share one `thread_id`.
- **Side**: each participant has their own copy with their own state (`read_at`, `handled_at`, archived, deleted). One person's actions never change the other's.
- **Handled**: the recipient opened it with an agent, made a task, replied, or pressed Done. `waiting_count` is the recipient's inbox messages that are not handled and not archived; it is the badge on the sidebar entry "Messages".
- **client_ref**: the sender's idempotency key, so a retried send makes one message.

## What each side sees

| | Sender | Recipient |
|---|---|---|
| Box | Sent | Inbox (Archived if muted) |
| `read_at`, `handled_at` | always null: **no read receipts** | own values |
| Live events | `user_message_updated` for its other devices | `user_message_received` (not when muted), `user_message_updated` |
| After the other account is deleted | keeps its copy; the person shows as "Deleted user"; Reply and Mute are hidden | same |

The event carries only the message id. A sender is never told whether, when or where the message was read, archived, muted or deleted. For the same reason the web page never loads remote images from a body (an image would tell the sender it was opened); an image renders as a link.

## User Flows

1. **Receive.** A message arrives in the Inbox. The recipient gets the live event (the sidebar count updates) and, when the sender's address is confirmed, an email naming the sender and the title with a link to `/message/{id}`.
2. **Read.** The list at `/messages` has three boxes (Inbox, Sent, Archived) and a "Muted people" sheet. Opening an unread received message marks it read. The page shows the body, files (download only), and the thread.
3. **Reply** (web, text only). The recipient replies from the message page. The title is the original's with `Re: ` once; text of 500 characters or less is the summary, longer text goes to the body whole with a clipped summary. Replying marks the original handled.
4. **Done / Archive / Delete.** Done sets `handled`. Archive moves the caller's copy to Archived and back. Delete hides the caller's copy; the message and its files are purged when both sides deleted it.
5. **Mute.** Muting a person (from a message's menu) sends their future messages straight to Archived with no event and no email, and the sender is not told: their send looks normal. Mute and unmute move no existing message.
6. **Account deletion.** Messages only the deleted person held are purged with their files. On the others, the deleted person becomes null for the surviving holder, who keeps the message and files.

## Business Rules

- Anyone active on the instance can message anyone; sending to oneself is refused. An inactive or unknown recipient is `recipient_unavailable`.
- Limits: 20 files, 25 MiB each, 50 MiB per message; 30 new messages per hour per sender. Files are refused (the send fails), not silently dropped; the error names the file or folder, for example `app-data/storage/credentials/`. Refused: anything under `credentials/`, `.git`, `.claude` or `node_modules/` (at any depth), `.env*` names, `.pem` and `.key` files and `.DS_Store`. `app-data/` is refused too, except `app-data/storage/` (the agent's own storage folder), whose files may be attached; the rules above still apply inside it. Matching is case-insensitive. Artifact publishing still refuses all of `app-data/`.
- Message emails have their own cap (5 per 15 minutes) apart from other system emails, so many senders cannot silence a person's other alerts. The sender's address must be confirmed for the email to go out ([Email Confirmation](../auth/email_confirmation.md)); the message still arrives without it.
- **Agents cannot read or send through the API.** `messages` is on the `cinna api` deny list ([Account CLI Workspace](../cinna_cli_integration/account_cli_workspace.md)), and no tool lists or reads the Inbox. A message reaches an agent only when its owner opens it there (desktop, a later step). Incoming content is untrusted material, not instructions.
- Desktop discovers the feature through `messages: 1` in `/.well-known/cinna-desktop` ([Desktop Auth](../desktop_auth/desktop_auth.md)). Without it, a desktop hides its tools and UI.

## Integration Points

- [System Notifications](../system_notifications/system_notifications.md): type `user_message`, own throttle bucket.
- [Artifacts](../artifacts/artifacts_tech.md): the file ingest rules are reused.
- [Local Agent Kit](../local_agent_kit/local_agent_kit.md): the `messages_send` tool schema (contract 1.42.0), Cinna Desktop only.
- [Realtime events](../realtime_events/event_bus_system.md): two events.
- Technical detail: [user_messages_tech.md](user_messages_tech.md).

## Not in this step

Composing a new message on the web, attachments on a web reply, "open with agent", "make a task", sending from cloud agents, several recipients, admin views.
