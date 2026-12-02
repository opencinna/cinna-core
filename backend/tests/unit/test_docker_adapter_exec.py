"""Unit tests: ``DockerEnvironmentAdapter`` exec hardening and package installs.

Covers ``execute_command`` (``timeout`` wrapper, exec failure, outer backstop)
and ``install_custom_packages`` / ``install_system_packages`` (host-side file
reads, error mapping, apt command shape, shell-injection rejection).

No Docker daemon: ``docker.from_env`` is stubbed and the container is a
MagicMock whose ``exec_run`` result is scripted per test.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.environments.adapters.docker_adapter import (
    DockerEnvironmentAdapter,
)


@pytest.fixture
def make_adapter(monkeypatch):
    monkeypatch.setattr(
        "docker.from_env", lambda *args, **kwargs: MagicMock(), raising=True
    )

    def _make(env_dir: Path):
        adapter = DockerEnvironmentAdapter(
            env_id=uuid.uuid4(), env_dir=env_dir, port=8000, auth_token="t"
        )
        container = MagicMock()
        container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"ok")
        adapter.docker_client = MagicMock()
        adapter.docker_client.containers.get.return_value = container
        return adapter, container

    return _make


def _write_workspace_file(env_dir: Path, name: str, content: str) -> None:
    workspace = env_dir / "app" / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / name).write_text(content)


def _exec_command(container) -> str:
    """The shell command (last argv element) of the single exec_run call."""
    container.exec_run.assert_called_once()
    return container.exec_run.call_args.kwargs["cmd"][-1]


# --- execute_command ---------------------------------------------------------


@pytest.mark.anyio
async def test_execute_command_wraps_in_timeout_sh_c(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.return_value = SimpleNamespace(
        exit_code=0, output=b"hello \xff"
    )

    result = await adapter.execute_command("echo hi", timeout=42)

    assert container.exec_run.call_args.kwargs["cmd"] == [
        "timeout", "--kill-after=10s", "42", "sh", "-c", "echo hi",
    ]
    assert result.exit_code == 0
    assert result.stdout == "hello �"  # invalid bytes replaced, not raised
    assert result.stderr == ""
    assert result.exec_failed is False


@pytest.mark.anyio
async def test_execute_command_in_container_timeout_is_a_normal_result(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.return_value = SimpleNamespace(exit_code=124, output=b"")

    result = await adapter.execute_command("sleep 100", timeout=1)

    assert result.exit_code == 124
    assert result.exec_failed is False


@pytest.mark.anyio
async def test_execute_command_exec_raising_sets_exec_failed(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.side_effect = RuntimeError("container is not running")

    result = await adapter.execute_command("ls")

    assert result.exit_code == 1
    assert result.exec_failed is True
    assert result.stderr == "container is not running"
    assert result.stdout == ""


@pytest.mark.anyio
async def test_execute_command_slow_exec_hits_outer_backstop(
    make_adapter, tmp_path, monkeypatch
):
    adapter, _ = make_adapter(tmp_path)

    async def slow_to_thread(func, *args, **kwargs):
        await asyncio.sleep(5)

    real_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout):
        assert timeout == 31  # timeout + 30
        return await real_wait_for(aw, 0.05)

    monkeypatch.setattr(asyncio, "to_thread", slow_to_thread)
    monkeypatch.setattr(asyncio, "wait_for", fast_wait_for)

    result = await adapter.execute_command("hang", timeout=1)

    assert result.exit_code == 124
    assert result.exec_failed is True
    assert result.stderr == "exec did not return within 31 s"


# --- install_custom_packages -------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("content", [None, "", "# only a comment\n\n   \n"])
async def test_install_custom_packages_nothing_to_install_runs_no_exec(
    make_adapter, tmp_path, content
):
    adapter, container = make_adapter(tmp_path)
    if content is not None:
        _write_workspace_file(tmp_path, "workspace_requirements.txt", content)

    assert await adapter.install_custom_packages() is True

    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_install_custom_packages_success_runs_uv_pip_install(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(
        tmp_path, "workspace_requirements.txt", "# c\nodoo-rpc\n"
    )

    assert await adapter.install_custom_packages(timeout=77) is True

    assert "uv pip install -r /app/workspace/workspace_requirements.txt" in (
        _exec_command(container)
    )
    assert container.exec_run.call_args.kwargs["cmd"][:3] == [
        "timeout", "--kill-after=10s", "77",
    ]


@pytest.mark.anyio
async def test_install_custom_packages_exec_raising_raises(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_requirements.txt", "requests\n")
    container.exec_run.side_effect = RuntimeError("no such container")

    with pytest.raises(Exception) as exc:
        await adapter.install_custom_packages()

    assert str(exc.value) == "Could not run install in container: no such container"


@pytest.mark.anyio
async def test_install_custom_packages_nonzero_exit_raises_with_output_tail(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_requirements.txt", "nope-pkg\n")
    container.exec_run.return_value = SimpleNamespace(
        exit_code=2, output=b"ERROR: no matching distribution"
    )

    with pytest.raises(Exception) as exc:
        await adapter.install_custom_packages()

    assert str(exc.value) == (
        "Failed to install custom packages (exit code 2):\n"
        "ERROR: no matching distribution"
    )


@pytest.mark.anyio
async def test_install_custom_packages_exit_124_raises_timed_out(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_requirements.txt", "big-pkg\n")
    container.exec_run.return_value = SimpleNamespace(exit_code=124, output=b"tail")

    with pytest.raises(Exception) as exc:
        await adapter.install_custom_packages(timeout=90)

    assert str(exc.value) == (
        "Failed to install custom packages: timed out after 90 s\ntail"
    )


@pytest.mark.anyio
async def test_install_custom_packages_long_output_is_truncated_to_tail(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_requirements.txt", "x\n")
    container.exec_run.return_value = SimpleNamespace(
        exit_code=1, output=b"A" * 70000 + b"THE-END"
    )

    with pytest.raises(Exception) as exc:
        await adapter.install_custom_packages()

    msg = str(exc.value)
    assert msg.endswith("THE-END")
    assert "[… truncated]" in msg
    assert len(msg) < 66000 + 200


# --- install_system_packages -------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("content", [None, "# nothing\n\n"])
async def test_install_system_packages_nothing_to_install_runs_no_exec(
    make_adapter, tmp_path, content
):
    adapter, container = make_adapter(tmp_path)
    if content is not None:
        _write_workspace_file(tmp_path, "workspace_system_packages.txt", content)

    assert await adapter.install_system_packages() is True

    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_install_system_packages_command_is_noninteractive(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(
        tmp_path, "workspace_system_packages.txt", "# tools\nffmpeg\nimagemagick=8:6.9\n"
    )

    assert await adapter.install_system_packages() is True

    command = _exec_command(container)
    assert "DEBIAN_FRONTEND=noninteractive" in command
    assert "--no-install-recommends" in command
    assert "ffmpeg imagemagick=8:6.9" in command
    assert command.endswith("rm -rf /var/lib/apt/lists/*")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "line", ["curl; rm -rf /", "$(whoami)", "a | b", "--allow-unauthenticated"]
)
async def test_install_system_packages_rejects_unsafe_line_without_exec(
    make_adapter, tmp_path, line
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(
        tmp_path, "workspace_system_packages.txt", f"ffmpeg\n{line}\n"
    )

    with pytest.raises(Exception) as exc:
        await adapter.install_system_packages()

    assert "Invalid line in workspace_system_packages.txt" in str(exc.value)
    assert line in str(exc.value)
    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_install_system_packages_failure_modes_raise(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_system_packages.txt", "ffmpeg\n")

    container.exec_run.side_effect = RuntimeError("boom")
    with pytest.raises(Exception, match="Could not run install in container: boom"):
        await adapter.install_system_packages()

    container.exec_run.side_effect = None
    container.exec_run.return_value = SimpleNamespace(
        exit_code=100, output=b"E: Unable to locate package"
    )
    with pytest.raises(Exception) as exc:
        await adapter.install_system_packages()
    assert str(exc.value) == (
        "Failed to install system packages (exit code 100):\n"
        "E: Unable to locate package"
    )

    container.exec_run.return_value = SimpleNamespace(exit_code=124, output=b"x")
    with pytest.raises(Exception, match="timed out after 5 s"):
        await adapter.install_system_packages(timeout=5)


# --- review-fix cases --------------------------------------------------------


@pytest.mark.anyio
async def test_install_system_packages_strips_inline_comments(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(
        tmp_path, "workspace_system_packages.txt", "ffmpeg # for video\n   # note\n"
    )

    assert await adapter.install_system_packages() is True

    command = _exec_command(container)
    assert "ffmpeg" in command
    assert "#" not in command


@pytest.mark.anyio
async def test_install_system_packages_comment_only_line_is_skipped(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_system_packages.txt", "   # note\n")

    assert await adapter.install_system_packages() is True

    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_install_system_packages_accepts_release_suffix(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(
        tmp_path, "workspace_system_packages.txt", "pkg/bookworm-backports\n"
    )

    assert await adapter.install_system_packages() is True

    assert "pkg/bookworm-backports" in _exec_command(container)


@pytest.mark.anyio
async def test_install_system_packages_invalid_line_message_prefix(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(
        tmp_path, "workspace_system_packages.txt", "curl; rm -rf / # why\n"
    )

    with pytest.raises(Exception) as exc:
        await adapter.install_system_packages()

    assert str(exc.value).startswith(
        "Invalid line in workspace_system_packages.txt: 'curl; rm -rf /'"
    )
    container.exec_run.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "filename,method",
    [
        ("workspace_requirements.txt", "install_custom_packages"),
        ("workspace_system_packages.txt", "install_system_packages"),
    ],
)
async def test_install_list_file_too_large_raises_without_exec(
    make_adapter, tmp_path, filename, method
):
    adapter, container = make_adapter(tmp_path)
    content = "a" * 1048577
    _write_workspace_file(tmp_path, filename, content)

    with pytest.raises(Exception) as exc:
        await getattr(adapter, method)()

    assert str(exc.value) == (
        f"{filename} is too large (1048577 bytes, limit 1048576 bytes)"
    )
    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_install_timeout_explicit_vs_settings_default(make_adapter, tmp_path):
    from app.core.config import settings

    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "workspace_requirements.txt", "requests\n")

    await adapter.install_custom_packages(timeout=55)
    assert container.exec_run.call_args.kwargs["cmd"][2] == "55"

    await adapter.install_custom_packages()
    assert container.exec_run.call_args.kwargs["cmd"][2] == str(
        settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS
    )
    assert settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS == 480


@pytest.mark.anyio
@pytest.mark.parametrize(
    "filename,method,label",
    [
        ("workspace_requirements.txt", "install_custom_packages", "custom packages"),
        ("workspace_system_packages.txt", "install_system_packages", "system packages"),
    ],
)
async def test_install_exit_137_raises_timed_out_or_killed(
    make_adapter, tmp_path, filename, method, label
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, filename, "pkg\n")
    container.exec_run.return_value = SimpleNamespace(exit_code=137, output=b"tail")

    with pytest.raises(Exception) as exc:
        await getattr(adapter, method)(timeout=60)

    assert str(exc.value) == (
        f"Failed to install {label}: timed out or was killed (exit 137) after 60 s\ntail"
    )


# --- workspace setup marker + setup script -----------------------------------

_HEX = "a" * 64


@pytest.mark.anyio
async def test_read_setup_marker_returns_valid_fingerprint(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.return_value = SimpleNamespace(
        exit_code=0, output=f"{_HEX}\n".encode()
    )

    assert await adapter.read_setup_marker() == _HEX
    assert (
        "cat /var/lib/cinna/workspace_setup.fingerprint"
        in _exec_command(container)
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "output", [b"not-hex", b"", b"A" * 64, b"a" * 63, b"a" * 65]
)
async def test_read_setup_marker_malformed_output_is_none(
    make_adapter, tmp_path, output
):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.return_value = SimpleNamespace(exit_code=0, output=output)

    assert await adapter.read_setup_marker() is None


@pytest.mark.anyio
async def test_read_setup_marker_non_zero_exit_is_none(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.return_value = SimpleNamespace(
        exit_code=1, output=_HEX.encode()
    )

    assert await adapter.read_setup_marker() is None


@pytest.mark.anyio
async def test_read_setup_marker_exec_failure_is_none(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.side_effect = RuntimeError("no such container")

    assert await adapter.read_setup_marker() is None


@pytest.mark.anyio
async def test_write_setup_marker_command_shape(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)

    await adapter.write_setup_marker(_HEX)

    command = _exec_command(container)
    assert "mkdir -p /var/lib/cinna" in command
    assert f"printf %s {_HEX} > /var/lib/cinna/workspace_setup.fingerprint" in command


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad", ["", "xyz", "a" * 63, "A" * 64, "a" * 64 + "; rm -rf /", "$(id)" + "a" * 60]
)
async def test_write_setup_marker_rejects_non_hex_without_exec(
    make_adapter, tmp_path, bad
):
    adapter, container = make_adapter(tmp_path)

    with pytest.raises(ValueError):
        await adapter.write_setup_marker(bad)

    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_write_setup_marker_raises_on_failure(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.return_value = SimpleNamespace(exit_code=1, output=b"read-only")

    with pytest.raises(Exception, match="Could not write setup marker"):
        await adapter.write_setup_marker(_HEX)


@pytest.mark.anyio
async def test_run_workspace_setup_script_absent_returns_none_without_exec(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)

    assert await adapter.run_workspace_setup_script(reason="new_container", timeout=60) is None
    container.exec_run.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["new_container", "files_changed"])
async def test_run_workspace_setup_script_command_shape(make_adapter, tmp_path, reason):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "agent_env_setup.sh", "echo hi\n")
    container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"log tail")

    result = await adapter.run_workspace_setup_script(reason=reason, timeout=90)

    command = _exec_command(container)
    assert f"CINNA_SETUP_REASON={reason}" in command
    assert "CINNA_WORKSPACE=/app/workspace" in command
    assert "DEBIAN_FRONTEND=noninteractive" in command
    assert "timeout --kill-after=10s 90 bash agent_env_setup.sh" in command
    assert "logs/agent_env_setup.log" in command
    assert "tail -c 65537" in command
    assert command.endswith("exit $rc")
    # Outer exec timeout is T + 60 (the sh -c wrapper's own timeout).
    assert container.exec_run.call_args.kwargs["cmd"][2] == "150"
    assert result.exit_code == 0
    assert result.stdout == "log tail"


@pytest.mark.anyio
async def test_run_workspace_setup_script_returns_failure_result_unchanged(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "agent_env_setup.sh", "exit 3\n")
    container.exec_run.return_value = SimpleNamespace(exit_code=3, output=b"boom")

    result = await adapter.run_workspace_setup_script(reason="files_changed", timeout=60)

    assert (result.exit_code, result.stdout, result.exec_failed) == (3, "boom", False)


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["bogus", "", "new_container; rm -rf /"])
async def test_run_workspace_setup_script_unknown_reason_raises(
    make_adapter, tmp_path, reason
):
    adapter, container = make_adapter(tmp_path)
    _write_workspace_file(tmp_path, "agent_env_setup.sh", "echo hi\n")

    with pytest.raises(ValueError):
        await adapter.run_workspace_setup_script(reason=reason, timeout=60)

    container.exec_run.assert_not_called()


@pytest.mark.anyio
async def test_clear_setup_marker_removes_the_marker_file(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)

    await adapter.clear_setup_marker()

    assert _exec_command(container) == "rm -f /var/lib/cinna/workspace_setup.fingerprint"


@pytest.mark.anyio
async def test_clear_setup_marker_never_raises(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.exec_run.side_effect = RuntimeError("no such container")

    await adapter.clear_setup_marker()  # exec failure is swallowed (best-effort)

    container.exec_run.return_value = SimpleNamespace(exit_code=1, output=b"denied")
    container.exec_run.side_effect = None
    await adapter.clear_setup_marker()


# --- get_container_id --------------------------------------------------------


@pytest.mark.anyio
async def test_get_container_id_returns_the_container_id(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)
    container.id = "abc123"

    assert await adapter.get_container_id() == "abc123"
    adapter.docker_client.containers.get.assert_called_once_with(adapter.container_name)


@pytest.mark.anyio
async def test_get_container_id_is_none_when_container_not_found(make_adapter, tmp_path):
    import docker

    adapter, _ = make_adapter(tmp_path)
    adapter.docker_client.containers.get.side_effect = docker.errors.NotFound("gone")

    assert await adapter.get_container_id() is None


@pytest.mark.anyio
async def test_get_container_id_is_none_on_any_other_error(make_adapter, tmp_path):
    adapter, _ = make_adapter(tmp_path)
    adapter.docker_client.containers.get.side_effect = RuntimeError("daemon down")

    assert await adapter.get_container_id() is None


# --- execute_command(with_agent_token=True) ----------------------------------


@pytest.mark.anyio
async def test_execute_command_with_agent_token_passes_command_as_argv(
    make_adapter, tmp_path
):
    adapter, container = make_adapter(tmp_path)

    await adapter.execute_command("echo 'a b'\nexit 3", timeout=7, with_agent_token=True)

    cmd = container.exec_run.call_args.kwargs["cmd"]
    assert cmd[:5] == ["timeout", "--kill-after=10s", "7", "sh", "-c"]
    script = cmd[5]
    assert "AGENT_AUTH_TOKEN_FILE" in script  # only the path variable is referenced
    assert cmd[6:] == ["sh", "echo 'a b'\nexit 3"]
    assert "echo" not in script  # user command is not concatenated into the script


@pytest.mark.anyio
async def test_execute_command_default_has_no_token_prelude(make_adapter, tmp_path):
    adapter, container = make_adapter(tmp_path)

    await adapter.execute_command("echo hi")

    cmd = container.exec_run.call_args.kwargs["cmd"]
    assert "AGENT_AUTH_TOKEN" not in " ".join(cmd)


@pytest.mark.anyio
async def test_token_prelude_exports_token_and_keeps_exit_code(make_adapter, tmp_path):
    """Run the real argv tail under a local ``sh`` against a temp token file."""
    import os
    import subprocess

    adapter, container = make_adapter(tmp_path)
    await adapter.execute_command(
        'printf "%s|%s" "$AGENT_AUTH_TOKEN" "$#"\necho "q u"; exit 5',
        with_agent_token=True,
    )
    argv = container.exec_run.call_args.kwargs["cmd"][3:]  # drop "timeout ..."

    token_file = tmp_path / "token"
    token_file.write_text("s3cret-token")
    env = {**os.environ, "AGENT_AUTH_TOKEN_FILE": str(token_file)}
    env.pop("AGENT_AUTH_TOKEN", None)
    proc = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert proc.returncode == 5
    assert proc.stdout.startswith("s3cret-token|0")
    assert "q u" in proc.stdout

    # No token file: the command still runs, without the variable.
    env["AGENT_AUTH_TOKEN_FILE"] = str(tmp_path / "missing")
    proc = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert proc.returncode == 5
    assert proc.stdout.startswith("|0")


@pytest.mark.anyio
async def test_run_refresh_command_requests_agent_token(monkeypatch):
    from app.services.dashboards.component_service import ComponentService

    monkeypatch.setattr(
        "app.services.agents.cli_commands_service.CLICommandsService.get_cached_commands",
        staticmethod(lambda env: [SimpleNamespace(name="refresh", command="echo hi")]),
    )
    calls: list[dict] = []

    class _Adapter:
        async def execute_command(self, command, timeout=60, with_agent_token=False):
            calls.append({"command": command, "with_agent_token": with_agent_token})
            return SimpleNamespace(exit_code=0)

    err = await ComponentService.run_refresh_command(
        SimpleNamespace(id=uuid.uuid4()), _Adapter(), "/run:refresh"
    )

    assert err is None
    assert calls == [{"command": "echo hi", "with_agent_token": True}]
