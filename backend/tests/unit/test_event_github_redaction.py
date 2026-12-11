"""GitHub tokens are redacted from every event of an agent's stream."""

import pytest

pytest.importorskip("core.server.routes")

from core.server import routes  # noqa: E402
from core.server.security.credential_guard import credential_guard  # noqa: E402

TOKEN = "ghs_" + "a" * 36


def test_content_and_metadata_of_any_event_type_are_redacted() -> None:
    event = {
        "type": "thinking",
        "content": f"using {TOKEN}",
        "metadata": {"tool_input": {"cmd": [f"curl {TOKEN}", 3, None]}, "n": 1},
    }
    out, changed = routes._redact_event(event)
    assert changed and TOKEN not in str(out)
    assert out["metadata"]["tool_input"]["cmd"][1:] == [3, None]
    assert out["metadata"]["n"] == 1 and event["content"].endswith(TOKEN)


def test_a_clean_event_is_returned_untouched() -> None:
    event = {"type": "tool_result_delta", "content": "hello", "metadata": {"a": [1]}}
    out, changed = routes._redact_event(event)
    assert not changed and out is event


def test_synced_values_are_scanned_only_where_they_were_before(monkeypatch) -> None:
    monkeypatch.setattr(credential_guard, "_sensitive_values", {"s3cret-value-xyz"})
    event = {"type": "error", "content": "s3cret-value-xyz", "metadata": {"k": "s3cret-value-xyz"}}
    out, changed = routes._redact_event(event, {"assistant"})
    assert not changed and out["content"] == "s3cret-value-xyz"
    full, _ = routes._redact_event({**event, "type": "assistant"}, {"assistant"})
    assert full["content"] == "***REDACTED***" and full["metadata"]["k"] == "s3cret-value-xyz"
