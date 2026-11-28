"""
Unit tests for the OpenCode 2 question flow pieces.

OpenCode 2 asks the user through an inbound ACP ``elicitation/create`` request
(a JSON-schema form, one field per question: ``q0``, ``q1``… plus a free-text
``<field>_custom``). The adapter:

1. turns the form into a TOOL_USE(``askuserquestion``) block
   (``OpenCodeEventTransformer.question_events``) and ends the backend turn with
   a DONE carrying ``opencode_question_request_id``, keeping the request open;
2. answers the request with the user's NEXT message
   (``build_question_answer`` maps that message onto the form fields).

That the request is held across turns and answered by the next message is
covered end to end over a fake ``opencode acp`` in
``tests/unit/test_opencode_acp_client.py::TestQuestionIsHeldAcrossTurns``.

Run: docker compose exec backend python -m pytest tests/unit/test_opencode_question_answers.py -q
"""

# sys.path to app_core_base is set by tests/unit/conftest.py
from core.server.adapters.base import SDKEventType
from core.server.adapters.opencode_event_transformer import (
    OPENCODE_QUESTION_REQUEST_ID_KEY,
    OpenCodeEventTransformer,
)
from core.server.adapters.opencode_sdk_adapter import build_question_answer

SESSION_ID = "ses_q"


def _elicitation(multi_second: bool = False) -> dict:
    """An elicitation/create params object with two questions."""
    second = (
        {"type": "array", "title": "Toppings", "description": "Which toppings?",
         "items": {"anyOf": [{"const": "Cheese", "title": "Cheese"}, {"const": "Ham", "title": "Ham"}]}}
        if multi_second else
        {"type": "string", "title": "Size", "description": "Which size?",
         "oneOf": [{"const": "S", "title": "S"}, {"const": "L", "title": "L", "description": "Large"}]}
    )
    return {
        "sessionId": SESSION_ID,
        "toolCallId": "call_q",
        "message": "A few questions",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "q0": {"type": "string", "title": "Color", "description": "Which color?",
                       "oneOf": [{"const": "Red", "title": "Red", "description": "warm"},
                                 {"const": "Blue", "title": "Blue"}]},
                "q0_custom": {"type": "string", "title": "Other"},
                "q1": second,
                "q1_custom": {"type": "string", "title": "Other"},
            },
        },
    }


def _questions(tmp_path, multi_second: bool = False) -> tuple[list, list[dict]]:
    transformer = OpenCodeEventTransformer(str(tmp_path))
    return transformer.question_events(_elicitation(multi_second), 7, SESSION_ID)


# ===========================================================================
# The form becomes an askuserquestion block
# ===========================================================================

class TestQuestionEvents:
    def test_form_becomes_one_askuserquestion_tool_use(self, tmp_path):
        events, questions = _questions(tmp_path)

        assert [e.type for e in events] == [SDKEventType.TOOL_USE]
        use = events[0]
        assert use.tool_name == "askuserquestion"
        assert use.content == "Using tool: askuserquestion\n2 questions"
        assert use.metadata["tool_call_id"] == "call_q"
        assert use.metadata[OPENCODE_QUESTION_REQUEST_ID_KEY] == "7"
        assert use.metadata["tool_input"] == {"questions": [
            {"question": "Which color?", "header": "Color", "multiSelect": False,
             "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": ""}]},
            {"question": "Which size?", "header": "Size", "multiSelect": False,
             "options": [{"label": "S", "description": ""}, {"label": "L", "description": "Large"}]},
        ]}
        # The adapter keeps the field names to map the answer back.
        assert [q["field"] for q in questions] == ["q0", "q1"]

    def test_array_field_is_multi_select(self, tmp_path):
        _, questions = _questions(tmp_path, multi_second=True)

        assert questions[1]["multiSelect"] is True
        assert [o["label"] for o in questions[1]["options"]] == ["Cheese", "Ham"]

    def test_buffered_text_is_flushed_before_the_question(self, tmp_path):
        transformer = OpenCodeEventTransformer(str(tmp_path))
        transformer.translate(
            {"sessionUpdate": "agent_message_chunk", "messageId": "m", "content": {"type": "text", "text": "Before I start"}},
            SESSION_ID,
        )

        events, _ = transformer.question_events(_elicitation(), 7, SESSION_ID)

        assert [(e.type, e.content) for e in events][0] == (SDKEventType.ASSISTANT, "Before I start")
        assert events[1].tool_name == "askuserquestion"

    def test_single_question_preview(self, tmp_path):
        params = _elicitation()
        del params["requestedSchema"]["properties"]["q1"]
        events, questions = OpenCodeEventTransformer(str(tmp_path)).question_events(params, "r", SESSION_ID)

        assert events[0].content.endswith("\n1 question")
        assert len(questions) == 1


# ===========================================================================
# The next message answers the form
# ===========================================================================

class TestBuildQuestionAnswer:
    def test_structured_answers_from_session_state_win(self, tmp_path):
        _, questions = _questions(tmp_path)

        content = build_question_answer(
            "ignored text", questions, {"question_answers": [["Blue"], ["L"]]},
        )

        assert content == {"q0": "Blue", "q1": "L"}

    def test_structured_label_not_among_options_is_custom(self, tmp_path):
        _, questions = _questions(tmp_path)

        content = build_question_answer("", questions, {"question_answers": [["Green"], ["S"]]})

        assert content == {"q0_custom": "Green", "q1": "S"}

    def test_modal_text_blocks_map_by_question(self, tmp_path):
        _, questions = _questions(tmp_path, multi_second=True)
        message = (
            "Which color?\nAnswer: Red\n\n"
            "Which toppings?\nAnswers:\n- Cheese\n- Ham"
        )

        assert build_question_answer(message, questions) == {"q0": "Red", "q1": ["Cheese", "Ham"]}

    def test_modal_custom_answer(self, tmp_path):
        _, questions = _questions(tmp_path)

        content = build_question_answer("Which color?\nAnswer: Custom answer: Teal", questions)

        assert content == {"q0_custom": "Teal"}

    def test_free_text_answers_the_first_question(self, tmp_path):
        _, questions = _questions(tmp_path)

        assert build_question_answer("Red", questions) == {"q0": "Red"}
        assert build_question_answer("something else", questions) == {"q0_custom": "something else"}

    def test_empty_message_and_no_questions(self, tmp_path):
        _, questions = _questions(tmp_path)

        assert build_question_answer("   ", questions) == {}
        assert build_question_answer("Red", []) == {}
