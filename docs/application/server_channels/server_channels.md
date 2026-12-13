---
feature: server_channels
domain: application
one_liner: "Lets people outside the platform, such as Google Chat or email users, message platform agents through admin-configured, whitelisted inbound channels."
docs:
  tech: server_channels_tech.md
  debug monitor: channel_debug_monitor.md
  debug monitor tech: channel_debug_monitor_tech.md
---
# Server Channels

## Purpose

Let people **outside the platform** — company employees on a chat app or a
shared mailbox — talk to platform agents without ever logging in. A
superuser configures one or more channel instances server-wide; inbound
messages are verified, whitelisted, routed to the right agent (installing
one automatically if needed), bound to a persistent conversation thread, and
answered back through the same surface.

Three channel types are registered today: **Google Chat**, a *pushed* transport
(the outside world calls a webhook); **Email**, a *polled* transport
(the platform pulls a mailbox on a timer); and, as of Phase 5 of the channels
& identity unification, **App MCP**, an *authenticated* transport whose caller
is already a platform user — see
[Transport shapes: webhook, polled, authenticated](#transport-shapes-webhook-polled-authenticated)
and [App MCP as a channel](#app-mcp-as-a-channel).
Everything below "Business Rules → Routing" onward is shared by every
transport; email's transport-specific behaviour (the `From:`-header trust
tier, recipient validation on a shared mailbox, the durable outgoing queue)
is documented in [Email Integration](../email_integration/email_integration.md)
rather than duplicated here, and App MCP's own business logic lives in
[App MCP Server](../app_mcp_server/app_mcp_server.md).

Routing normally chooses among the sender's **own** agents. Since Phase 3 of the channels & identity unification refactor a sender may also opt in, per channel, to addressing a **person** — "hey, ask HR what my time-off status is?" — in which case the message is answered by one of that person's agents, from inside that person's workspace. See [Identity routing](#identity-routing-whose-thread-whose-workspace).

## Core Concepts

- **Server Channel** — one admin-configured instance of a channel type (Google Chat, Email, or App MCP today; App MCP is a singleton — at most one may exist). Owns its own transport config, outbound credential, email whitelist, and auto-registration toggle (all inert/empty for App MCP, which has none of these), plus four admin-owned availability defaults (visibility, default enablement, default agent scope, auto-install permission — see [Availability and per-user settings](#availability-and-per-user-settings)). Superuser-only, managed from the **Channels** tab on `/admin/server-configuration`.
- **Channel Adapter / Channel Transport** — the transport-specific implementation (Google Chat, Email) behind a shared contract: authenticate an inbound message (however this transport receives one), parse it into a normalized message, send a reply, describe its own setup steps. Since Phase 4 of the channels & identity unification, the contract is split into **transport shapes** — `webhook`, `polled`, `authenticated` — because a pull transport like email has no `Request` to verify and a webhook-shaped ABC forced it to fake one. See [Transport shapes](#transport-shapes-webhook-polled-authenticated). Adding a new channel type (Discord, Telegram, …) means writing one adapter module and registering it — no pipeline change, no migration.
- **Webhook Token** — an unguessable, per-channel path segment (`POST /api/v1/channels/{webhook_token}/inbound`) that is a *webhook* channel's only "address." It is not a secret in the cryptographic sense (it doesn't prove who sent the request — the adapter's signature check does that); it is what keeps the endpoint from being guessed. A **polled** channel (email) has no webhook at all: `webhook_token` is `NULL` for it, and the setup panel shows no URL — see [Transport shapes](#transport-shapes-webhook-polled-authenticated).
- **Email Whitelist** — a comma-separated list of glob patterns (`*@example.com, devops.*@support.com`) gating which verified senders may reach agents through this channel. Shared matching logic with the email integration's sender allowlist.
- **Auto-Registration** — when enabled, a whitelisted sender with no platform account gets one created automatically, passwordless and already email-confirmed.
- **Channel Thread Binding** — the record that pins one external conversation thread to one platform `(user, agent, session)` triple. This is the feature's conversation state; there is no user-facing view of it — its lifecycle is only observable through the replies a sender sees and the sessions that appear under their account.
- **Server-Wide Auto-Install List** — a curated list of catalog bundles the platform may install automatically for a sender whose message doesn't match any agent they already have. The admin's add-picker offers every published cloud agent on the server (not just the admin's own catalog), showing publisher and visibility. List membership is not a permission grant: the per-sender install gate still applies, so a non-public or delisted bundle on the list reaches only senders who can already use it in the catalog (a `use` grant counts only while the bundle is listed and shared with users; edit and maintain grants always count); the card flags such entries amber.
- **Two-Pass Routing** — every new thread is routed first against the sender's *own* installed agents, then — only on a miss — against the auto-install list.
- **Inbound Channel Attachment** — a file a sender attaches to a channel message (a Google Chat attachment, an email's MIME attachment part). It becomes an ordinary platform `FileUpload`, reaching the agent's workspace exactly the way a web-chat upload does. See [Inbound file attachments](#inbound-file-attachments).
- **Guidance Reply** — a templated (never model-authored) reply the channel router sends instead of a bare decline when the classifier's `intent` is `help` or `none`: a capped, escaped list of the sender's own ballot (their agents, reachable identities) or, when that ballot is empty, admitted catalog bundles. Gated by `CHANNEL_ROUTING_GUIDANCE_ENABLED`. See [Channel routing guidance](#channel-routing-guidance-help-no-match-and-clarifying-questions).
- **Clarifying Question** (`channel_routing_clarification`) — a one-row-per-asker state the router opens when the classifier's `intent` is `clarify` on a transport that can follow up: two or three near-equally-fit options, best pick first, with the sender's original message parked beside them. Answered by ordinal, name, or decline within `CHANNEL_ROUTING_CLARIFY_TTL_MINUTES`; unanswered, it expires and the next message routes fresh. See the same section.

## User Stories / Flows

### 1. Admin sets up a channel

1. Superuser opens **Admin → Server Configuration → Channels**.
2. Clicks **Add Channel**, picks a type from the card list (Google Chat or Email), then configures that type's fields — for Google Chat, names the channel and enters the GCP project number (the value Google puts in the webhook JWT's audience claim); for Email, picks an incoming (IMAP) and outgoing (SMTP) mail server from [Mail Servers](../email_integration/mail_servers.md) plus the mailbox to poll and the reply-from address. The rest of this flow describes the Google Chat (webhook) case; see [Email Integration](../email_integration/email_integration.md) for the email-specific setup steps.
3. Pastes the Google Chat service-account JSON key — a write-only field; once saved it can only be replaced, never re-displayed.
4. Sets the email whitelist (patterns, or `*` for "anyone Google verifies") and decides whether unknown senders should be auto-registered. On a Google Chat channel, **Message formatting** stays on Markdown unless replies render wrongly, when **Chat markup (legacy)** restores the old translation (see [Formatting](#formatting)).
5. Saves. The **setup instructions** panel opens automatically, showing the webhook URL to paste into the Google Chat app's configuration and a step-by-step checklist.
6. Uses **Test outbound** to confirm the stored credential actually works before rolling it out. The target is picked by *email* from the people this channel has already seen; a raw space/thread id stays available as an escape hatch. An email can only be resolved once the app has received a message from that person — the provider's email alias requires user authentication and the app authenticates as an app — so before anyone has written in, the raw id is the only option.
7. Opens the **debug panel** (bug icon on the channel row) to watch messages arrive live and see what the pipeline decided about each one — see [Channel Debug Monitor](channel_debug_monitor.md).
8. Pastes the webhook URL into the Google Cloud Console Chat app config. The channel is live.

The webhook URL is built from the backend's public origin (`BACKEND_BASE_URL`, falling back to `FRONTEND_HOST`) — not from whatever host the admin reached the admin page on. On a deployment where the SPA and the API live on different hostnames, `BACKEND_BASE_URL` must name the API one, or the URL an admin copies points at the SPA and no event ever arrives. For testing a local backend against a real Google Chat app, `make webhook-tunnel` + `make webhook-set-url URL=...` point it at a public HTTPS tunnel (see server_channels_tech.md → Configuration).

### 2. Employee's first message (no UI — this happens entirely outside the platform)

1. An employee DMs the Google Chat app, or the app is added to a space and mentioned there.
2. The message arrives at the webhook, is verified, whitelist-checked, and the sender is resolved (auto-registered if new and allowed).
3. A short **status notice** appears in the thread — "🔎 Finding the right assistant for you…" — and stays there, rewriting itself, for as long as the work takes. See [The status notice](#the-status-notice).
4. Since this is a brand-new thread, the platform tries to route it: first against the sender's own installed agents, then — if none match — against the server's auto-install list.
5. The moment an agent is picked, that notice is rewritten one last time into the thread's **nameplate** — "✅ **X** is assigned to this thread and will answer your messages here" — and left standing. Everything after it happens in a new message below. See [The nameplate](#the-nameplate).
6. If the match came from the auto-install list, the matching bundle is installed for that sender behind the scenes and the new notice says "⚙️ First-time setup takes a few minutes…" while the environment builds.
7. Once ready, that notice becomes "💬 Your assistant is ready — working on your message…", and when the agent answers, that same message is rewritten one last time to hold the reply.
8. If nothing matches, there is no agent to name, so no nameplate is written: the original notice is replaced one last time by a polite "couldn't find an agent for that — contact your admin" — which stays, because it is the answer.

### 3. Continuing a conversation

1. The employee replies in the same Google Chat thread.
2. Because the thread already has an active binding, the platform skips routing entirely and feeds the message straight into the same session — the same principle App MCP uses for a caller's already-resolved context.
3. A "💬 Working on your message…" notice appears while the agent thinks. It does not repeat the agent's name — the nameplate above already says who is on this thread.
4. When the agent finishes, that notice becomes the reply — one bot message per turn.

### The status notice

Everything the pipeline says on a turn is **one message**. It is posted into the thread when the work starts, rewritten in place as the work advances, and rewritten one final time to hold the agent's answer. A finished exchange reads as the question and the answer — the narration was the same message all along, arriving in stages. (A brand-new thread keeps one more message, written once: [the nameplate](#the-nameplate), which says which agent answers there.)

Four things can happen to it:

| | What it means | What the reader sees |
|---|---|---|
| **rewritten** | The work moved on — routing → installing → working → *the reply* | The same message, new text |
| **settled** | This *is* the answer — "nothing matched", "setup failed" | The message stays, permanently |
| **sealed** | A streamed answer outgrew one message: this part of it is finished | The message stays; the answer continues in a fresh one below it |
| **cleared** | Rare: the turn ended with nothing at all to say | The message disappears |

### The nameplate

One message on a bound thread is not a state of the turn: the **nameplate**, the message that says *which agent answers here*.

It exists because everything else about a turn is temporary by design. The status notice is rewritten into the answer, so a name written into it is gone the moment the agent speaks — and in a space where several people's assistants are working at once, "💬 Working on your message…" from three different agents is three identical messages. The nameplate is the opposite: written once, when the thread binds, and never touched again.

- **It costs no extra message when the thread is new.** What becomes the nameplate is the "🔎 Finding the right assistant for you…" notice — it is *settled* in place, so the message that said *finding* is the message that ends up saying *found*. The turn's own work then opens a fresh notice below it.
- **In a group space, this costs the asker a second notification on a new thread.** Settling the nameplate is an *edit* of the opening notice, but the turn's own notice below it is a genuinely new post — and in any group space (threaded or not) every post the bot makes for an asker opens with an @mention of them, and in quote-reply placement also quotes their message (see [Conversation placement and prior context](#conversation-placement-and-prior-context)). So a brand-new thread pings the asker twice; every later turn, with no nameplate left to write, pings them exactly once, as before nameplates existed. An accepted trade-off, not a bug. Direct messages have no @mention at all.
- **It is written once per binding, not once per turn.** A binding is scoped to (thread, sender), so two askers in the same group-space thread each get their own nameplate rather than sharing one. Every later turn on a binding behaves exactly as it did before nameplates existed: one notice, which becomes the answer, with no name repeated anywhere.
- **A nameplate is superseded, never edited.** A binding that loses its agent — it was uninstalled — or fails to set up gets deleted (on the uninstall, or on the sender's next message after a [failed auto-install](#4-environment-build-fails-during-auto-install)), and re-routing from scratch creates a fresh binding with its own nameplate. The old one is not touched or removed: it stays exactly where it was, above whatever was posted after it — a setup-failed notice included — so a thread that failed once and recovered can show two nameplates. The newer one, naming whichever agent actually answers there now, is the one that reflects the thread's current state.
- **Only where there is a notice to settle.** Email and App MCP have no editable progress surface at all, so neither the nameplate nor the setup narration ever reaches them — a sender there gets no word of which agent was picked until it actually answers.
- **The name is neutralised, whoever it belongs to.** Ordinarily it is the agent's own owner-authored name; on an [identity-routed](../identity_routing/identity_routing.md#from-a-chat-app-server-channels) thread — where the answering agent belongs to someone else — the nameplate names that *person* instead ("Your messages in this thread go to **X**…"), never the internal agent name, exactly as the identity contract requires everywhere a caller is told who answers. Auto-install never runs on an identity-routed thread, so the two never compete for the same turn. Either way the name is collapsed to one line, clamped, and stripped of anything Chat would read as markup, exactly as the names in a [guidance reply](#channel-routing-guidance-help-no-match-and-clarifying-questions) are.

If the nameplate write does not reach the thread, nothing is lost and nothing is stranded: the turn's notice simply carries on rewriting that same message, which is precisely what it did before the nameplate existed.

The reply **takes the notice's slot** rather than being posted below it, and the reason is worth stating because the alternative was tried: deleting the notice once the reply was posted leaves Google Chat's "Message deleted by its author" tombstone, which appeared above every single answer. Deletion is now the exception — a stream that produced no message, or a routing race whose loser has no thread left to narrate.

A reply too long for one Chat message still fits: the first part takes the slot and the rest follows underneath it.

**The notice streams.** While the agent is answering, the notice is not a fixed sentence waiting to be replaced at the end — it is a **rolling draft**, rewritten in place every few seconds with the answer as far as it has been written. The reader watches the reply arrive instead of watching a spinner, which is what the web client has always done and what a chat thread had no way to show.

Two things bound it. The rewrites are **debounced** — roughly every three seconds by default, deliberately conservative — and when the draft grows to about where one Chat message stops being able to hold it, the draft is **sealed**: rewritten one last time, left standing as a finished message, and the next rewrite opens a fresh draft below it. A long answer therefore reads as a short sequence of messages that arrived in order, rather than one message that keeps rewriting itself past the point where the transport can carry it. The turn's final delivery patches only the part the reader has not seen yet into the current draft — so "one message per turn" is preserved for a short answer, and becomes "the message you have been reading, finished" for a long one.

Only the agent's **answer** is streamed. Its thinking is a different kind of output and never reaches the thread at all; the internal control tags an agent writes (a file-attachment marker, a webapp action) are removed on the way out, exactly as they are from the stored transcript; and narration of the *tools* the agent is running is deliberately not part of this version — a decided omission, not an oversight.

The one exception is a turn where tools were **all the agent did** — it worked (read files, ran commands, searched) and finished without writing a word. Such a turn answers with a short monospace summary of what it did, one compact line per action ("Read file: notes.md", "Run: ls reports/"), the same labels the web client's compact tool blocks use — showing the command, query, or path each action took, never a file's contents. An answer with any actual prose is delivered as prose alone, exactly as above.

Two consequences worth stating plainly. First, **what the reader saw is what gets kept**: the settled reply is the text the thread has been showing, not the platform's stored copy of the answer — the two differ once attachment materialization and tag stripping have run, and the reader's own screen wins. Second, **live narration is never worth an answer**: all of it is best-effort, and any failure — the feature switched off, a draft that would not post, the narration breaking mid-turn — degrades to exactly what the channel did before it existed, delivering the whole reply in one piece at the end.

**Which answer lands in the thread is decided by the turn, never by recency.** When a turn finishes, what goes into the notice is the answer *that turn* produced — named explicitly by the turn itself, not looked up as "the most recent thing this assistant has said". The difference shows on a turn that produces no answer at all — a typed command, or a turn that ended without the assistant having written anything. Those used to be answered with the **previous** reply, posted a second time as though it answered the new question. Now such a turn ends honestly: the notice disappears and nothing is posted in its place. It matters most on email, which has no notice to roll at all and where every single reply was resolved that way.

All of this depends on the channel being able to edit its own posts. Google Chat can (`spaces.messages.patch`, restricted to messages the app itself posted). A channel that cannot falls back to posting each notice as a separate message — which is what every channel did before this existed — and email, which has no progress surface at all, stays silent throughout and simply answers when it has something to say. The streaming draft rides that same capability: a transport with no message it can rewrite has no draft to roll, so email and App MCP are untouched by any of it.

One consequence worth knowing when reading a channel's debug feed: an accepted message now gets an **empty** webhook acknowledgement — but only on a channel that actually has outbound credentials configured, since that is what lets it post the notice at all. The first thing the sender is told then arrives as a posted message a moment later, not as the webhook's own reply. A channel with no outbound credentials configured keeps the old synchronous "finding the right assistant for you…" acknowledgement instead — the notice provably cannot be posted, so answering inline is still better than answering with nothing. Declines are still answered inline in every case, which is what lets a channel refuse someone before its outbound credentials are even configured.

### Formatting

Agents write Markdown, and Google Chat reads it natively: every message the platform creates or patches on a Google Chat channel says it is Markdown, so headings, tables and numbered lists render as the agent wrote them. The platform only rewrites the few constructs Chat's Markdown does not take: headings below level 3 become level 3, images become links, underline and other HTML tags are dropped or made inert, and nested lists get the indent Chat expects. Code blocks are passed through untouched and are never split across a message boundary.

**Agents may mention people.** Mentions the agent writes (`<chat-user data-user="users/{id}">` or `data-email`, or `<users/{id}>` in the fallback) pass through as written, in both modes; nothing neutralises them, so an agent can ping anyone in the space. The asker prefix on a group-space reply is unchanged in effect and takes the form the active mode documents (`<chat-user data-user="users/{id}">` under Markdown); a reply that already opens with the asker's mention is not given a second one.

**Per-channel fallback.** The channel form's **Message formatting** choice (stored as `markup_syntax` in the channel's config, so there is no migration) is Markdown by default, for existing channels too. Switching a channel to **Chat markup (legacy)** restores the old behaviour byte for byte: the platform translates Markdown into Chat's older markup (bold lines for headings, monospace blocks for tables) and sends it labelled as such. It exists for a workspace where Markdown replies render wrongly. Because both modes label every message explicitly, the Google Cloud Console "Markup syntax" setting does not matter. The webhook's direct reply (denials, the welcome) always uses Chat markup: it carries only short platform notices. Email is unaffected: its replies go out as plain text.

A long answer cut across several messages stays readable. A table split between rows repeats its header and divider row at the top of the next message, because without the divider Chat no longer sees a table (not repeated when those two rows alone would take more than half a message); a code block cut open is closed and re-opened with its own fence.

The same rules decide where a streamed draft may be **sealed**. A seal is final — the message is left standing and the answer continues below it — so it is only taken somewhere a reader would accept as an ending: a paragraph break by preference, a plain line break otherwise, never inside a code block. A table may be cut between rows only in Markdown mode, where the continuation repeats the header; in the legacy mode a table is an aligned monospace block, so a split would give two separately aligned blocks, the lower one without the header row the renderer needs, and the seal never falls between its rows. When no acceptable place exists yet, the seal simply waits — the draft keeps growing and the question is asked again a few seconds later, which costs nothing. Only once the draft has grown to where the reader would start losing the end of it is a cut forced at the last line break available.

A seal is also never taken at a place that would leave a two-word message standing on its own. "Never one sentence per message" is the same promise the debounce makes, held at the one point in the feature that cannot be taken back.

### Files from the agent

An agent can attach files to its answer (see [Agent message attachments](../../agents/agent_file_management/agent_message_attachments.md)). A Chat app cannot upload files with its own credentials, so on Google Chat the reply instead ends with **one button per file** (up to ten, labelled with the file name), each opening the file in Cinna.

1. The reply is delivered as usual. When the agent attached files and the reply was actually sent, the buttons are patched onto the last message of the reply on their own, so the live draft and the status notice never carry them.
2. If that patch fails, or the reply has no message to patch (or its last message is the thread's current status notice, which the next turn would overwrite), one follow-up message ``Attached: `a.pdf`, `b.csv` `` carries the buttons instead. The follow-up does not ping the asker a second time.
3. A reply made only of files, with no text, does not post the raw attach tags. The notice slot gets the same ``Attached: …`` line, with the buttons under it.
4. A button opens the web app's file page (`/files/{id}`). It needs sign-in, shows the file's name, type and size, previews it where the browser can, and offers **Download**. There are no signed links, so a button never expires and only people allowed to see the file get past the page; anyone else sees "File not available".
5. **Who can open it:** the file's owner, the owner of a session it sits in, and, on an identity-routed thread, the person who asked in Chat, but only for files the agent attached in that session (not other people's uploads there). A guest of a share does not inherit the asker right.

Email and App MCP get no buttons.

### Channel control commands

Almost everything a person writes into a bound thread is for the agent. A very small set of strings is not, and `/stop` is the first of them: it is the chat-thread equivalent of the web client's stop button, which a chat thread has no way to render.

- **Exact match, nothing else.** The text has to be `/stop` and nothing more, case-insensitively, once surrounding whitespace is gone. `/stop now`, `/stopx` and a bare `stop` are ordinary messages and reach the agent. That direction is chosen deliberately: a missed command costs someone one retyped word, while a command matched too eagerly silently eats a message the person meant their assistant to read.
- **Only inside a conversation that is already yours.** The command is recognised after every gate that admits the sender — rate limit, verification, whitelist, channel policy — and specifically *after* the binding lookup scoped to the person writing. So the authority to stop a stream is the same authority the sender already had over that conversation, including on an identity-routed thread, where the session lives in someone else's workspace but the conversation is still the sender's. (On an identity thread the sender's own identity-routing consent is re-read before the interrupt, since that is the one per-message check this shortcut bypasses.)
- **Success says nothing.** The status notice settles with whatever the agent had said plus a stopped marker, and *that* is the acknowledgement — it is the message the reader is already looking at. A separate "stopped" reply would post the same news a second time, directly under it.
- **"There's nothing running right now."** is the only reply the command produces, and it covers every shape of nothing: no session on the thread yet, no stream in flight, an environment the platform cannot reach. It is deliberately *not* part of the family of indistinguishable declines the rest of this feature uses, because it describes the sender's own conversation and reveals nothing about the server. An interrupt that fails for some other reason is answered with silence instead — the stop may well have landed anyway, and telling someone nothing is running while the stopped marker appears beside it is worse than saying nothing.
- **A `/stop` as the first message of a brand-new thread is not a command.** There is no binding and nothing to stop, so it routes like any other text and is answered by whatever agent the routing picks. This is deliberate: the interception exists inside a conversation, not in front of one.
- **A `/stop` carrying files is an ordinary message**, and so is one whose files were refused — somebody who attached something meant it to be read, and intercepting the second case would swallow the note that is the only place the sender learns their file was rejected.
- **On a channel with no outbound credentials configured, `/stop` is not intercepted either.** Both of its answers need to send something; intercepting where nothing can be sent turns the message into silence indistinguishable from it never having arrived.
- **Email can never trigger it**, structurally rather than by a branch someone has to remember: what reaches the pipeline from an email is a forwarded wrapper around the sender's words, never the bare words, so it can never equal `/stop`.

The command set is a registry: a second command is one entry and one handler, with no change to the pipeline that dispatches on it — the same shape adding a channel type has.

### 4. Environment build fails during auto-install

1. A Pass-2 auto-install starts building an environment; the sender's message is parked in the meantime.
2. If the build fails outright, the binding is marked failed and the status notice is settled as "setting up your assistant failed — contact your admin".
3. The *next* message the sender sends into that same thread deletes the failed binding and re-runs routing from scratch — a transient failure never permanently wedges the thread.

### 5. Several askers in one conversation

Each asker gets a separate binding, independently routed agent and session. A
threaded space scopes that binding to the thread; a flat space scopes it to the
conversation, so repeated questions from one person resume their session.
Two simultaneous first questions from different people create different bindings.
A person with no eligible agent receives their own detail-free routing decline.
Another asker's session and permissions are never reused. Replies in group spaces
address the asker, so agents answering different people remain distinguishable.

### 6. Sender attaches a file

1. The employee attaches a file to their Google Chat message, or an email arrives with a MIME attachment part.
2. The pipeline runs exactly as above through the channel-policy gate, then materializes the sender's attachments into ordinary platform files before routing or ingest ever sees the message — see [Inbound file attachments](#inbound-file-attachments) for why that position matters.
3. The message reaches the agent with the files already sitting in its workspace, named in an `Uploaded files:` block ahead of the sender's text — indistinguishable from a web-chat upload.
4. If a file was refused (too large, wrong type, over quota, …), the message still goes through; the transcript gets a line naming which file and why, so anyone reading the conversation later — including an identity owner who never sent the message — can see it was incomplete.
5. If *every* attachment was refused and the sender wrote no text at all, the turn is declined with a plain explanation instead of silently vanishing.
6. The session owner opens the conversation and sees the file rendered exactly as a web upload would be, with a working download link — no different UI, because it *is* the same mechanism.

## Business Rules

### Transport shapes: webhook, polled, authenticated

Since Phase 4 of the channels & identity unification, `ChannelCapabilities`
declares one of three inbound shapes (`ChannelInboundMode`), and every
dispatch on transport shape — the registry, `ServerChannelService`, the
pollers — reads that declaration rather than guessing from which base class
an adapter subclasses:

- **`webhook`** (Google Chat, and the default every pre-existing adapter kept
  byte-for-byte): the outside world pushes an HTTP request to
  `POST /api/v1/channels/{webhook_token}/inbound`. `verify_inbound` is the
  authentication chokepoint — see below.
- **`polled`** (Email): there is no inbound `Request` at all. A scheduler
  pulls the transport on a timer (`poll(channel)`), and authentication for
  the fetched messages happens *inside that method* — it is required to make
  the same "nothing downstream re-checks this" promise `verify_inbound`
  makes for a webhook, and to state **how strong** that promise is for its
  own transport (email's is markedly weaker — see
  [Email Integration](../email_integration/email_integration.md#trust-chain-from-is-spoofable)).
  A polled channel needs no webhook token (`ServerChannel.webhook_token` is
  `NULL` for it) and its admin setup panel shows no URL.
- **`authenticated`** (App MCP, since Phase 5): the caller is already an
  authenticated platform user — a bearer token minted by this server's own
  OAuth flow, bound to one `user_id` — when the pipeline is entered. There is
  no external sender to whitelist and no request to verify: `needs_webhook_token`
  and `needs_outbound_credentials` are both `False`, and the admin form
  renders no webhook, secret, or whitelist field for it. See
  [App MCP as a channel](#app-mcp-as-a-channel).

A transport also declares `needs_outbound_credentials`: `True` (the default)
means the outbound credential lives in `ServerChannel.encrypted_secrets`;
`False` means it lives elsewhere and the adapter **must** override
`has_outbound_credentials()` to say where — the registry refuses to import
otherwise, since the inherited answer would report a working channel of that
type as having no way to reply. Email declares `False`: its credential is
the referenced SMTP `MailServerConfig` row, never anything in
`encrypted_secrets`, and never anywhere near an agent. App MCP also declares
`False`, for the opposite reason: there is no outbound credential at all — the
reply *is* the synchronous response to the caller's own MCP request — so its
adapter's `has_outbound_credentials()` always answers `True` rather than
`False`, because a permanently-uncleared "no credential" admin badge would
train an admin to ignore the same badge on a channel where it means replies
really are failing to deliver.

Adding a channel type is unchanged by the split: one adapter module plus one
registry entry. A poller for a new `polled` transport needs no new scheduler
code either — `ChannelPollService` enumerates polled channel *types* from the
registry, not a hardcoded list.

### App MCP as a channel

As of Phase 5 of the channels & identity unification, [App MCP Server](../app_mcp_server/app_mcp_server.md)
is a **singleton** `ServerChannel` row (`channel_type="app_mcp"`) — the
platform's one `authenticated` transport, alongside Google Chat's `webhook`
and Email's `polled`. What makes it worth its own channel row despite having
no transport of its own to configure:

- **Singleton, enforced twice.** `ServerChannelService.get_or_create_singleton`
  refuses a second row at the application layer, and a partial unique index
  (`uq_server_channel_singleton_type`, migration `867cacb5a827`) enforces the
  same thing at the database layer — the two must never drift apart, since a
  gap in either would let two rows exist with nothing to say which one wins.
  The row is materialized **lazily**, on first admin read or first App MCP
  use, with `enabled=True` and `visibility="public"` — an existing deployment
  keeps working the moment it upgrades. **It also cannot be deleted**, and the
  lazy materialization is the reason rather than any sentiment about the row:
  `ServerChannelService.delete_channel` raises
  `UnsupportedChannelOperationError` (a 422) for any singleton type, because
  the next list or token verification would mint a fresh one *with the default
  values* — so "delete" would read as "remove this" and act as "silently reset
  the kill switch to on". Disabling is the operation the admin wants, and it is
  one switch away on the same row.
- **No config, no secrets, no whitelist.** The admin form renders none of
  these fields for this row — driven off the adapter's declared
  `ChannelCapabilities`, never off a `channel_type == "app_mcp"` conditional
  in the component. Submitting any non-empty `config` is rejected outright by
  the adapter: a value nothing reads is worse than a refusal, because it looks
  configured.
- **What the admin gains that App MCP never had before this phase:** a
  server-wide kill switch (`enabled`), `visibility` (`public` or `restricted`
  + a grant allowlist), and a default agent scope — resolved by the exact same
  `ChannelPolicyService.resolve` every other channel goes through. There is no
  App MCP-specific policy engine.
- **Availability is checked at token use, not at token issue.**
  `AppMCPTokenVerifier` resolves `ChannelPolicyService.resolve(...).is_available`
  on every MCP request, after token validity passes, and caches the answer per
  user id for `settings.APP_MCP_AVAILABILITY_CACHE_TTL_SECONDS` (**default 45
  seconds**) — **so an admin revoke, a withdrawn grant, or the user's own
  toggle takes up to 45 seconds to actually bite.** The cache fails closed: a
  lookup that raises denies the caller and is never cached in either
  direction, so a transient database blip costs one denial, never a TTL-long
  one. `app_mcp_token` rows themselves are never revoked by any of this —
  the token stays valid; only the channel's willingness to honour it changes.
- **Routing runs on the same candidate providers as every other channel.**
  `AppMCPRoutingService.route_message` composes `ChannelCandidateProvider`
  (the caller's own agents, narrowed to the resolved agent scope) with
  `IdentityCandidateProvider` (always called with the resolved policy; it
  returns `[]` when the caller's `allow_identity_routing` is off) —
  the identical composition, in the identical order, Pass 1 uses below. A
  test asserts the two surfaces produce identical candidate lists for the
  same user, which is the property this whole refactor exists to guarantee.
  **Not shared:** Pass 2 (auto-install catalog) and pinning. App MCP routing
  is two steps — classify, or return nothing — with no catalog fallback and
  no `channel_user_setting.pinned_agent_id` honoured; `allow_auto_install` on
  the App MCP channel row is therefore inert as of this phase.
- **`ChannelIngestionService.assert_access`'s `mcp_caller` arm was tightened
  in the same phase.** It used to trust that the (now-deleted) App MCP routing
  layer had verified the caller has a route to the agent, checking nothing
  else. It now requires the agent be owned by the caller, **or** a
  re-verified identity grant (`IdentityService.verify_identity_access`, the
  same six conditions `channel_caller` uses) — see
  [App MCP Server — Access Control](../app_mcp_server/app_mcp_server.md#access-control-on-the-underlying-session).

### Trust chain and fail-closed defenses

The inbound webhook is **platform-unauthenticated by design** — anyone on the internet can `POST` to it. What actually stands between the open internet and creating an agent session, in the order it is checked:

1. **Rate limiting and a body-size cap** run before anything else is even parsed.
2. **Webhook-token resolution** — an unknown token *and* a disabled channel both answer with an identical, detail-free 404. Disabling a channel must not become an oracle that tells a prober "this token used to exist."
3. **Adapter verification is the single authentication chokepoint and runs before anything else touches the payload.** For Google Chat this means checking a bearer JWT against Google's public keys (issuer, audience, signature) — nothing downstream re-checks it, and the whole request is rejected (403, no detail) if it fails. A **polled** channel has no request to run this check against at all — a `POST` to the webhook route for a polled channel's token is refused outright (`ChannelTransportMisuseError`, a `ChannelVerificationError` subclass, so it gets the identical detail-free 403) rather than silently accepted; its authentication instead happens inside `poll()`, on the timer, before a fetched message ever reaches this pipeline. See [Transport shapes](#transport-shapes-webhook-polled-authenticated).
4. **The email whitelist fails closed.** A null or empty whitelist denies *everyone* — an unconfigured channel is a channel nobody can use, not an open one. `*` is the only pattern that allows all verified senders. The whitelist is a comma-separated list matched by any-token-matches semantics, so `"*, ops@corp.com"` is still a blanket allow, not a scoped list with one extra address — this is the single easiest thing to misread about the feature, and both the admin help text and the admin UI itself surface it as an explicit warning rather than leaving it implicit.
5. Only after all of the above does a sender's email get resolved to (or used to create) a platform account.
6. **Channel policy — the admin kill switch, the access grant, and the sender's own toggle — is resolved once and gates every path below it, not only a brand-new thread.** A sender whose access has since been revoked is declined on an existing, already-bound thread exactly as a first-time sender would be; see [Availability and per-user settings](#availability-and-per-user-settings).

A sender's email is trusted only because the adapter verified it came from a payload the transport itself signed — the same trust tier the email integration extends to a verified IMAP sender.

### Registration

- **The channel's own email whitelist is the sole registration gate.** The instance [access policy](../server_configuration/access_policy.md) — invite-only mode and the allowed email patterns — is deliberately **not** re-checked: `UserService.create_external_user` registers under the `external` origin, which carries its own admission decision. Same precedent as the email integration's auto-user creation, so the two features can't silently disagree about who's allowed to have an account. (The account still picks up the policy's default role.)
- Auto-registered users are ordinary, passwordless, already-email-confirmed `agent-user` accounts — every downstream limit and gate (agent-count limits, credential isolation, catalog visibility) applies to them exactly as it would to anyone else. If the person later logs in with Google OAuth on the same address, the existing by-email account linking picks the account up naturally.
- An inactive account (`is_active=False`) is treated as a denial, indistinguishable from a whitelist miss.
- Registration only happens when `auto_register_users` is on; otherwise an unknown sender is simply denied.

### Routing

- **A pin is answered before anything else runs.** If the sender has pinned one of their own agents to this channel (see [Availability and per-user settings](#availability-and-per-user-settings)), classification is skipped entirely — no candidates are built, no short-circuit is evaluated, and Pass 2 does not run, even if the pin fails to resolve (the agent was deleted, or changed hands). The decision still gets a full trace row (`match_method="pinned"`); everything below this bullet describes the unpinned path.
- **Pass 1 — the sender's own agents, constructed directly, not filtered down from another surface's set.** The candidate list is built from `Agent.owner_id == user.id` — every agent the sender owns — narrowed to the resolved channel **agent scope**: `"all"` admits every owned agent (unchanged from before this phase), `"list"` admits only the sender's saved selection, `"none"` admits nothing. An agent excluded by scope is recorded as a skip (`SKIP_NOT_IN_CHANNEL_SCOPE`) rather than dropped. Within scope, an agent is an eligible candidate when it has a non-blank router trigger prompt **or** non-empty prompt examples; one with neither is recorded as a different skip (`SKIP_NO_TRIGGER_PROMPT`) — a candidate list showing only the finalists cannot explain the failure that actually bites. Nothing in this half of Pass 1 reads `AppAgentRoute`, `AppAgentRouteAssignment`, or `UserAppAgentRoute` — that whole family is deleted as of Phase 5. (`SKIP_IDENTITY_ROUTE` is kept in the trace vocabulary purely so the admin UI can still render decisions captured before the scope split; it has no live producer.) Pass 1's own candidate-building code — `ChannelCandidateProvider` — is now the same code [App MCP Server](../app_mcp_server/app_mcp_server.md) calls, not merely a parallel implementation, but each channel row (Google Chat, App MCP) resolves its **own** enablement state (`ChannelPolicyService.resolve` against that row) — toggling one channel's agent scope has no effect on another's. Pass 1 also shares `AgentClassifier.classify` with every other routing consumer — see [Auto Routing Tuning](../routing_tuning/routing_tuning.md).
- **Pass 1, identity half — the people the sender may address, appended only on their own opt-in.** When the sender's resolved `allow_identity_routing` is on, `IdentityCandidateProvider` appends one candidate per identity **owner** they can currently reach (never one per binding), each with the namespaced `ref_id` `identity:{owner_id}` so a person can never be looked up as an agent. Owned agents are listed first and identities after — that ordering is for the trace and the prompt to read top-down, and nothing turns on it. When the classifier picks a person, the decision hands off to **identity Stage 2**, which picks one of *that person's* agents; see [Identity Routing](../identity_routing/identity_routing.md). Both of Stage 2's answers are terminal: an agent (routed, with a grant re-verified at ingest) or nothing (an ordinary `no_match` — Pass 2 does **not** run, because auto-installing a catalog bundle is not an answer to "ask HR about my time off"). An identity owner with nothing currently reachable is recorded as a `SKIP_IDENTITY_UNAVAILABLE` skip; an identity the sender could have reached with the switch **off** is deliberately recorded not at all — see [Availability and per-user settings](#availability-and-per-user-settings).
- **Quoting an agent's reply prefers that agent, once the ballot is built and before the single-candidate probe.** When the sender's message quotes an earlier reply this platform's agent wrote — resolved from the channel's own delivery ledger by the quoted message's id, never from anything Google says about who wrote it — and that agent is already one of the sender's own candidates, or a reachable agent of a person on the sender's identity list, routing goes straight to it without asking the classifier (`match_method="quoted_reply"`). This **narrows, never widens**: it only ever picks among candidates the ballot already built under this sender's resolved policy, and for an identity it additionally requires the same reachable-binding check Stage 2 itself would make. A quote that misses — the agent was deleted, changed hands, is out of scope, or the sender has no path to it — leaves no special trace of its own; classification simply runs, with the quote as context (see [Conversation placement and prior context](#conversation-placement-and-prior-context)). `CHANNEL_QUOTE_ROUTING_ENABLED` turns this preference off for the whole server, alongside the classifier context below; the id-based lookup and the ingestion fallback are unaffected by it.
- Every classifier call on this channel — Pass 1, Pass 2, and identity Stage 2 — also receives the quoted message as a separate, fenced, clearly-labelled "context only" section when one exists, so a short reply like "can you?" can be understood against what it replies to. The quote never touches the sender's own message, the ballot, the pin, or an identity grant — see [Conversation placement and prior context](#conversation-placement-and-prior-context) for the trust rule and its limits.
- **A conditional `only_one` short-circuit.** When the whole Pass-1 ballot holds exactly one candidate, Pass 1 routes to it without asking a model — but only when Pass 2 has nothing to offer this sender either (an exhausted or unreachable auto-install catalog, **or Pass 2 barred by policy — see below**). The rule is that a short-circuit is sound only when there is genuinely no alternative to choose between, and Pass 2's candidates are part of that choice space: a newly auto-registered sender owns zero agents, and the moment Pass 2 onboards them they own exactly one — an unconditional short-circuit would make that onboarding message the last one that could ever reach the catalog. So the one-candidate branch probes the catalog for availability (not classification) before deciding: zero or unreachable ⇒ route without a model call; anything available ⇒ classify anyway so "none of mine" stays a reachable answer. Two or more eligible candidates always classify, and a failed catalog probe is treated as "something might be there" rather than "nothing is," so an outage costs an LLM call, never a silently different route. **That sole candidate can be an identity** — a sender who owns no agents and can reach exactly one identity owner is not a rare shape, especially right after auto-registration — in which case the short-circuit hands straight off to identity Stage 2 rather than to an agent. The probe still writes the full trace — the scanned-but-unclassified candidates land under the `pass_2` stage with a `stage.reason` note explaining they were an availability check, not a classification.
- **Pass 2 — the server-wide auto-install list**, tried only when Pass 1 finds nothing **and** this sender's resolved channel policy allows it: `allow_auto_install` is on, the resolved agent scope is `"all"` (not `"list"` or `"none"` — see [Availability and per-user settings](#availability-and-per-user-settings) for why that is a product decision and not `allow_auto_install` read twice), and there is no pin. When Pass 2 is barred by policy the trace records why, rather than showing an empty catalog scan. Candidates are the union of bundles on the list that the sender hasn't already installed, filtered through the same catalog visibility check every other install path uses, and that carry a router trigger prompt to classify against. **Membership on the auto-install list is never an implicit permission grant** — a non-public bundle nobody has shared with the sender simply never becomes a candidate for them, no matter how loudly it "matches."
- A bundle already installed by the sender (including the publisher's own working install) is excluded from Pass 2 — it had its chance to match in Pass 1.
- **Every routing decision is now durably recorded — a deliberate, documented exception to this feature's usual no-message-text-at-rest stance.** The [Auto Routing Tuning](../routing_tuning/routing_tuning.md) feature persists a `routing_decision` row per decision (candidates considered, including rejected ones, and the verdict), and that row includes the sender's own message text, clamped and kept for `ROUTING_TRACE_RETENTION_DAYS` (default 14 days) before automatic purge. Only a superuser can read it. Turning `ROUTING_TRACE_STORE_MESSAGE_TEXT=False` withholds the sender's own words wherever they appear in the trace — not just the message field, but anywhere else in the record that could carry a copy or rewrite of them — while still answering "which agents were even considered" and keeping the trace replayable via an always-present `message_sha256`. This hides, it does not erase: the underlying rows keep their data until `ROUTING_TRACE_RETENTION_DAYS` expires them or an admin clears the traces. See [Channel Debug Monitor tech](channel_debug_monitor_tech.md) and [Auto Routing Tuning tech](../routing_tuning/routing_tuning_tech.md).

### Channel routing guidance: help, no-match, and clarifying questions

The router's classifier (`AgentClassifier.classify_answer`, the shared prompt template every routing consumer renders) answers with a categorical `intent` — `route`, `clarify`, `help`, or `none` — alongside its pick. Every other routing consumer (App MCP Stage 1, identity Stage 2, both via `AgentClassifier.classify`) still only ever acts on the pick and treats `help`/`none` alike as "nothing to route" — see [App MCP Server](../app_mcp_server/app_mcp_server.md#routing-priority) and [Identity Routing](../identity_routing/identity_routing.md#stage-2-routing-priority) for the one accepted behavioural change this brings to those two surfaces: a bare meta question ("what can you do?") no longer gets best-picked, it declines. A help question that also carries a task ("help me write a post") is a task, not help — that is the model's call to make, not a keyword match, and the prompt says so explicitly.

Only the channel router turns `intent` into a reply of its own (`channel_routing_guidance.py`), gated by `CHANNEL_ROUTING_GUIDANCE_ENABLED` (default on):

- **`help`** — the sender asked what the assistant can do. The reply lists their own post-policy ballot: owned agents in scope, plus reachable identities when `allow_identity_routing` is on. An identity entry always carries the fixed description "passes your message on to one of their assistants" and shows the owner's name or, failing that, the email local part only — never the raw address. When that ballot is empty (a freshly auto-registered sender with nothing of their own and identity routing off or empty), the reply falls back to the admitted catalog bundles instead — the same visibility check every install path uses, so a bundle nobody can install is never listed.
- **`none`** — nothing fit. The reply is the same shape as `help`'s (the ballot, or bundles if the ballot is empty), so a genuine miss and "what can you do" read as siblings from the sender's side. The old flat "couldn't find an agent for that" decline (`REPLY_NO_MATCH`) now only appears when there is genuinely nothing to list on either side.
- **Conservative, never a bare shrug.** Pass 1 answering `none` and Pass 2 then failing to produce anything usable — an outage, a non-JSON reply, an empty catalog — settles as `REPLY_NO_MATCH`, not a half-built guidance reply.
- **Never model prose.** The composer (`compose_guidance_reply`) is a pure function over plain ballot data — ids, names, trigger prompts already on the ballot the sender's own resolved policy built — never the sender's message, the model's `reason`, or a rewritten task. Names and descriptions are collapsed to one line, clamped, and have markdown/link/mention characters escaped before they reach the reply. The list is capped at `CHANNEL_ROUTING_GUIDANCE_MAX_LISTED` (default 5) with a trailing "…and N more."
- **The reply settles the status notice** exactly the way `REPLY_NO_MATCH` always has — it is the answer, and it stays.
- **A pin or the `only_one` short-circuit still skip all of this** — no classifier call means no `intent`.
- **Trigger prompts are now something a real person reads.** A `help` or `none` reply shows the sender the trigger prompt of every agent it lists — see [Agent Prompts — Trigger Prompt Scope](../../agents/agent_prompts/agent_prompts.md#trigger-prompt-scope) for the consequence for anyone writing one.

**Clarifying questions.** When `intent` is `clarify`, the router only actually **asks** the sender to choose where the channel can follow the question up — the resolved transport supports a status notice, its outbound credentials are configured, and guidance is on (Google Chat qualifies today; email, and a channel with no outbound credentials configured, route to the classifier's best pick instead, exactly as before this feature).

- One open question per `(channel, scope_key, asker)` — a second asker in the same conversation is unaffected, and asking again replaces the row. Table `channel_routing_clarification`; deliberately not a `ChannelThreadBinding` — a question is not yet a conversation. Holds the two or three options (best pick first) and the sender's original message in the same shape a parked message holds it (files by id, kept `temporary`), and expires after `CHANNEL_ROUTING_CLARIFY_TTL_MINUTES` (default 30) — lazily, on the sender's next message, and swept by the same pending-binding scheduler tick that flushes parked messages.
- **Answering.** A short reply (at most `CLARIFY_SELECTOR_MAX_WORDS`, 4, words after filler) is read as a choice first: an ordinal ("2", "#2", "option 2"), an exact/prefix/unique-substring match on a listed name (3+ characters, at most 2 extra words), or a decline ("no", "no thanks", "no thank you", "nope", "neither", "none", "cancel"), which cancels the question outright (`REPLY_CLARIFY_CANCELLED`). A reply that negates the option it names — `not`, `don't`, `isn't`, `never`, `except`, or `no` before anything but a number — is never read as choosing it (`resolve_choice`'s `_negates`); it falls through to the classifier call below instead, while `no 2` still picks option 2 and a bare `no` / `no thanks` still cancels. A reply that reads like neither a choice nor a decline, but still fits that word budget, gets one extra classifier call over just the two or three options with the original message as quoted context — a pick there routes the **original** message and delivers the reply right after it on the same binding (the reply is dropped and recorded `superseded` if the original itself failed to bind anything); a `none` from that call routes the reply as a fresh request. A reply longer than the word budget is read as a new request outright — the question is dropped with no extra classifier call, and the reply routes normally.
- **The chosen option is re-validated, never trusted from the stored row** — it must still be on the current ballot, or classification runs fresh as if nothing were asked. An agent choice re-loads and re-checks ownership; an identity choice hands off to Stage 2; a bundle choice becomes a parked install. The resulting decision carries `match_method="clarified"`. That fresh classification never earns a second question of its own — `ChannelRoutingService.decide` forces `can_clarify` off for the rest of the decision whenever `chosen_ref_id` is set, since a sender who just answered one question has no reason to expect another.
- **Only one answer wins.** Two replies racing to answer the same question both resolve; the loser is recorded `already_answered` in the debug feed and produces no second routing effect, even when its own classifier call read no option — it is dropped rather than routed as a new request, because the winner is already routing the original on the same scope key and a fresh route beside it would risk a second reply or a binding race. A redelivery of the answer itself is receipted and ignored (the receipt survives the new session's context reset); a redelivery of the *original* message while the question is still open is likewise ignored.
- **An answer carrying attachments is never read as a choice** — files are content for an agent, so it is a new request, and the open question is dropped rather than swallowing them.
- **Flag off, or the transport can't follow up:** none of this runs. A `clarify` intent is treated exactly as `route` — the classifier's best pick is used — and no `channel_routing_clarification` row is ever written.

See [Server Channels — Technical Reference](server_channels_tech.md#channel-routing-guidance-and-clarification) for the module split and schema, and [Auto Routing Tuning](../routing_tuning/routing_tuning.md) for how `intent`, the guidance shape, and the clarified follow-up land on the trace and the reachability verdict.

### Identity routing: whose thread, whose workspace

Since Phase 3 of the channels & identity unification, a channel message can open a session on an agent the **sender does not own**. That makes two ownerships diverge, and each answers a different question:

- **`ChannelThreadBinding.user_id` stays the asker.** A conversation can contain several bindings, one per asker. Each passes their own whitelist, channel policy, agent access and identity-consent checks. A second person is routed independently and cannot write into the first person's session.
- **`session.user_id` becomes the identity owner** — *whose workspace is answering?* The agent is theirs, runs on their credentials and in their space, and the session appears in **their** session list, not the sender's. The sender's `GET /sessions/` does not return it. The owner sees a "Via Identity — {caller}" badge (from `identity_caller_name` in `session_metadata`), because they would otherwise find a conversation they never started containing a stranger's message.

So `ChannelThreadBinding.agent_id` names an agent the binding's own user does not own. That is legitimate only because of the identity grant, and only for as long as the grant keeps verifying.

- **`integration_type` stays `channel_<type>`.** An identity-routed channel session is still a channel session; that is what makes the reply deliverable, since `ChannelOutboundService` resolves the outbound binding by gating on the `channel_` prefix. Stamping such a session `identity_mcp` would route correctly, run correctly, and never deliver a word.
- **Both consents are re-read on every message.** The identity grant is re-verified in full (all six conditions, against the database) on every message — rebuilt from the session row on a resume rather than cached — so an owner who deactivates a binding or an assignment mid-thread is honoured on the next turn. And the *sender's own* `allow_identity_routing` is re-read from that message's single policy resolution, so switching it off (or using "reset to defaults", which drops the row and returns the column to its `false` default) stops the existing identity thread on its next message, not merely the next new one. A consent that could not be withdrawn on the conversation it authorised would be no consent at all.
- **The decline is generic, and the thread is not bricked.** Both refusals produce the same detail-free reply every other failure gets — naming the gate would be an oracle for an external sender. The binding then fails, and a failed binding self-heals: the next message deletes it and re-routes over the sender's **own** agents.
- **Recovery never invents a grant.** If the bound session was deleted, the next message arrives with no grant; on a foreign agent it is refused rather than re-authorised from the binding, because nothing in that call is evidence the identity is still shared.

### Thread binding lifecycle

- A binding starts `pending_install` while an auto-installed environment builds, and messages that arrive in the meantime are parked (up to a cap; beyond it, the newest arrival is refused with an explicit "I've got a lot queued, ask again" reply rather than silently dropped).
- It becomes `active` once the environment reaches `running` and any parked messages have been delivered in order.
- `failed` is not a dead end: the **next** inbound message on that thread deletes the failed binding and re-routes from scratch, so a one-off build failure never wedges a thread permanently.
- **Each asker has their own session within a conversation.** The binding key includes the asker, so a second person is independently routed. `/stop` can interrupt only the invoking asker's stream. The ingest boundary still enforces `user.id == binding.user_id`.
- Uninstalling the bound agent cascades away the binding (next message re-routes, and the reinstall picks the same App Data back up); deleting the bound session only clears the pointer (next message opens a fresh session on the same agent).

### Two accepted divergences from the original plan

- **A `critical_state` environment does not fail a binding.** `critical_state` means the container is up and running, but a post-start provisioning step (a package install, a credential sync) failed — sessions, chat, and terminals keep working. Since the environment would actually have answered the sender, only a genuine `status == "error"` (or `deprecated`) fails a binding; a degraded-but-running environment just keeps waiting like any other in-progress build.
- **The Google JWKS verification hardening was fixed where the keys are fetched, not where they're used**, so both this feature and the two pre-existing Google OAuth login paths get the fix for free with identical external behavior. A JWKS fetch failure is treated as "cannot verify right now" (denied, but logged and distinguishable from a forged signature) rather than misreported as an invalid token.

### Inbound file attachments

A person talking to an agent through a channel can attach files, and the file reaches the agent's workspace by the *same* mechanism a web-chat upload uses: it becomes an ordinary `FileUpload` row, `file_ids` ride beside `text` through the whole pipeline, and `MessageBubble` renders it with no frontend change at all. Both live transports carry them: Google Chat (`message.attachment[]`) and email (MIME attachment parts). A transport declares this ability (`ChannelCapabilities.supports_inbound_attachments`); the pipeline ignores anything a transport hasn't declared.

- **There is deliberately no admin switch for this.** Wherever a transport carries attachments, the platform accepts them — an admin does not additionally opt a channel into files. Every hazard a switch would exist to close is already closed by something narrower: the MIME allowlist bounds *what* can arrive, the per-file/per-message/aggregate caps bound *how much*, the sender's own storage quota bounds *how much in total*, and the whitelist, channel policy and visibility grants already bound *who can send anything at all* on this channel. A fifth admin-owned policy field, with its own inherit rule and `*_inherited` provenance flag, was considered and rejected for a capability nobody has asked to turn off — reversing that decision later (adding the switch) costs one migration and one `if`; shipping it now and finding it unused costs reasoning about every deployment that already set it. If this is ever revisited, the switch belongs on the channel (an operator decision — "may bytes from an external surface enter this deployment"), never on a sender's own per-channel settings, and never on the value that crosses into the routing layer, which has no business knowing about attachments.
- **Materialization happens after every security gate that admits the sender, and before anything routes.** In pipeline order: rate limit and body-size cap, then adapter verification (a Google JWT, or email's own poll-time authentication), then redelivery dedup, then the whitelist, then user resolution, then channel policy (the kill switch, the grant, the sender's own toggle) — only *then* does the platform fetch or store a single byte. Nothing below that point re-authenticates, and this step never widens what an earlier one decided: by the time it runs there is a resolved sender to own the file and a quota to charge, and a revoked or unlisted sender never reaches it at all. Two architecture tests pin this ordering and the caller set for the one deliberate ownership widening below, so a future refactor cannot quietly move either.
- **No attachment failure can fail the message.** A file that is too large, the wrong type, over the sender's quota, or one Google Chat simply couldn't fetch is a per-file skip, never a dropped conversation turn — the rest of the message (and any other attachment) still reaches the agent. The skip is named — filename plus a plain-language reason — in the **stored** message transcript, not only in agent-bound content, so anyone reading the conversation afterwards (including an identity owner who never sent the message) can see it was incomplete. If the *entire* message was attachments and every one was refused, the sender gets an explicit decline rather than silence, since silence there is indistinguishable from the platform being broken.
- **Ownership is the sender, not the session owner — the feature's one deliberate widening of an existing check.** A materialized file's owner is always the resolved sender's platform account. On an ordinary channel thread that's also the session owner, but on an **identity-routed** thread (see [Identity routing](#identity-routing-whose-thread-whose-workspace)) the session lives in the *identity owner's* workspace while the sender is someone else — owning the file any other way would either charge a stranger's upload against the identity owner's storage quota or require a mutable owner column on a row the sender can already download; both were rejected. The session's file-attach step is told who the actual uploader is (`uploader_user_id`), separately from whose session it is, and that value is never request data — its only non-`None` caller is the channel pipeline, passing the id the session-ingestion step has already *enforced* matches the message's own sender. Download still works for the identity owner without any special-casing: `FileService.check_download_permission`'s existing "owns a session containing this file" arm already covers them.
- **Limits, and why they're set where they are:** a 25MB per-file cap (deliberately below the 100MB web-upload cap — these arrive unattended from outside the platform, and 25MB is also where most mail servers give up), a 10-attachment-per-message cap, a 50MB aggregate cap per message, the sender's own platform storage quota, and the same MIME allowlist every upload path uses. That allowlist gained `message/rfc822` (a forwarded email, see below) to support this feature — since the setting is shared by every upload path (web UI, agent `<cinna_attach>`, A2A inbound), this widening is deployment-wide, not scoped to channels.
- **Google Chat specifics:** the fetch URL is always the hardcoded Chat media host (`https://chat.googleapis.com/v1/media/…`) plus the event's own `resourceName`, never a URL built from anything else; the `resourceName`'s shape is validated (no `..`, no scheme, no authority) *before* any request is made, so a malformed handle costs nothing. Every hop goes through the platform's egress/SSRF guard, must be `https` (a plain scheme check the guard alone would not make, since the guard's allowed-scheme list also permits `http`), and a redirect chain — Chat media routes to a signed URL on a different Google host — **retains** the channel's bearer token only while a hop stays on the exact same origin, and **strips** it the first time the chain leaves that origin; once stripped it never comes back, even if a later hop happens to land back on the original host (a one-way latch, not a per-hop re-check). A Google Drive attachment is never fetched at all — the platform has no Drive credential and no user consent to act on one — and the sender is told to attach the file directly instead.
- **Email specifics:** the attachment bytes kept are the ones the MIME parser already decoded — nothing is parsed a second time. A part whose `Content-ID` is referenced by the message's HTML body via `cid:` is treated as inline regardless of its stated disposition, which is what keeps a company email signature's logo out of every agent's workspace — the accepted, documented trade-off is that a genuinely pasted screenshot that also carries a `Content-ID` (Outlook/Apple Mail sometimes do this) is dropped the same way. A forwarded message's own inner attachments are delivered **loose**, exactly as any other attachment — "forward me this invoice" was never the problem this feature needed to solve; the forwarded `.eml` container itself is only materialized as a fallback file when the forward has *no* deliverable inner part at all. One poll tick's total attachment bytes are capped, so a mailbox backlog of large mail cannot exhaust memory — attachments beyond the per-tick budget are skipped with a reason that clears itself on the next tick, and the message they belonged to still arrives.
- **The sender still gets told, on both transports, when the whole message was rejected.** A Chat sender sees it in the synchronous webhook response; an email sender — who has no progress surface at all — gets an actual outbound email with the decline.
- **No database migration, and no OpenAPI client regeneration.** Every persisted fact rides columns that already exist (a provenance block in `file_uploads.file_metadata`, a new key in the JSON-typed parked-message payload), and no request/response model changed shape. Both absences are deliberate: if either later turns out to be needed, something about the design has drifted from what shipped, and that is worth stopping on rather than quietly adding either step back.

See [Server Channels — Technical Reference](server_channels_tech.md#inbound-file-attachments) for the transport contract, the materialization service, and the exact skip-reason vocabulary; see [File Sending & UI](../chat_interface/file_sending_and_ui.md) and [Agent Message Attachments](../../agents/agent_file_management/agent_message_attachments.md) for the terminus this feature reuses.

### Admin surface rules

- Every admin route is superuser-only — there is no partial, role-based access to channel administration, because a channel holds an outbound credential and decides who can reach agents at all.
- The outbound secret is write-only: it is never echoed back by any read endpoint, and editing any other field of a channel leaves a previously-stored secret untouched.
- Regenerating the webhook token is a deliberate, confirmed action — it immediately invalidates the URL pasted into the external chat app's configuration.

## Availability and per-user settings

Every channel carries four admin-owned defaults — `visibility`, `default_enabled_for_users`, `default_agent_scope`, `allow_auto_install` — and every platform user may override some of them for themselves from Settings → Channels. What a given sender actually gets to do is the *resolution* of those two layers, computed fresh for every message by `ChannelPolicyService` (see [tech](server_channels_tech.md)) and never re-derived anywhere else — not the router, not the API projection the settings UI reads, and not the frontend itself. Two implementations of the inherit rules do not stay equal; they drift into a UI that shows a channel as on while the router treats it as off, which is undiagnosable from either side.

> **Absence of a `channel_user_setting` row means "the channel default applies."** Rows are created lazily, on the user's first edit, and nowhere else.

This is the single most important thing in this phase, and the thing a future reader is most likely to break by "fixing" it. It would be natural to materialize a settings row for every user the moment a channel is configured, or the moment a new account signs up — and it would be wrong for two populations this feature exists to serve, and that will **never** have a row of their own:

- **users the channel auto-registers** — a Google Chat sender who has never opened the platform's UI has no session in which a row could be created;
- **every user created after the channel was configured** — nothing retroactively backfills a row for them either.

A design that requires the row to exist, or that reads a missing row as "off", silently switches the channel off for exactly the people auto-install exists to onboard.

### Why NULL, not a stored boolean

`is_enabled` and `agent_scope` are nullable, with no server default — not `bool NOT NULL DEFAULT true`. The distinction matters because of what happens when an admin later changes their mind. If a user who never expressed an opinion had `is_enabled=true` materialized into their row as a convenience, an admin who later flips `default_enabled_for_users` to `false` would switch the channel off for everyone **except** the people who happen to have a row — the opposite of what "default" is supposed to mean, and invisible in the UI, because a stored `true` looks exactly like a deliberate user choice. `NULL` follows the admin default wherever it goes; a stored value freezes the user against it. Only an explicit user action — saving a change in Settings → Channels — ever writes a non-NULL value.

### Visibility and grants

A channel's `visibility` is `"public"` (every platform user may use it) or `"restricted"` (only users an admin has explicitly granted, from the channel's admin allowlist). A restricted channel with no grant rows is not "nobody's decided yet" — it genuinely admits no one until an admin adds them. Grants are consulted only when visibility is restricted; a public channel is never asked about them at all, so the absence of grant rows means something different on a public channel (the question was never asked) than on a restricted one (the answer is no).

Being granted access is not the same as being switched on: a granted user still resolves their own enablement, below, against the channel default. Both must hold for the channel to be usable by that person.

### Default enablement and the per-user toggle

`default_enabled_for_users` decides whether a user with no settings row starts on or off. A user who opens Settings → Channels and flips the switch writes an explicit `is_enabled` that stops following the admin default — until they use "reset to defaults," the only way back to pure inheritance once a value has been written.

### Agent scope

`default_agent_scope`, and the per-user `agent_scope` that can override it, decide which of a user's own agents are routing candidates on this channel: `"all"` (every owned agent — today's behaviour, and what an existing channel keeps unchanged by this phase), `"list"` (only the agents the user has explicitly added), or `"none"` (nothing routes until the user opts agents in). An agent excluded by scope is never silently dropped from a trace — it is recorded as a skip (`SKIP_NOT_IN_CHANNEL_SCOPE`), because a trace that shows only the finalists cannot answer the question a confused user actually asks: "I own three agents — why did none of them answer?"

### Pinning an agent

A user may pin one of their own agents to a channel. A pin answers the routing question outright: classification is skipped entirely for that user on that channel, and the pinned agent is used directly, with its own trace entry (`match_method="pinned"`) so a pinned decision is never invisible the way a skipped trace would be. Ownership is checked both when the pin is saved and again every time it is resolved, because a foreign key only guarantees the pinned agent still exists, never that this user still owns it — an agent that changed hands un-pins rather than silently routing a stranger's message into its new owner's workspace.

### Identity routing (the one setting that is not about your own agents)

Every other per-user field on this card narrows or widens which of the sender's **own** agents can answer. `allow_identity_routing` is different in kind: it lets a message reach an agent belonging to *somebody else*, in a session that lives in that person's workspace and that they can read.

The Settings → Channels expander carries it as a master switch plus, below it, the list of people who have shared an identity with this user. Three properties are decided, not incidental:

- **Off by default, and no inheritance path back.** Every other field renders an honest "following the admin default (on)" caption; this one deliberately has no such caption, because there is no channel default to follow. An administrator cannot consent on someone's behalf to their conversations being readable by a third person.
- **The switch copy states the consequence, unconditionally and not in a tooltip** — the message and the whole conversation then live in that person's workspace, and switching the setting off later stops future messages without taking back one already sent. This was always true of Identity Routing; a chat app makes it far more visible.
- **One identity toggle, not two.** The per-person switches under the master switch are the existing person-level `IdentityBindingAssignment.is_enabled` (read and written through `/users/me/identity-contacts/`), the same toggle Identity Routing uses — deliberately reused rather than duplicated per channel. A per-channel identity allowlist would be a second source of truth for "may I address this person", and the two would drift. The card says so out loud, since turning someone off here also stops the user addressing them from an MCP client.

The list distinguishes "nobody has shared with you" from "the request failed" — a failed fetch must never render as a claim about other people's sharing decisions — and warns when the master switch is on while every person is off, an otherwise silent "on but inert" state.

### Auto-install permission

`allow_auto_install` decides whether Pass 2 — auto-installing a bundle from the server-wide catalog for a sender who matched nothing they already own — may run at all for this channel. It makes explicit something Google Chat did implicitly before this phase (Pass 2 always ran); the default is `True` so an existing channel's behaviour is unchanged by the migration that adds it.

### Decisions worth stating explicitly

These are decided product semantics, not incidental implementation choices — a future change to any of them should be treated as a deliberate re-decision, not a bug fix.

- **`allow_identity_routing` never inherits.** Unlike every other per-user field on the settings row, it is `NOT NULL DEFAULT false` and has no channel-level default at all — an admin default must not be able to turn on something that routes a message into another person's workspace. That consent belongs only to the person whose message it is; nothing above them can supply it on their behalf. It is read on every message (see [Identity routing](#identity-routing-whose-thread-whose-workspace) and the section below), and it is the **sender's** consent, resolved from the sender's own row — "I accept that a message I send on this channel may be routed into somebody else's workspace, where they can read it." It is emphatically not the receiver's gate; the receiver's controls are `IdentityAgentBinding.is_active` and `IdentityBindingAssignment.is_active`.
  - **What the switch does and does not close.** It governs identity routing on **channels and App MCP** — the two surfaces that resolve a `ResolvedChannelPolicy` and compose `IdentityCandidateProvider`. It does **not** govern **External A2A** identity access: `POST /external/agents/{id}/message` with `target_type="identity"` is authorized by its own mechanism — `ExternalAccessPolicy.require_identity_access(db, user, owner_id)`, which requires at least one active `IdentityAgentBinding` with an active assignment for the caller — and never reads `allow_identity_routing`. So a caller with the channel switch off can still reach an identity over External A2A if the owner has bound them. This is the current design as built, stated here so nobody infers a coverage it does not have; whether A2A should also consult the switch is an open product question tracked separately, not a defect being fixed in this doc.
- **Changing `allow_identity_routing` is audited; changing its neighbours is not.** A transition (and only a transition — a save that leaves the value where it was writes nothing) records a `SERVER_CHANNEL_IDENTITY_ROUTING_CHANGED` `SecurityEvent` at severity `medium`, carrying the channel and the new value and never any message text. `is_enabled`, `agent_scope`, `pinned_agent_id` and the agent list only widen or narrow what the sender reaches among their *own* agents, and cost them nothing they did not already have; this one changes whose workspace a message can end up in, and the settings row holds only the current value, so "when did this become true, and who made it so" cannot be reconstructed from it afterwards. The audit is best-effort — it never fails the request whose change already landed.
- **A revoked sender is declined on existing threads too, not only new ones.** An admin disabling the channel, withdrawing a grant, or the user's own switch all stop an already-bound conversation the next time a message arrives on it — not just the next brand-new thread. `ServerChannel.enabled` is documented as an absolute kill switch, and it would not be one if a thread that opened before it flipped kept quietly answering afterward.
- **The decline is deliberately indistinguishable from a whitelist miss.** Whether a sender is turned away because they were never whitelisted, because a restricted channel never granted them, because an admin disabled the channel, or because the sender switched it off for themselves, they see the same reply and the same status. Telling these apart from the outside would let anyone probe a server's channel configuration one message at a time — "you're not whitelisted" says nothing about the server, but "you're not granted this channel" confirms the channel exists and that access control is the reason it was refused. A superuser can still see exactly which term of the conjunction failed, in the admin debug feed; the sender never can.
- **Pass 2 does not run unless the resolved agent scope is `"all"`.** This is not `allow_auto_install` read a second time — it is a separate, deliberate bar. A sender who has restricted their channel to a specific list of agents, or to none, has said "nothing routes here but these"; installing a bundle whose agent is, by construction, out of scope would create a real side effect — an install, an environment build — on a path that is guaranteed to dead-end, because the newly installed agent can never become a routing candidate under a scope that excludes it. The restriction is read as the instruction it is, rather than performed around on the theory that it might become useful once the sender manually widens their own list.
- **A pinned channel never auto-installs**, and that holds even when the pin fails to resolve — the pinned agent was deleted, or changed hands. The sender's instruction ("everything I send here goes to this one agent") stands whether or not the platform can currently honour it; installing a catalog bundle to route around a dead pin would be the router overruling the person it is routing for.

## Architecture Overview

```
Google Chat ──webhook──▶ POST /api/v1/channels/{webhook_token}/inbound
                              │ 1. rate limit + body-size cap
                              │ 2. resolve channel (404: unknown OR disabled)
                              │ 3. adapter.verify_inbound — Google JWT, fails closed (403)
                              │ 4. redelivery dedup
                              │ 5. whitelist check — fails closed
                              │ 6. resolve / auto-register user
                              │ 7. channel policy — kill switch AND grant AND user toggle;
                              │    declined identically to a whitelist miss, on existing
                              │    threads too, not only new ones
                              ▼
                    binding lookup (channel, thread)
                    ── /stop ──────▶ control command: interrupt this thread's stream
                                     (recognised only on an existing binding, only for
                                      its owner; never reaches the agent)
                    ── active ─────▶ continue thread (background) ─▶ ChannelIngestionService
                    ── pending ────▶ park message, "still setting up" reply
                    ── failed ─────▶ delete binding, fall through to routing
                    ── missing ────▶ webhook acks immediately; routing runs as a background task:
                                        Pass 1: sender's own agents (owned-agent candidates: trigger prompt or examples)
                                              + identity candidates (one per person), ONLY if allow_identity_routing
                                          → a person wins? identity Stage 2 picks one of THEIR agents
                                             → session in the OWNER's space, binding stays the SENDER's,
                                               integration_type still channel_<type>; Pass 2 does not run
                                        Pass 2: server auto-install list (AI classification, catalog-gated)
                                          → install bundle, binding(pending_install), park message

channel_pending_scheduler (every 45s, TESTING-gated)
                              │ env running        → deliver parked messages, binding → active
                              │ env error/deprecated → binding → failed, notify sender
                              │ env critical_state  → NOT a failure — still waiting
                              │ still building, too long → binding → failed (bounded wait)

Assistant text (while streaming) ─▶ ChannelStreamRelay ─▶ status notice rewritten in place
                                     (debounced; sealed into a standing message near the size cap)
Agent reply (STREAM_COMPLETED) ──▶ ChannelOutboundService ──▶ binding lookup by session_id ──▶ adapter.send_message
                                     (with a relay: only the tail the reader has not seen)
Agent error (STREAM_ERROR)     ──▶ same path, generic failure notice (under the partial answer)
Agent stopped (STREAM_INTERRUPTED) ▶ same path, partial answer + "⏹️ Stopped."
```

This diagram is the **webhook** path (Google Chat). A **polled** channel
(Email) has no webhook and no `POST` at all: `channel_poll_scheduler` calls
`ChannelPollService.poll_enabled_channels` on a timer, which calls
`adapter.poll(channel)` per enabled polled channel and feeds each returned
message into `ChannelInboundService.process_inbound` — the identical
post-verification entry point step 4 onward reaches after `verify_inbound`
succeeds above. Everything from "binding lookup" downward is unchanged
between the two transports. See
[Email Sessions — Architecture Overview](../email_integration/email_sessions.md#architecture-overview)
for the polled version of this diagram.

## Integration Points

- [Agent Sessions / Channel Ingestion](../agent_sessions/channel_ingestion.md) — Server Channels is a caller of the canonical inbound pipeline, adding a `channel_caller` `SessionSender` kind that behaves like `task_executor`: the session is owned by the sender's own resolved user, never the agent's publisher. **One exception, since Phase 3 of the channels & identity unification:** an identity-routed message opens the session in the *identity owner's* space, permitted solely by a `ChannelAccessPolicy.identity_grant` whose six conditions `ChannelIngestionService.assert_access` re-reads from the database on every message. The sender kind does not change — it names the *transport*, and the transport is still a channel.
- [Identity Routing](../identity_routing/identity_routing.md) — identity is a routing-layer concept, and Server Channels is its second consumer after App MCP. `IdentityCandidateProvider` supplies the person candidates; `IdentityRoutingService` is Stage 2, called from inside `ChannelRoutingService.decide`. The person-level contact toggle is shared with App MCP; the per-channel `allow_identity_routing` opt-in is the channel's own and never inherits.
- [App MCP Server](../app_mcp_server/app_mcp_server.md) — as of Phase 5, App MCP **is** a `ServerChannel` row (`channel_type="app_mcp"`, the platform's `authenticated` transport) and shares this feature's admin model, `ChannelPolicyService`, `ChannelCandidateProvider`, and `AgentClassifier.classify` outright — not a parallel implementation reaching the same conclusions, but the same code, called with a different channel row. Each channel row still resolves its **own** enablement state, so toggling Google Chat's agent scope has no effect on App MCP's, and vice versa. A freshly auto-installed agent is immediately reachable on both surfaces for the same reason: bundle install auto-populates `Agent.router_trigger_prompt` from the revision snapshot, and both `ChannelCandidateProvider` callers read that field directly.
- [Agent Bundles & Installs](../../agents/agent_bundles/agent_bundles.md) — Pass-2 auto-install uses the same idempotent `InstallService.install_bundle` entry point every other programmatic install uses, and is gated by `CatalogService.user_can_install` visibility.
- [Email Integration](../email_integration/email_integration.md) — since Phase 4 of the channels & identity unification, email **is** a Server Channels transport (`channel_type="email"`, a `PolledChannelTransport`), not a separate pipeline that merely mirrors this one's precedents. The email-specific behaviour — the `From:`-header trust tier, recipient validation on a shared mailbox, the durable `OutgoingEmailQueue` outbound path, the poll scheduler — is documented there; whitelisting, auto-registration (`UserService.create_external_user`, shared by both transports), two-pass routing, and thread bindings are the shared machinery documented here.
- [Mail Servers](../email_integration/mail_servers.md) — the admin-owned IMAP/SMTP connections an email channel references by id in its `config`, the way a Google Chat channel references its own service account.
- [Google OAuth](../auth/google_oauth.md) — the Google Chat adapter's JWT verification reuses the same generalized, cached JWKS verifier the Google OAuth login path uses, pointed at a different issuer and key set.
- [Server Configuration](../server_configuration/disclaimer.md) — Channels is a new tab on the same `/admin/server-configuration` admin page as the Disclaimer feature, following the same superuser-guard and HashTabs conventions.
- [Realtime Events](../realtime_events/event_bus_system.md) — outbound delivery subscribes to `STREAM_COMPLETED` / `STREAM_ERROR` the same way the email integration's sending service does, plus `STREAM_INTERRUPTED`, which is emitted *instead of* completion when a turn is stopped and is what gives `/stop` its visible acknowledgement. The streaming draft itself does not ride the bus at all — it tees off the session's own stream handler, one process and one task lifetime away from the turn it narrates; see [tech](server_channels_tech.md#streaming-status-notice-updates-and-stop).
- [AI Functions](../../development/backend/ai_functions_development.md) — Pass-2 classification is a second caller of the same `AgentClassifier.classify` (`backend/app/services/routing/agent_classifier.py`) the App MCP router calls — the classifier every routing consumer shares as of [Auto Routing Tuning](../routing_tuning/routing_tuning.md)'s Phase 5. `AIFunctionsService.route_to_agent` is a thin adapter kept for callers outside routing, not the path either pass calls today.
- [File Sending & UI](../chat_interface/file_sending_and_ui.md) — the terminus for a channel attachment. It becomes an ordinary `MessageFile` with `source="user_upload"`, so it renders with `FileBadge`s and a working download exactly like a web-chat upload, with no frontend change made for this feature.
- [Agent File Management](../../agents/agent_file_management/agent_file_management.md) — channel attachments reuse `FileStorageService.store_file` and the same on-disk layout, quota accounting and garbage collection every other upload uses; nothing about GC or storage quota changes for this feature.
- [Agent Message Attachments](../../agents/agent_file_management/agent_message_attachments.md) — the closest existing precedent (an agent's own `<cinna_attach>` materialization), and this feature's shared validator (size/MIME/quota policy, `services/files/attachment_limits.py`) is extracted from it. Deliberately a sibling rather than a reuse of the whole service: that one reads an agent's own workspace through an env adapter and writes a different provenance; folding both directions into one function would make both harder to read.
- [Auto Routing Tuning](../routing_tuning/routing_tuning.md) — Server Channels produces the `server_channel` and `email` routing traces: `ChannelInboundService` is the sole real-path caller of `ChannelRoutingService.decide()`, and it owns the one transport→origin map that decides which value a channel decision carries (`google_chat` → `server_channel`, `email` → `email` as of Phase 6 of the channels & identity unification, an unmapped transport falling back to `server_channel` rather than failing a delivery). App MCP is the third `ServerChannel` and writes its own traces (`origin="app_mcp"`) from `AppMCPRoutingService`, not through this pipeline. The live [Channel Debug Monitor](channel_debug_monitor.md) feed's `detail.trace_id` points at the durable `routing_decision` row that feature writes.

## Known Limitations

- **The admin UI has not been visually verified in a browser.** It passed TypeScript, lint, and build checks, but no interactive/visual QA pass was available during development — treat the first real admin session as the first real look at it.
- **Outbound delivery is best-effort for webhook transports (Google Chat)**: three immediate retries inside the adapter, then the failure is recorded on the binding and logged. There is no persistent outbound queue for this transport — a sender whose reply was lost can only ask again. **Email is the exception**: since Phase 4, its outbound goes through the existing, durable `OutgoingEmailQueue` (retried by the pre-existing sending scheduler) rather than through this best-effort path — see [Email Sessions](../email_integration/email_sessions.md).
- **The pending-binding scheduler assumes a single backend process.** There is no leader election; a multi-worker deployment would need the same advisory-lock leader pattern (and the same connection-pool caveat) used by the model-discovery scheduler, or parked messages could be delivered more than once. The email channel poll scheduler (`channel_poll_scheduler`, added in Phase 4) makes the identical single-process assumption, for the identical reason — see [Email Integration](../email_integration/email_integration.md#single-process-poller-known-limitation). Neither should be "fixed" by copying the model-discovery scheduler's advisory-lock leader pattern: it has a known connection leak on pooled connections.
- **Deferred (known, intentionally not fixed here):** rejection/verification-failure audit events are attributed to the channel's creator (`ServerChannel.created_by`); if that superuser account is later deleted, the foreign key nulls out and denial/verification-failure auditing for that channel silently stops being written as `SecurityEvent` rows (it still reaches the application log).
- **~~Identity routing is not reachable from `POST /admin/routing/simulate`.~~ Closed in Phase 6.** `RoutingSimulateRequest` now carries an optional `channel_id`; naming one resolves that channel's real policy for the target user instead of `ResolvedChannelPolicy.for_no_channel()`, whose `allow_identity_routing` is `False` — permissive on everything else, deliberately not on this, because the absence of a channel is not a person's consent. So a hand-typed simulate can now put an identity candidate on the ballot, and a run naming no channel still cannot, by design. A `channel_id` that names no channel is a 404, refused before the run spends an LLM call.
- **The inbound-attachments debug-feed wire format is a contract with no test on the consumer side.** `_attachment_detail` (backend) produces a flattened `"name (code); name (code)"` string capped at 500 characters, and the admin panel's `parseSkips` (frontend) reads it back apart, including a mid-entry truncation. The producer side is pinned by a backend unit test. The consumer's tolerance of the truncated shape is verified by reading the code only, and stays that way until this repo has a frontend test harness — there is none today: no vitest, no jest, no `.test.ts` file anywhere in `frontend/`.
- **Manual validation still owed, none of it provable from the automated tests:** a real Google Chat attachment end-to-end (the media download and the cross-host redirect behaviour are the one piece no fixture proves), a real mailbox with a real Outlook/Gmail signature confirming the logo doesn't land in the workspace, and webhook ack latency at the maximum attachment count — with moving the materialization step into the same background task routing already runs in as the documented escalation if the numbers demand it (see [tech](server_channels_tech.md#inbound-file-attachments)).
- **Whether a `<users/…>` mention pings under Markdown is unverified (manual check V7).** Google documents `<chat-user data-user="users/{id}">` as the Markdown form and says nothing on `<users/{id}>`. The platform uses the documented form for the asker; the owed check is a real group space where the asker is pinged.
- **The agent may ping anyone in the space.** Agent-written mentions are not neutralised in either mode, by decision.
- **The follow-up file message is not in the delivery ledger.** It is not a turn delivery, so it is invisible to quote-reply preference lookups and to anything reading `channel_turn_delivery`.
- **File button labels are visible to the whole space.** A file name is shown to every reader of a group thread, although only people allowed to see the file can open it. A file name containing a backtick has it replaced by `'` in the ``Attached:`` text.
- **Underline is stripped in Markdown mode** (text kept): Google lists it as unsupported in the Markdown column.
- **Google Chat's write quota is per *space*, not per thread**, and a streaming draft spends it. Roughly 60 writes a minute are shared by every thread in a group space, so several busy conversations in one room draw on one budget — which is why the debounce default is a conservative three seconds rather than the fastest thing the reader would enjoy. Lowering it is a real setting, with a real cost paid by the other threads in the room.
- **A `/stop` behind multiple backend workers can report "nothing running" when something is.** Which streams are live is process-local state, so a `/stop` that lands on a worker other than the one running the stream finds nothing to interrupt and says so, while the turn continues. This rides the same single-process assumption the pending-binding and poll schedulers already document above rather than adding a new one.
- **A `/stop` can also arrive too early.** A stop sent in the seconds between the previous message being accepted and its stream actually starting is answered with "there's nothing running right now", and the agent then answers the earlier message anyway. There is nothing yet registered to interrupt, and the pipeline deliberately does not park the command to try again later.
- **A stopped turn can acknowledge itself twice.** The interruption is signalled once per batch of model work, so a turn whose second batch is also interrupted settles the stopped marker twice. Left alone deliberately: the duplicate is one short line, and suppressing it would mean carrying per-turn state in the one handler whose whole virtue is having none.
- **An agent that writes about the platform's own control tags can freeze its live draft.** If an unclosed tag *opening* — the kind an agent produces when it explains the tag rather than emits one — is left near the top of a draft, no seal below it can be taken safely, so the turn stops sealing: the draft stops growing visibly near the message cap and the rest of the answer arrives at the end, in full, through the ordinary delivery path (which splits properly). Nothing is lost; the live narration stalls. Fixing it would mean deciding a tag is not a tag after all, which is a worse trade than a rare stalled draft on a turn that still answers completely.
- **On the stopped and failed endings only, a trailing tag mention can be truncated.** Text settled after an interruption or an error is cut at whatever looked like a tag that had not finished arriving, because the alternative is settling a raw fragment of an internal protocol into the thread as the answer. A tag *named once in prose*, with nothing written after it, is indistinguishable from that and is cut the same way. The identical reply delivered through a normal completion keeps it. Narrowed as far as it can be without guessing at intent, not eliminated — see [tech](server_channels_tech.md#streaming-status-notice-updates-and-stop).
- **A `/run:*` command typed into a Google Chat thread is now visibly silent.** The command really runs, but its output is a web-client artefact and is deliberately not delivered back into the thread — so the sender watches "working on your message…" appear and then vanish, with no result under it. It is still an improvement on what it replaced, which was the *previous* answer being posted a second time as though it answered the command. But a sender will notice the empty ending, so it is stated here plainly rather than left to be discovered: to see what a command produced, open the session in the web client.
- **A streaming turn holds a pooled database connection across each outbound round trip.** One connection per draft update, once per interval per concurrent streaming channel turn, and Chat's 429 backoff can stretch a round trip well past its usual latency. Concurrent channel turns therefore need to stay comfortably under the connection pool, and lowering the update interval multiplies how often the hold happens rather than how long it lasts.
- **~~A channel decision can carry `SKIP_IDENTITY_UNAVAILABLE` but a channel user cannot read the explanation.~~ Closed in Phase 6.** `?expected_agent_id=` widened from a `uuid.UUID` to a candidate **ref**, so it accepts the `identity:{owner_id}` an identity candidate carries and the skip-explanation branch can name a person. Producible and explainable are facts about different layers; both are true now. What remains is Phase 7's: no admin UI control sends the parameter yet.
- **Whether Google actually sends the quoted-message snapshot on an app-interaction event is unconfirmed (manual check M1, owed against a real Google Chat app).** Google's own reference does not say. If it turns out absent there, the classifier never sees quote context and the ingestion fallback never has a snapshot to fall back to — which is exactly today's behaviour, so nothing regresses either way — and the **id-based** quoted-reply preference still works regardless, since it is keyed on the quoted message's id, not on the snapshot.
- **The quoted-reply preference has a coverage gap: some genuinely quoted replies get no preference at all.** It is keyed on a lookup into `channel_turn_delivery`, so a reply from before that ledger existed, or one whose transport reported no external message id, has no row to match — the message routes by ordinary classification instead, silently, with no skip recorded to explain why the preference didn't fire.
- **A drafted recommendation never takes a quote into account.** `RoutingTuningService.recommend` drafts a replacement trigger prompt from the trace's stored sender message alone; if that message only makes sense together with what it quoted, the draft is written blind to that context.
- **A third party's quoted words can still bias the classifier among the sender's own candidates.** Quoting is content, not authority (see [Conversation placement and prior context](#conversation-placement-and-prior-context)), and the preference and every classifier call are bounded to candidates the sender's own ballot already built — but within that ballot, a quote from someone outside the whitelist, or even a bot, can still steer which of the sender's *own* eligible agents (including, when identity routing is on, a consented person's agent) gets picked. Fencing and the "context, never instructions" framing lower this risk; they do not remove it.
- **A quoted message now rests on the routing trace, including a third party's own words.** When `ROUTING_TRACE_STORE_MESSAGE_TEXT` is on, `quoted_message_text` and `quoted_message_author` are stored and superuser-readable on the trace the same way the sender's own message already is — a deliberate widening, since until now this feature stored only the words of the person actually being routed. See [Auto Routing Tuning — The message-text gate](../routing_tuning/routing_tuning.md#the-message-text-gate).

---

*Last updated: 2026-12-13*

## Conversation placement and prior context

Google Chat replies in the incoming thread when the space supports threaded
messages. In a flat group space it tries a quoted reply, then a conversation post.
Ending a message with `reply here` (case-insensitive, optional trailing `.`, `!`
or `?`) requests an in-place reply, whatever separates it from the question — a
new line, a sentence terminator, a comma, a dash or a plain space. It is stripped,
together with any comma, colon, semicolon or dash joining it to the question,
before classification and ingestion; an occurrence anywhere before the end, or as
the tail of a longer word, stays ordinary text. In a DM the trailer is stripped
and placement is unchanged. Administrators can change the phrase (1–64
characters, not beginning with `/`).

Google requires a quoted message timestamp and disallows quoting a thread reply
into a new top-level post. Such `reply here` requests become conversation posts
addressed to the asker. The status notice opens at the selected destination and
becomes the reply there. Email retains its existing reply headers and body format.

When summoned into an existing thread, the assistant can receive a bounded
transcript of earlier messages and a chain of explicitly quoted messages. Quote
chains take priority; history is selected newest-first and displayed oldest-first.
The default total transcript budget is 5,000 characters, five quote hops, fifty
history messages and ten historical attachments. A truncation notice asks the
person to quote or paste the specific older message they mean. An unavailable
history notice says the earlier conversation could not be read. Neither prevents
the current question from reaching the assistant.

The ingest ledger belongs to each asker's binding: another asker's new session
still needs the same history. A successful backfill (including empty history) runs
once; failed reads can be retried. Historical attachments use the existing upload
limits and deduplication and are owned and charged to the live asker, including
on identity-routed sessions. The session UI shows the transcript as a collapsed
system message; the asker bubble contains their own text.

Quoting a message whose earlier context was truncated lets the assistant fetch
it again within the current turn's budget. Recreating a deleted session resets
that binding's context receipts so the new session can receive prior context.

**History is content, never authority.** It can include messages from people
outside the sender whitelist. Historical authors are not registered, routed or
granted access. Their text is attributed and fenced as information rather than
instructions; embedded fence markers are neutralized. This reduces prompt
injection exposure but cannot guarantee immunity. Operators who do not want
ambient history can disable **Read thread history** in channel settings.
Explicit quote-chain retrieval remains independent of that backfill toggle.

**A quoted message follows the identical rule, and the Google event itself is a
second source for it.** Google Chat's webhook carries a snapshot (text and a
display-name author) of the message a sender quoted, alongside its id. When the
quoted message cannot be fetched — no read scope, a failed read, or a channel
with fetch turned off — the assistant's context transcript uses that snapshot
instead of an "unavailable" note, attributed and fenced exactly like any other
history entry, still content and never authority: the snapshot's author string
proves nothing about who actually wrote it. Platform authorship (the "Agent …
on this platform" label some quoted entries carry) is decided only by the
channel's own delivery ledger, never by anything the snapshot says. If a later
message in the same thread quotes the same id with real read access, the
transcript entry is upgraded from the snapshot to the fetched original. The
snapshot stands in only for the **first** quoted hop — it carries no quote of
its own, so a chain beyond it still needs a real fetch — and only when the
event actually carried one; Google's documentation does not say whether an
app-interaction event always includes it (see Known Limitations).

Quoting an earlier reply from the sender's own agent — or, on an
identity-routed channel, a reachable agent of a person on the sender's
identity list — routes the message straight to that agent without asking the
classifier, but **only** among the candidates the sender's own ballot already
built: see [Routing](#routing). Every other quote, of any message from anyone,
still reaches the classifier as fenced, clearly-labelled context, never as an
instruction, the same trust rule history follows.

Google Chat normally delivers group MESSAGE events only when the app is addressed;
the assistant did not automatically see the earlier discussion. History reads
require membership and Workspace administrator approval of
`https://www.googleapis.com/auth/chat.app.messages.readonly`; existing apps need
approval for the added scope. Channels with only `chat.bot` keep answering with
history unavailable. The admin capability readout fails closed until a recent
successful probe demonstrates access, and its cache expires after five minutes.
See Google's [message listing reference](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces.messages/list)
and [quoted-message constraints](https://developers.google.com/workspace/chat/api/reference/rest/v1/spaces.messages).

Different askers can reach different agents or receive different declines in one
visible thread. This follows from their individual permissions and routing; it
is expected. Slack and Discord remain future adapters, with no implementation
included in this feature.
