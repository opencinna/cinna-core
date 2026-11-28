# OpenCode Interactive Questions (ask-user-question)

## Purpose

Describes how OpenCode's built-in `question` tool behaves under OpenCode 2 (ACP) and how the platform turns it into the same "ask the user, the next message is the answer" experience as Claude Code: the engine's question is held open, the chat shows the unified question widget, and the user's **next message** answers it.

This is an aspect of [Multi-SDK Support](multi_sdk.md); it only concerns the OpenCode engine. Claude Code's `AskUserQuestion` has a related but distinct mechanism — see [Claude Code Interactive Tools](claude_code_interactive_tools.md).

> **History:** under OpenCode 1.x the question was answered through `POST /question/{id}/reply` after a session-wedge bug was fixed. Since OpenCode 2 (ACP) the same behaviour is carried by ACP elicitation, described below.

## Core Concepts

| Term | Definition |
|------|-----------|
| **`question` tool** | OpenCode's built-in tool the model calls to ask the user a structured (multiple-choice + optional free-text) question |
| **Elicitation request** | The ACP request `elicitation/create` OpenCode sends to the client (the cinna adapter declares the `elicitation.form` capability). Its form schema has one field per question (`q0`, `q1`, ... plus a free-text `<field>_custom`). The request stays unanswered while the question is pending |
| **Answer relay** | The platform rule that the **next user message** for a session with a pending question is treated as that question's answer |
| **Parked turn** | The turn that asked: the adapter emits the question widget events plus a `DONE` and ends the backend stream, but keeps the elicitation open |

## How it works

1. The model calls `question`; OpenCode sends `elicitation/create` and suspends the assistant turn.
2. The adapter emits the unified `askuserquestion` TOOL_USE (the same shape Claude Code produces) and a `DONE` carrying `opencode_question_request_id` and `stop_reason: "question"`. The chat shows the widget; the turn is **parked**, not rejected.
3. The user's next message for that session is the answer. The adapter maps it onto the form (structured `question_answers` from the widget, or the widget's text blocks, or the whole text as the first question's free-text answer) and answers the open request with `action: "accept"`. The same suspended turn resumes and streams to a clean end.
4. Interrupt or teardown while a question is open answers it with `cancel` (and a cancel request during a turn declines further questions); a question nobody can be asked about is declined.

If the engine process is gone when the answer arrives (restart, crash), the parked question is dropped and the message is handled as a normal turn.

## Business Rules

- A session with a pending OpenCode question has its **next user message** treated as the answer, whether or not any "reply-to" parameter is present.
- Cancel/decline is used only for interrupt, teardown or when nobody can be asked, never as the normal path after a question is asked.
- A cancelled or interrupted stream still clears the session's `interaction_status`, so a transient hang never leaves the UI stuck "streaming".
- The turn that asks reports no usage (all usage keys null on that `DONE`); the resumed turn reports its own.
- Claude Code's `AskUserQuestion` is handled separately by denying the CLI's ask-only permission check with an explicit instruction, see [Claude Code Interactive Tools](claude_code_interactive_tools.md).

## Architecture Overview

```
model calls `question`
   |  OpenCode sends ACP elicitation/create, suspends the turn
   v
OpenCodeAdapter: askuserquestion TOOL_USE + DONE (request id kept open) -> UI shows widget
   v
user replies (normal chat message)
   v
OpenCodeAdapter: parked question for this session?
   |-- yes -> respond {action: "accept", content: <fields>} -> turn resumes -> stream to the end
   '-- no  -> session/prompt (normal turn)
```

## Integration Points

- **Multi-SDK Support:** OpenCode adapter + transformer that own this flow — see [Multi-SDK Support](multi_sdk.md) and [Multi-SDK Tech](multi_sdk_tech.md)
- **AskUserQuestion widget:** the unified widget rendered for both SDKs — see [AskUserQuestion Tool Widget](../../application/chat_interface/tool_answer_questions_widget.md)
- **Agent Sessions:** `interaction_status` lifecycle and the "streaming" UI state — see [Agent Sessions](../../application/agent_sessions/agent_sessions.md)
- **Tools Approval:** sibling OpenCode flow (permission asks) — see [Tools Approval Management](tools_approval_management.md)
