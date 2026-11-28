# OpenCode Interactive Questions — Technical Reference

Implementation details for the OpenCode `question` / answer flow over ACP elicitation. See [business doc](opencode_interactive_questions.md) for behavior.

## File Locations

**Agent environment core (inside container):**
- `backend/app/env-templates/app_core_base/core/server/adapters/opencode_sdk_adapter.py`
  - `_on_request()` — routes inbound `elicitation/create` (and `session/request_permission`) to the session's run queue; with no run to ask it declines (`{"action": "decline"}`)
  - `_stream_run()` — on an `elicitation` queue item: `question_events()`, stores `run.pending_question = (request_id, questions)`, yields `DONE` (`stop_reason: "question"`, `opencode_question_request_id`) and returns without answering
  - `_stream_turn()` step 2/7 — a parked run (`pending_question` set, not streaming, same engine generation) is reused: the new message answers via `build_question_answer()` and `run.client.respond(request_id, {"action": "accept", "content": answer})`
  - `build_question_answer(message, questions, session_state)` — maps the reply onto the form fields
  - `_abandon_run()` — answers a parked question with `{"action": "cancel"}` when the backend stream is cancelled
  - `_drop_parked_runs()` — forgets parked questions of an engine that is gone
- `backend/app/env-templates/app_core_base/core/server/adapters/opencode_event_transformer.py`
  - `question_events(params, request_id, session_id)` — builds the `askuserquestion` TOOL_USE from the elicitation form schema (`oneOf`/`items.anyOf` options become option labels; array fields are `multiSelect`; `<field>_custom` fields are skipped) and returns the normalized question list
  - `OPENCODE_QUESTION_REQUEST_ID_KEY` (`opencode_question_request_id`)

**Host backend (unchanged by the ACP move):**
- `backend/app/services/environments/agent_env_connector.py` — `stream_chat()` consumes the env-core SSE
- `backend/app/services/sessions/message_service.py` — builds the `/chat/stream` payload
- `backend/app/services/sessions/session_service.py` — `interaction_status` lifecycle; idempotent `clear_interaction_status(session_id, reason)` called from a shielded `finally` in `process_pending_messages`

## ACP contract (OpenCode 2.2.5)

- The client declares `clientCapabilities.elicitation.form` in `initialize`.
- `elicitation/create` params carry `sessionId`, `toolCallId` and `requestedSchema` (a JSON-schema object; one property per question, its `description` the question text, `title` the header, `oneOf` single-select options with `const`/`title`/`description`, or `type: "array"` with `items.anyOf` for multi-select).
- The client's JSON-RPC response is `{"action": "accept", "content": {q0: <label or [labels]>, q0_custom: <text>}}`, or `{"action": "decline"}` / `{"action": "cancel"}`.
- The request id is kept in `_PromptRun.pending_question`, so a question stays open across backend turns (`AcpClient` answers later through `respond()`).

## Answer mapping (`build_question_answer`)

Order: `session_state["question_answers"]` (list of label lists, one per question); else the widget's chat text — blocks `<question>\nAnswer: <label>` / `Custom answer: <text>` or `<question>\nAnswers:\n- <label>` separated by a blank line; else the whole text as the first question's answer. A label not among a question's options goes to its `<field>_custom` field.

## Edge Cases

- **Multi-question single free-text answer:** the text maps to question 0, the rest are unanswered.
- **Engine gone** (restart, crash, plugin/skills restart): the parked run is dropped; the next message is a normal prompt.
- **Cancel during a turn:** an elicitation that arrives while a cancel is pending is answered `cancel`.
- **Transcript divergence:** the engine records the answer as the `question` tool result; the backend persists the user's typed message.

## Tests

- `backend/tests/unit/test_opencode_question_answers.py` — `build_question_answer` mapping.
- `backend/tests/unit/test_opencode_event_transformer.py` — `question_events` translation.
- `backend/tests/unit/test_opencode_session_filter.py` — adapter run handling against the fake engine (`backend/tests/stubs/fake_opencode_acp.py`).

## Security

- The question travels over the engine's stdio inside the container; nothing is exposed externally. Answer text is user-provided and flows to OpenCode as the question result.
