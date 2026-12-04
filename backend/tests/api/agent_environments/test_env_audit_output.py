"""
Env audit log: container output captured with an operation (plan §6, §10.3).

Coverage (API-only; output comes from the stub adapter's
``logs_window_output``, its calls are recorded in ``logs_window_calls``):

  1. Start: the window capture is fire-and-forget, so the root has no output
     until the background tasks are drained; then one ``window`` output row
     with the stub text, the op's time window and ``has_output=true``.
  2. Rebuild: a ``pre_removal_tail`` row (500-line tail, awaited before the
     old container goes) plus the ``window`` row; delete: a
     ``pre_removal_tail`` row, read through the admin detail after the env
     is gone.
  3. Truncation: more than 2 000 lines keeps the last 2 000, ``truncated``.
  4. Redaction: an agent credential's password, a ``Bearer`` token and a
     secret from the instance ``.env`` are replaced, ``redaction_hits > 0``.
  5. A capture that raises, or a container with no output, does not fail the
     lifecycle call and writes no output row.
"""
import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.environments.env_audit import output_capture
from app.services.environments.env_audit.catalog import (
    TRIGGER_BUILD_DISCARD,
    TRIGGER_USER_CLEANUP,
)
from app.services.environments.env_audit.context import env_action_context
from app.services.environments.environment_service import EnvironmentService
from tests.utils.agent import create_agent_via_api
from tests.utils.background_tasks import drain_tasks
from tests.utils.credential import create_random_credential, link_credential_to_agent
from tests.utils.env_audit import (
    get_admin_action_log_detail,
    get_env_action_log_detail,
    get_env_action_logs,
    list_admin_action_logs,
    only_root,
    roots,
)
from tests.utils.environment import list_environments
from tests.utils.utils import random_lower_string

_BASE = f"{settings.API_V1_STR}/environments"


def _agent_with_env(client: TestClient, headers: dict[str, str]) -> tuple[dict, str]:
    agent = create_agent_via_api(client, headers)
    drain_tasks()
    env_id = list_environments(client, headers, agent["id"])["data"][0]["id"]
    return agent, env_id


def _post(client: TestClient, headers: dict[str, str], env_id: str, action: str) -> None:
    r = client.post(f"{_BASE}/{env_id}/{action}", headers=headers)
    assert r.status_code == 200, f"{action} failed: {r.text}"


def _ts(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _newest_ui_root(client, headers, env_id: str, action: str) -> dict:
    rows = get_env_action_logs(client, headers, env_id)["data"]
    return next(r for r in roots(rows, action) if r["trigger"] == "owner_ui")


def test_start_captures_the_operation_window_after_drain(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Stop (drained), then start without draining: the start root has no
       output yet.
    2. Drain: one ``window`` output with the stub text, untruncated, no
       redactions, the root flagged ``has_output``; the adapter was asked for
       the root's window (``since`` before ``started_at``, ``until`` after
       ``finished_at``, 2 000-line cap).
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _agent_with_env(client, headers)
    _post(client, headers, env_id, "stop")
    drain_tasks()

    adapter.logs_window_calls.clear()
    _post(client, headers, env_id, "start")
    start = _newest_ui_root(client, headers, env_id, "start")
    assert start["has_output"] is False
    assert get_env_action_log_detail(client, headers, env_id, start["id"])["outputs"] == []

    drain_tasks()
    detail = get_env_action_log_detail(client, headers, env_id, start["id"])
    assert detail["log"]["has_output"] is True
    assert len(detail["outputs"]) == 1
    out = detail["outputs"][0]
    assert out["source"] == "window"
    assert out["action_log_id"] == start["id"]
    assert out["operation_id"] == start["id"]
    assert out["environment_id"] == env_id
    assert "stub container output" in out["content"]
    assert out["truncated"] is False
    assert out["redaction_hits"] == 0
    assert out["byte_size"] == len(out["content"].encode())
    # The window opens 1 s before the root started and closes 2 s after it
    # finished.
    assert _ts(out["window_start"]) < _ts(start["started_at"])
    assert _ts(out["window_end"]) > _ts(start["finished_at"])

    windows = [c for c in adapter.logs_window_calls if c["since"] is not None]
    assert len(windows) == 1
    assert windows[0]["tail"] == 2000
    assert windows[0]["until"] > windows[0]["since"]


def test_rebuild_and_delete_keep_the_pre_removal_tail(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. Rebuild: before draining, the root already has a ``pre_removal_tail``
       output (awaited before stop); after draining a ``window`` output too.
       The tail was read with 500 lines and no time window.
    2. Delete: the delete root has a ``pre_removal_tail`` output; the env is
       gone, so it is read through the admin detail.
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _agent_with_env(client, headers)

    adapter.logs_window_calls.clear()
    _post(client, headers, env_id, "rebuild")
    rebuild = _newest_ui_root(client, headers, env_id, "rebuild")
    before = get_env_action_log_detail(client, headers, env_id, rebuild["id"])
    assert [o["source"] for o in before["outputs"]] == ["pre_removal_tail"]
    assert before["log"]["has_output"] is True
    assert {"since": None, "until": None, "tail": 500} in adapter.logs_window_calls

    drain_tasks()
    after = get_env_action_log_detail(client, headers, env_id, rebuild["id"])
    assert sorted(o["source"] for o in after["outputs"]) == ["pre_removal_tail", "window"]

    adapter.logs_window_calls.clear()
    r = client.delete(f"{_BASE}/{env_id}", headers=headers)
    assert r.status_code == 200, r.text
    drain_tasks()
    assert {"since": None, "until": None, "tail": 500} in adapter.logs_window_calls
    rows = list_admin_action_logs(client, headers, environment_id=env_id)["data"]
    delete = only_root(rows, "delete")
    assert delete["has_output"] is True
    detail = get_admin_action_log_detail(client, headers, delete["id"])
    assert [o["source"] for o in detail["outputs"]] == ["pre_removal_tail"]
    assert "stub container output" in detail["outputs"][0]["content"]


def test_long_output_is_capped_to_the_last_lines(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """2 500 output lines → the last 2 000 are kept and ``truncated`` is set."""
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _agent_with_env(client, headers)
    _post(client, headers, env_id, "stop")
    drain_tasks()

    adapter.logs_window_output = "".join(f"line {i}\n" for i in range(2500))
    _post(client, headers, env_id, "start")
    drain_tasks()

    start = _newest_ui_root(client, headers, env_id, "start")
    out = get_env_action_log_detail(client, headers, env_id, start["id"])["outputs"][0]
    assert out["truncated"] is True
    lines = out["content"].splitlines()
    assert len(lines) == 2000
    assert lines[0] == "line 500"
    assert lines[-1] == "line 2499"


def test_secrets_in_captured_output_are_redacted(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. The agent has an IMAP credential with a known password; the instance
       ``.env`` holds ``MY_API_KEY``.
    2. The container prints the password, a ``Bearer`` token and the key.
    3. None of the three survives in the stored output; ``redaction_hits``
       counts at least three; the harmless text is kept.
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    agent, env_id = _agent_with_env(client, headers)

    password = f"pw-{random_lower_string()[:16]}"
    cred = create_random_credential(
        client, headers,
        credential_type="email_imap",
        credential_data={
            "host": "imap.example.com", "port": 993, "login": "me@example.com",
            "password": password, "is_ssl": True,
        },
    )
    link_credential_to_agent(client, headers, agent["id"], cred["id"])
    drain_tasks()

    env_key = f"envkey-{random_lower_string()[:16]}"
    bearer = f"tok{random_lower_string()[:20]}"
    _post(client, headers, env_id, "stop")
    drain_tasks()
    adapter.logs_window_output = (
        f"login ok with {password}\n"
        f"GET /x Authorization: Bearer {bearer}\n"
        f"using key {env_key}\n"
        "harmless line\n"
    )
    _post(client, headers, env_id, "start")
    # The start regenerates the instance ``.env``; add the key before the
    # (deferred) capture reads it.
    env_file = Path(settings.ENV_INSTANCES_DIR) / env_id / ".env"
    existing = env_file.read_text() if env_file.exists() else ""
    env_file.write_text(existing + f"\nMY_API_KEY={env_key}\n")
    drain_tasks()

    start = _newest_ui_root(client, headers, env_id, "start")
    out = get_env_action_log_detail(client, headers, env_id, start["id"])["outputs"][0]
    assert password not in out["content"]
    assert bearer not in out["content"]
    assert env_key not in out["content"]
    assert "harmless line" in out["content"]
    assert out["redaction_hits"] >= 3


def test_failed_or_empty_capture_never_fails_the_operation(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    1. ``get_logs_window`` raises: rebuild (tail + window) and the drain both
       succeed; the root is ``success`` with no output.
    2. No container output (``None``): stop succeeds, no output row.
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _agent_with_env(client, headers)

    adapter.get_logs_window = AsyncMock(side_effect=RuntimeError("container vanished"))
    _post(client, headers, env_id, "rebuild")
    drain_tasks()
    rebuild = _newest_ui_root(client, headers, env_id, "rebuild")
    assert rebuild["status"] == "success"
    assert rebuild["has_output"] is False
    assert get_env_action_log_detail(client, headers, env_id, rebuild["id"])["outputs"] == []
    assert adapter.get_logs_window.await_count >= 2

    del adapter.get_logs_window  # back to the stub method
    adapter.logs_window_output = None
    _post(client, headers, env_id, "stop")
    drain_tasks()
    stop = _newest_ui_root(client, headers, env_id, "stop")
    assert stop["status"] == "success"
    assert stop["has_output"] is False


def _discard(env_id: str, trigger: str) -> None:
    """Run ``discard_instance`` for an env id under the given trigger."""
    lm = EnvironmentService.get_lifecycle_manager()

    async def _run() -> None:
        with env_action_context(trigger=trigger):
            await lm.discard_instance(uuid.UUID(env_id))

    asyncio.run(_run())


def _discard_rows(client, headers, env_id: str) -> list[dict]:
    return [
        r for r in list_admin_action_logs(client, headers, environment_id=env_id)["data"]
        if r["action"] == "discard"
    ]


def test_discard_for_user_cleanup_stores_no_output(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    A user-cleanup discard (agent credentials unavailable) must not store the
    container tail, even though the adapter would return text.
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    _, env_id = _agent_with_env(client, headers)
    adapter.logs_window_output = "secret-looking container output\n"

    _discard(env_id, TRIGGER_USER_CLEANUP)
    drain_tasks()

    rows = _discard_rows(client, headers, env_id)
    assert rows, "the discard operation should be audited"
    assert all(r["has_output"] is False for r in rows)
    for r in rows:
        assert get_admin_action_log_detail(client, headers, r["id"])["outputs"] == []


def test_discard_with_missing_env_row_stores_no_output(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    A build discard for an env id whose row is already gone stores no output
    (secrets cannot be collected, so nothing is stored with weaker redaction).
    """
    headers = superuser_token_headers
    adapter = patch_environment_adapter._test_adapter
    adapter.logs_window_output = "container output of a vanished env\n"
    env_id = str(uuid.uuid4())

    _discard(env_id, TRIGGER_BUILD_DISCARD)
    drain_tasks()

    rows = _discard_rows(client, headers, env_id)
    assert all(r["has_output"] is False for r in rows)
    for r in rows:
        assert get_admin_action_log_detail(client, headers, r["id"])["outputs"] == []


def test_store_output_with_unknown_environment_writes_nothing(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """``_store_output`` for an env id with no row returns without a row."""
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    _post(client, headers, env_id, "stop")
    drain_tasks()
    stop = _newest_ui_root(client, headers, env_id, "stop")
    before = get_env_action_log_detail(client, headers, env_id, stop["id"])["outputs"]

    output_capture._store_output(
        log_id=uuid.UUID(stop["id"]), environment_id=uuid.uuid4(),
        source="pre_removal_tail", raw="plain text\n",
        container_name=None, window_start=None, window_end=None,
    )

    detail = get_env_action_log_detail(client, headers, env_id, stop["id"])
    assert detail["outputs"] == before
    assert all("plain text" not in o["content"] for o in detail["outputs"])


def test_ordinary_delete_still_stores_the_pre_removal_tail(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """The env row is present on a normal delete, so the tail is kept."""
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    r = client.delete(f"{_BASE}/{env_id}", headers=headers)
    assert r.status_code == 200, r.text
    drain_tasks()
    rows = list_admin_action_logs(client, headers, environment_id=env_id)["data"]
    delete = only_root(rows, "delete")
    assert delete["has_output"] is True
    detail = get_admin_action_log_detail(client, headers, delete["id"])
    assert [o["source"] for o in detail["outputs"]] == ["pre_removal_tail"]


def test_secret_straddling_the_byte_cap_is_fully_redacted(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    patch_environment_adapter,
) -> None:
    """
    Raw text above MAX_OUTPUT_BYTES with a Bearer token placed so the byte cut
    would fall inside it: redaction runs before the cap, so no fragment of the
    token survives; ``byte_size`` matches the stored content and ``truncated``
    is set.
    """
    headers = superuser_token_headers
    _, env_id = _agent_with_env(client, headers)
    _post(client, headers, env_id, "stop")
    drain_tasks()
    stop = _newest_ui_root(client, headers, env_id, "stop")

    token = "TOKSECRET" + "x" * 60 + "END"
    cap = output_capture.MAX_OUTPUT_BYTES
    # One long line (no line-count cut). The token starts a few bytes before
    # the point where only the last `cap` bytes would be kept.
    tail_len = cap - 40
    raw = "a" * 5000 + f" Bearer {token} " + "b" * tail_len
    assert len(raw.encode()) > cap
    # The old cap-then-redact order would keep ~40 trailing token bytes.
    assert len(raw.encode()) - raw.index(token) == cap + 33

    output_capture._store_output(
        log_id=uuid.UUID(stop["id"]), environment_id=uuid.UUID(env_id),
        source="window", raw=raw,
        container_name=None, window_start=None, window_end=None,
    )

    detail = get_env_action_log_detail(client, headers, env_id, stop["id"])
    # The stop root also holds its earlier stub capture; ours is the largest.
    out = max(detail["outputs"], key=lambda o: o["byte_size"])
    assert out["truncated"] is True
    assert out["byte_size"] == len(out["content"].encode())
    assert out["byte_size"] <= cap
    for fragment in ("TOKSECRET", "x" * 8, "xEND", token[-10:]):
        assert fragment not in out["content"]
