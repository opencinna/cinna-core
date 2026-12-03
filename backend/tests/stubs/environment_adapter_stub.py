"""
Test adapter for EnvironmentAdapter.

Follows the email stubs pattern (StubSMTPConnector.sent_emails, StubIMAPConnector.connect_calls).
Implements all abstract methods and Docker-specific methods used by lifecycle manager.
Tracks all interactions for test assertions.
"""
from pathlib import Path
from typing import AsyncIterator
from datetime import datetime, UTC

from app.services.environments.adapters.base import (
    EndpointUnsupportedError,
    EnvironmentAdapter,
    EnvInitConfig,
    File,
    MessageRequest,
    MessageResponse,
    HealthResponse,
    CommandResult,
)


class EnvironmentTestAdapter(EnvironmentAdapter):
    """Stub adapter that tracks calls instead of performing real operations."""

    def __init__(self, **kwargs):
        self._status = "stopped"
        self.initialize_calls: list[EnvInitConfig] = []
        self.start_calls: int = 0
        self.stop_calls: int = 0
        self.restart_calls: int = 0
        self.delete_calls: int = 0
        self.rebuild_calls: list[dict] = []
        self.prompts_set: dict = {}
        # Per-field mtimes (float POSIX timestamps) returned by get_agent_prompts.
        # Set this in tests to simulate env-side logical clocks for LWW decisions.
        self.prompt_mtimes: dict[str, float | None] = {}
        self.credentials_set: list = []
        self.plugins_set: dict = {}
        self.handover_config_set: dict = {}
        self.config_set: dict = {}
        self.uploaded_files: list[File] = []
        self.agent_api_proxy_calls: list[dict] = []
        # env-core routes this container does NOT have — the shape of a
        # container whose ``/app/core`` was copied from the template before
        # the route existed. Add "/config/skills" or "/config/plugins" to
        # simulate a pre-feature container: the adapter then raises
        # ``EndpointUnsupportedError``, exactly as the Docker adapter does on a
        # 404, rather than a generic failure (which is a DIFFERENT condition
        # with a different remedy — see tests/unit/
        # test_adapter_endpoint_unsupported.py).
        self.unsupported_endpoints: set[str] = set()
        # Opt-in: when True, get_container() reports a container after the
        # first start() until delete()/rebuild(), so a second start takes the
        # existing-container path (fingerprint check instead of forced setup).
        self.persistent_container = False
        self._container_created = False
        # Container id reported by get_container_id(). Stable by default, so
        # start/activate see the same container before and after start();
        # None after delete()/rebuild() until the next start() creates one.
        self._container_seq = 1
        self._container_id: str | None = "stub-container-1"
        # Opt-in: when True, every start() replaces the container (new id,
        # in-container setup marker lost), like ``docker compose up``
        # recreating a container whose config changed.
        self.replace_container_on_start = False
        # In-container workspace setup marker; cleared with the container.
        self.setup_marker: str | None = None
        # Order of setup steps run: "apt", "pip", "script".
        self.install_calls: list[str] = []
        # Returned by run_workspace_setup_script; None = no script present.
        self.setup_script_result: CommandResult | None = None
        # Audit output capture (get_logs_window): calls made, and the text
        # returned (set to None to simulate a missing container).
        self.logs_window_calls: list[dict] = []
        self.logs_window_output: str | None = (
            "2026-01-01T00:00:00.000000000Z stub container output\n"
        )

    def _require_endpoint(self, endpoint: str) -> None:
        if endpoint in getattr(self, "unsupported_endpoints", ()):
            raise EndpointUnsupportedError(endpoint)

    # --- Lifecycle ---

    async def initialize(self, config: EnvInitConfig) -> bool:
        self.initialize_calls.append(config)
        return True

    async def start(self) -> bool:
        self._status = "running"
        self.start_calls += 1
        if self.replace_container_on_start:
            self._remove_container()
        if self._container_id is None:
            self._container_seq += 1
            self._container_id = f"stub-container-{self._container_seq}"
        self._container_created = True
        return True

    async def stop(self) -> bool:
        self._status = "stopped"
        self.stop_calls += 1
        return True

    async def restart(self) -> bool:
        self._status = "running"
        self.restart_calls += 1
        return True

    async def delete(self) -> bool:
        self._status = "stopped"
        self.delete_calls += 1
        self._remove_container()
        return True

    def _remove_container(self) -> None:
        """Mirror container removal: the in-container marker goes with it."""
        self._container_created = False
        self._container_id = None
        self.setup_marker = None

    async def health_check(self) -> HealthResponse:
        return HealthResponse(
            status="healthy", uptime=0, timestamp=datetime.now(UTC)
        )

    async def get_status(self) -> str:
        return self._status

    async def rebuild(
        self,
        template_dir: Path,
        template_core_dir: Path,
        rebuild_overwrite_files: list[str],
        was_running: bool,
    ) -> bool:
        self.rebuild_calls.append({
            "template_dir": template_dir,
            "template_core_dir": template_core_dir,
            "rebuild_overwrite_files": rebuild_overwrite_files,
            "was_running": was_running,
        })
        self._remove_container()
        # Mirror the real DockerEnvironmentAdapter: when the container was
        # running before the rebuild, it is started again afterwards. Without
        # this, get_status() stays "stopped" through the post-rebuild
        # _setup_new_container, so the lifecycle's container-liveness probe
        # (is_container_running) wrongly treats a setup-step failure on a
        # live container as an offline container and re-raises instead of
        # entering critical state.
        if was_running:
            self._status = "running"
        return True

    # --- Configuration ---

    async def get_agent_prompts(self) -> dict:
        base = self.prompts_set or {
            "workflow_prompt": None,
            "entrypoint_prompt": None,
            "refiner_prompt": None,
        }
        result = dict(base)
        # Include mtimes dict so the reconcile orchestrator can use env-side
        # logical clocks for LWW decisions. An empty dict is fine (all fields
        # will get env_ts=None, which is treated as MIN timestamp).
        result["mtimes"] = dict(self.prompt_mtimes)
        return result

    async def set_agent_prompts(
        self,
        workflow_prompt: str | None = None,
        entrypoint_prompt: str | None = None,
        refiner_prompt: str | None = None,
    ) -> bool:
        if workflow_prompt is not None:
            self.prompts_set["workflow_prompt"] = workflow_prompt
        if entrypoint_prompt is not None:
            self.prompts_set["entrypoint_prompt"] = entrypoint_prompt
        if refiner_prompt is not None:
            self.prompts_set["refiner_prompt"] = refiner_prompt
        return True

    async def set_agent_handover_config(
        self, handovers: list[dict], handover_prompt: str
    ) -> bool:
        self.handover_config_set = {
            "handovers": handovers,
            "handover_prompt": handover_prompt,
        }
        return True

    async def set_config(self, config: dict) -> bool:
        self.config_set.update(config)
        return True

    async def set_credentials(self, credentials: list[dict]) -> bool:
        self.credentials_set = credentials
        return True

    async def set_plugins(self, manifest: dict) -> list[dict]:
        # New contract: returns a per-plugin install result list. The stub
        # reports every manifest entry as installed (no real git fetch).
        self._require_endpoint("/config/plugins")
        self.plugins_set = manifest
        results = []
        for entry in (manifest.get("plugins") or []):
            results.append({
                "marketplace_name": entry.get("marketplace_name", ""),
                "plugin_name": entry.get("plugin_name", ""),
                "source": entry.get("source", "marketplace"),
                "status": "installed",
                "error_message": None,
            })
        return results

    async def get_plugins_settings(self) -> dict:
        return {}

    async def get_skills_index(self) -> dict:
        # Scenario tests set ``skills_index`` to drive the skills cache; the
        # default is "the agent has no skills", which is the shape an agent
        # with no ``skills/`` folder produces.
        self._require_endpoint("/config/skills")
        return getattr(self, "skills_index", None) or {
            "hash": "",
            "skills": [],
            "errors": [],
        }

    async def get_runtime_manifest(self) -> dict:
        # Scenario tests set ``runtime_manifest`` to drive version recording;
        # the default is a core with no manifest file and no engine binaries
        # found (every value None), so nothing is invented.
        self._require_endpoint("/runtime/manifest")
        return getattr(self, "runtime_manifest", None) or {
            "manifest": None,
            "live": {
                "opencode": None,
                "claude_code_cli": None,
                "claude_agent_sdk": None,
                "env_core": None,
            },
        }

    async def set_mcp_servers(self, manifest: dict) -> bool:
        # Capture the per-mode MCP-provider manifest pushed by the lifecycle
        # so scenario tests can assert what reached the (stubbed) container.
        self.mcp_servers_set = manifest
        return True

    # --- File Operations ---

    async def upload_file(self, file: File) -> bool:
        self.uploaded_files.append(file)
        return True

    async def download_file(self, path: str) -> File:
        return File(path=path, content=b"")

    async def list_files(self, path: str = "/") -> list[str]:
        return []

    async def delete_file(self, path: str) -> bool:
        return True

    async def get_workspace_tree(self) -> dict:
        return {}

    async def download_workspace_item(self, path: str) -> AsyncIterator[bytes]:
        yield b""

    # Content keyed by path; set in tests to simulate STATUS.md presence.
    workspace_files: dict[str, bytes] = {}
    # Optional Content-Type per path, as the env server sends it: a folder
    # arrives as a zip with "application/zip", a file as
    # "application/octet-stream" (the default when unset).
    workspace_content_types: dict[str, str] = {}
    # What an artifact-mode folder zip reports as left out (X-Cinna-Skipped);
    # a path absent here behaves like an env that sends no report.
    workspace_skipped: dict[str, list[str]] = {}
    # Paths the env server refuses in artifact mode (400 → ValueError with this detail).
    workspace_artifact_errors: dict[str, str] = {}

    async def fetch_workspace_item_with_meta(self, path: str):
        from app.services.environments.adapters.base import WorkspaceItemMeta
        content = self.workspace_files.get(path)
        if content is None:
            async def _empty():
                return
                yield  # pragma: no cover
            return WorkspaceItemMeta(exists=False), _empty()

        async def _stream(data: bytes):
            yield data

        from datetime import datetime, UTC
        return WorkspaceItemMeta(
            exists=True,
            size=len(content),
            modified_at=datetime.now(UTC),
            content_type=self.workspace_content_types.get(path, "application/octet-stream"),
        ), _stream(content)

    async def fetch_workspace_item_for_artifact(self, path: str):
        if path in self.workspace_artifact_errors:
            raise ValueError(self.workspace_artifact_errors[path])
        meta, stream = await self.fetch_workspace_item_with_meta(path)
        if meta.exists and path in self.workspace_skipped:
            meta = meta.model_copy(update={"skipped": list(self.workspace_skipped[path])})
        return meta, stream

    # --- Messages ---

    async def send_message(self, request: MessageRequest) -> MessageResponse:
        return MessageResponse(response="stub response")

    async def stream_message(self, request: MessageRequest) -> AsyncIterator[str]:
        async def _stream():
            yield "stub response"
        return _stream()

    # --- Commands ---

    async def execute_command(
        self, command: str, timeout: int = 60, with_agent_token: bool = False
    ) -> CommandResult:
        return CommandResult(exit_code=0, stdout="", stderr="")

    # --- Logs ---

    async def get_logs(
        self, lines: int = 100, follow: bool = False
    ) -> list[str] | AsyncIterator[str]:
        return []

    async def get_logs_window(
        self, since: datetime | None, until: datetime | None, tail: int
    ) -> str | None:
        """Canned container output for the audit capture; records each call."""
        self.logs_window_calls.append({"since": since, "until": until, "tail": tail})
        return self.logs_window_output

    # --- User File Upload ---

    async def upload_file_to_agent_env(self, filename: str, content: bytes) -> dict:
        return {"path": f"./uploads/{filename}", "filename": filename, "size": len(content)}

    async def upload_files_to_agent_env(
        self, files: list[tuple[str, bytes]]
    ) -> list[dict]:
        return [
            {"path": f"./uploads/{name}", "filename": name, "size": len(data)}
            for name, data in files
        ]

    # --- Docker-specific (used by lifecycle manager) ---

    def get_container(self):
        """Used by _container_exists. Returns None = no container, unless
        ``persistent_container`` is set and start() has run since the last
        delete()/rebuild()."""
        if self.persistent_container and self._container_created:
            return object()
        return None

    async def get_container_id(self) -> str | None:
        return self._container_id

    async def install_custom_packages(self, timeout: int | None = None) -> bool:
        self.install_calls.append("pip")
        return True

    async def install_system_packages(self, timeout: int | None = None) -> bool:
        self.install_calls.append("apt")
        return True

    async def read_setup_marker(self) -> str | None:
        return self.setup_marker

    async def clear_setup_marker(self) -> None:
        self.setup_marker = None

    async def write_setup_marker(self, fingerprint: str) -> None:
        self.setup_marker = fingerprint

    async def run_workspace_setup_script(
        self, *, reason: str, timeout: int
    ) -> CommandResult | None:
        self.install_calls.append("script")
        return self.setup_script_result

    # --- Webapp ---

    webapp_has_index: bool = True

    async def get_webapp_status(self) -> dict:
        return {
            "exists": self.webapp_has_index,
            "total_size_bytes": 1024 if self.webapp_has_index else 0,
            "file_count": 3 if self.webapp_has_index else 0,
            "has_index": self.webapp_has_index,
            "api_endpoints": ["get_data"] if self.webapp_has_index else [],
        }

    async def get_webapp_file(
        self,
        path: str,
        request_headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        if not self.webapp_has_index and path == "index.html":
            return 404, {"content-type": "application/json"}, b'{"detail":"File not found: index.html"}'
        if path == "index.html":
            return 200, {"content-type": "text/html", "cache-control": "no-cache"}, b"<html>Hello</html>"
        return 200, {"content-type": "application/octet-stream", "cache-control": "no-cache"}, b"file content"

    async def call_webapp_api(
        self,
        endpoint: str,
        params: dict | None = None,
        timeout: int = 60,
    ) -> tuple[int, bytes]:
        import json
        return 200, json.dumps({"result": "ok", "endpoint": endpoint}).encode()

    # --- Dashboard components (env-core /dashboards/*) ---
    #
    # Scenario tests set these to drive the dashboards services:
    #   dashboard_components    — the ``components`` list ``/dashboards/components`` returns
    #   dashboard_files         — {(component, skill, path): (content_type, bytes)}
    #   dashboard_source_files  — {(component, skill): (content_type, bytes)}
    #   dashboard_run_results   — {(component, endpoint): body dict, or a callable
    #                              (params) -> body dict}; default ``{"ok": True,
    #                              "value": {"markdown": "ok"}}``
    # and read ``dashboard_run_calls`` to assert what ran (and with which params).
    # Add "/dashboards/components" or "/dashboards/run" to
    # ``unsupported_endpoints`` for a pre-feature container.

    async def list_dashboard_components(self) -> dict:
        self._require_endpoint("/dashboards/components")
        return {"components": list(getattr(self, "dashboard_components", None) or [])}

    async def read_dashboard_file(
        self, component: str, skill: str | None, path: str
    ) -> tuple[int, str | None, bytes]:
        files = getattr(self, "dashboard_files", None) or {}
        hit = files.get((component, skill, path))
        if hit is None:
            return 404, "application/json", b'{"detail":"Not found"}'
        return 200, hit[0], hit[1]

    async def run_dashboard_endpoint(
        self,
        component: str,
        skill: str | None,
        endpoint: str,
        params: dict,
        timeout: int | None = None,
    ) -> dict:
        self._require_endpoint("/dashboards/run")
        if not hasattr(self, "dashboard_run_calls"):
            self.dashboard_run_calls = []
        self.dashboard_run_calls.append(
            {"component": component, "skill": skill, "endpoint": endpoint, "params": dict(params)}
        )
        results = getattr(self, "dashboard_run_results", None) or {}
        result = results.get((component, endpoint))
        if result is None:
            return {"ok": True, "value": {"markdown": "ok"}}
        return result(params) if callable(result) else result

    async def read_dashboard_source_file(
        self, component: str, skill: str | None
    ) -> tuple[int, str | None, bytes]:
        files = getattr(self, "dashboard_source_files", None) or {}
        hit = files.get((component, skill))
        if hit is None:
            return 404, "application/json", b'{"detail":"Not found"}'
        return 200, hit[0], hit[1]

    # --- Agent REST API (cinna_api) ---

    agent_api_state: str = "running"
    agent_api_spec: dict | None = None

    async def get_agent_api_status(self) -> dict:
        return {
            "state": self.agent_api_state,
            "child_running": self.agent_api_state == "running",
            "has_app": True,
            "spec_available": self.agent_api_spec is not None or self.agent_api_state == "running",
            "last_error": None,
            "policy": {"read_only": True, "expose_spec": True},
        }

    async def get_agent_api_spec(self) -> dict:
        if self.agent_api_spec is not None:
            return self.agent_api_spec
        return {
            "openapi": "3.1.0",
            "info": {"title": "Agent API", "version": "1.0.0"},
            "paths": {},
        }

    async def proxy_agent_api(
        self,
        method: str,
        path: str,
        headers: dict | None = None,
        body: bytes | None = None,
        stream: bool = False,
        timeout: float = 60.0,
        query_string: str | None = None,
    ):
        import json
        self.agent_api_proxy_calls.append(
            {
                "method": method,
                "path": path,
                "body": body,
                "headers": headers,
                "query_string": query_string,
            }
        )
        payload = json.dumps(
            {"ok": True, "method": method, "path": path, "query_string": query_string}
        ).encode()

        # Honor the stream flag exactly like the real adapter: buffered bytes
        # when stream=False, an async byte iterator when stream=True.
        if not stream:
            return 200, {"content-type": "application/json"}, payload

        async def _stream():
            yield payload

        return 200, {"content-type": "application/json"}, _stream()
