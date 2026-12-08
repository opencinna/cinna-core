import contextlib
import json
import os
import re
import asyncio
import httpx
import logging
from pathlib import Path
from typing import AsyncIterator
from uuid import UUID
from datetime import UTC, datetime
import docker
from docker.models.containers import Container

from .base import (
    EndpointUnsupportedError,
    EnvironmentAdapter,
    LocalFilesAccessInterface,
    EnvInitConfig,
    File,
    WorkspaceItemMeta,
    MessageRequest,
    MessageResponse,
    HealthResponse,
    CommandResult,
)

from app.core.config import settings
from app.services.environments.workspace_setup import (
    AGENT_ENV_SETUP_SCRIPT,
    OUTPUT_TAIL_BYTES,
    SETUP_LOG_REL,
    SETUP_MARKER_PATH,
    SETUP_REASONS,
    WORKSPACE_REQUIREMENTS_FILE,
    WORKSPACE_SYSTEM_PACKAGES_FILE,
    read_setup_input,
    setup_input_present,
    tail_output,
)

logger = logging.getLogger(__name__)

# Every compose call works on a local image and one container (up, stop, down).
COMPOSE_TIMEOUT_SECONDS = 300
COMPOSE_TERMINATE_GRACE_SECONDS = 10

# A setup fingerprint: sha256 hex, as written by compute_setup_fingerprint.
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")

# Shell prelude for ``execute_command(with_agent_token=True)``: takes the user
# command from ``$1`` (then clears the positional args so the command sees none)
# and exports the token from the mounted file. Only the file path variable is
# referenced; the token value is never part of any argv.
_AGENT_TOKEN_PRELUDE = (
    '__cinna_cmd="$1"; shift; '
    'if [ -n "$AGENT_AUTH_TOKEN_FILE" ] && [ -r "$AGENT_AUTH_TOKEN_FILE" ]; then '
    'AGENT_AUTH_TOKEN="$(cat "$AGENT_AUTH_TOKEN_FILE")"; export AGENT_AUTH_TOKEN; fi'
)

# One apt package token: name with optional =version / :arch. Allowlist, since
# the list is interpolated into ``sh -c``; must not start with "-" (option).
# "/" allows target-release syntax (``pkg/bookworm-backports``).
_APT_PACKAGE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+:=~_/-]*$")

# Size cap for the workspace package list files read on the host.
_MAX_LIST_FILE_BYTES = 1048576


async def _empty_async_iter() -> AsyncIterator[str]:
    """An async generator that yields nothing — used as a logs-follow fallback."""
    return
    yield ""  # pragma: no cover - makes this a generator


def _pick_response_headers(response: httpx.Response, names: tuple[str, ...]) -> dict[str, str]:
    """The named headers of ``response``, for a body httpx has decoded.

    Content-Length is left out of a compressed response: it counts the
    compressed bytes, not the decoded ones we pass on.
    """
    return {
        name: response.headers[name]
        for name in names
        if name in response.headers
        and not (name == "content-length" and "content-encoding" in response.headers)
    }


def _error_detail(body: bytes) -> str | None:
    """The env server's ``{"detail": ...}`` message, if it sent one."""
    try:
        detail = json.loads(body).get("detail")
    except (ValueError, AttributeError):
        return None
    return str(detail)[:500] if detail else None


def _parse_skipped_header(raw: str | None) -> list[str] | None:
    """The env's ``X-Cinna-Skipped`` JSON list; None when absent or malformed."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, list):
        return None
    return [str(item) for item in value][:500]


class DockerEnvironmentAdapter(EnvironmentAdapter, LocalFilesAccessInterface):
    """
    Docker environment adapter using docker-compose.

    This adapter manages Docker containers via docker-compose CLI and Docker SDK.
    """

    def __init__(
        self,
        env_id: UUID,
        env_dir: Path,
        port: int,
        container_name: str | None = None,
        auth_token: str | None = None
    ):
        """
        Initialize Docker adapter.

        Args:
            env_id: Environment UUID
            env_dir: Path to environment directory (contains docker-compose.yml)
            port: Port number the agent's FastAPI server listens on inside the container
            container_name: Container name (defaults to agent-{env_id})
            auth_token: Authentication token for agent API calls
        """
        self.env_id = env_id
        self.env_dir = env_dir
        self.port = port
        self.container_name = container_name or f"agent-{env_id}"
        self.auth_token = auth_token

        # Use container name and port for network communication over agent-bridge
        self.base_url = f"http://{self.container_name}:{port}"

        # Docker client
        self.docker_client = docker.from_env()

    async def initialize(self, config: EnvInitConfig) -> bool:
        """
        Validate environment directory and compose configuration.

        Image build is handled by TemplateImageService before this is called.
        This method is kept for interface compatibility but no longer builds an image —
        all environments sharing the same template reuse a single shared image tagged
        by the hash of the template's build inputs (Dockerfile + pyproject.toml + uv.lock).
        """
        logger.info(f"Validating Docker environment: env_dir={self.env_dir}, env_id={self.env_id}")

        # Verify directory exists
        if not self.env_dir.exists():
            raise FileNotFoundError(f"Environment directory not found: {self.env_dir}")

        # Verify docker-compose.yml exists
        compose_file = self.env_dir / "docker-compose.yml"
        logger.debug(f"Checking for docker-compose.yml at {compose_file}")
        if not compose_file.exists():
            raise FileNotFoundError(f"docker-compose.yml not found in {self.env_dir}")

        logger.info(f"Environment {self.env_id} validated successfully")
        return True

    async def start(self) -> bool:
        """
        Start environment using docker-compose up.

        This only starts the container and waits for health check.
        Package installation and other setup should be handled by the lifecycle manager.

        A stopped container whose network was recreated can never start again,
        so it is removed first and ``up`` creates a new one (see
        ``_remove_container_with_stale_network``).
        """
        logger.info(f"Starting container {self.container_name} (env_id={self.env_id})")
        await asyncio.to_thread(self._remove_container_with_stale_network)
        await self._run_compose_command(["up", "-d"])
        logger.info(f"Container {self.container_name} started, waiting for health check")

        # Wait for container to be healthy
        max_wait = 120  # seconds - increased for Docker health check timing
        waited = 0
        check_interval = 2

        while waited < max_wait:
            try:
                logger.debug(f"Health check attempt for {self.container_name} (waited: {waited}s/{max_wait}s)")
                health = await self.health_check()
                logger.debug(f"Health check response: status={health.status}, message={health.message}")

                if health.status == "healthy":
                    logger.info(f"Container {self.container_name} is healthy after {waited}s")
                    return True
                else:
                    logger.debug(f"Container {self.container_name} not yet healthy: {health.message}")

            except Exception as e:
                logger.debug(f"Health check exception for {self.container_name}: {type(e).__name__}: {e}")

            await asyncio.sleep(check_interval)
            waited += check_interval

        # Timeout - get final diagnostics
        logger.error(f"Container {self.container_name} health check timeout after {max_wait}s")
        try:
            final_health = await self.health_check()
            logger.error(f"Final health status: {final_health.status}, message: {final_health.message}")
        except Exception as e:
            logger.error(f"Final health check failed: {type(e).__name__}: {e}")

        raise TimeoutError(f"Container {self.container_name} did not become healthy within {max_wait}s")

    async def stop(self) -> bool:
        """Stop environment using docker-compose stop."""
        await self._run_compose_command(["stop"])
        return True

    async def delete(self) -> bool:
        """
        Delete environment and all associated resources.

        This removes:
        - Container
        - Volumes
        - Networks
        - Orphaned containers

        A successful ``down`` is not trusted: it misses a container that a killed
        ``up`` is still creating. Raises when the container may still be there
        after removing it by name.
        """
        if (self.env_dir / "docker-compose.yml").exists():
            try:
                logger.info(f"Deleting container {self.container_name} and all resources")
                # Use -v to remove volumes and --remove-orphans to clean up any orphaned containers
                await self._run_compose_command(["down", "-v", "--remove-orphans"])
            except Exception as e:
                logger.warning(f"docker-compose down failed for {self.container_name}: {e}")
        else:
            # The build never wrote the compose file (deleted mid-build, or a
            # half-removed instance dir): there is nothing for compose to take
            # down, and a container exists only in odd partial states.
            logger.info(f"No docker-compose.yml for {self.container_name}")
        await asyncio.to_thread(self._force_remove_container)
        logger.info(f"Container {self.container_name} deleted successfully")
        return True

    def _force_remove_container(self) -> None:
        """Remove the container by name and check that it is gone. Blocking."""
        container = self.get_container()
        if container is None:
            return
        try:
            container.remove(force=True, v=True)
        except Exception as e:
            logger.warning(f"Removing container {self.container_name} failed: {e}")
        if self.get_container() is not None:
            raise RuntimeError(f"Container {self.container_name} still exists")

    async def restart(self) -> bool:
        """Restart environment."""
        await self.stop()
        await self.start()
        return True

    async def rebuild(
        self,
        template_dir: Path,
        template_core_dir: Path,
        rebuild_overwrite_files: list[str],
        was_running: bool
    ) -> bool:
        """
        Rebuild environment with updated core files and knowledge base.

        Args:
            template_dir: Path to template root directory
            template_core_dir: Path to template's core directory
            rebuild_overwrite_files: List of template root files to overwrite in instance
            was_running: Whether container was running before rebuild

        Returns:
            True if rebuild successful

        Process:
        1. Container should already be stopped
        2. Remove old container (docker-compose down)
        3. Overwrite infrastructure files from template (docker-compose.template.yml only)
        4. Update core files from template
        5. Update knowledge files from template (add/update only, preserve user-created files)
        6. Start container if it was running before — uses the shared template image already
           built by TemplateImageService (called from the lifecycle manager before this method)
        """
        logger.info(f"Rebuilding environment {self.env_id}")

        # Verify container is stopped
        status = await self.get_status()
        if status == "running":
            raise RuntimeError("Container must be stopped before rebuilding")

        # Remove old container so new one will be created from new image
        # Use 'down' without -v to keep volumes (workspace data)
        logger.info(f"Removing old container {self.container_name}")
        await self._run_compose_command(["down"])
        logger.debug(f"Old container removed")

        # Overwrite infrastructure files from template
        import shutil
        logger.info(f"Overwriting infrastructure files from template: {rebuild_overwrite_files}")
        for filename in rebuild_overwrite_files:
            src_file = template_dir / filename
            dst_file = self.env_dir / filename
            if src_file.exists():
                await asyncio.to_thread(shutil.copy2, src_file, dst_file)
                logger.debug(f"Overwrote {filename} from template")
            else:
                logger.warning(f"Template file not found, skipping: {src_file}")

        # Update core files from template
        logger.info(f"Updating core files from template: {template_core_dir}")
        instance_core_dir = self.env_dir / "app" / "core"

        # Remove old core files
        if instance_core_dir.exists():
            await asyncio.to_thread(shutil.rmtree, instance_core_dir)
            logger.debug(f"Removed old core directory: {instance_core_dir}")

        # Copy new core files
        await asyncio.to_thread(
            shutil.copytree,
            template_core_dir,
            instance_core_dir,
            dirs_exist_ok=True
        )
        # Platform protocol files (tasks schema, cinna-tasks skill) from the kit;
        # template_core_dir is <templates>/app_core_base/core.
        from app.services.environments.platform_protocol_files import install_platform_protocol
        await asyncio.to_thread(
            install_platform_protocol, instance_core_dir, template_core_dir.parents[1],
        )
        logger.info(f"Core files updated from template")

        # Update knowledge files from template (add/update only, don't delete)
        template_knowledge_dir = template_dir / "app" / "workspace" / "knowledge"
        instance_knowledge_dir = self.env_dir / "app" / "workspace" / "knowledge"

        if template_knowledge_dir.exists():
            logger.info(f"Updating knowledge files from template: {template_knowledge_dir}")

            # Ensure knowledge directory exists in instance
            instance_knowledge_dir.mkdir(parents=True, exist_ok=True)

            # Copy all knowledge files from template (add/update, preserve user-created files)
            await asyncio.to_thread(
                shutil.copytree,
                template_knowledge_dir,
                instance_knowledge_dir,
                dirs_exist_ok=True
            )
            logger.info(f"Knowledge files updated from template")
        else:
            logger.debug(f"No knowledge directory in template: {template_knowledge_dir}")

        # Note: Docker image build is handled by TemplateImageService (called from the
        # lifecycle manager before adapter.rebuild()). The shared per-template image is
        # already present locally; docker-compose up will use it directly.

        # Start container if it was running before
        if was_running:
            logger.info(f"Starting container {self.container_name} after rebuild")
            await self.start()

        return True

    def _get_headers(self) -> dict:
        """Get HTTP headers with auth token."""
        headers = {}
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        return headers

    async def health_check(self) -> HealthResponse:
        """Check container health via HTTP endpoint."""
        health_url = f"{self.base_url}/health"
        headers = self._get_headers()

        logger.debug(f"Health check: GET {health_url}, headers={list(headers.keys())}")

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    health_url,
                    headers=headers,
                    timeout=5.0
                )

                logger.debug(f"Health check response: status_code={response.status_code}")

                if response.status_code == 200:
                    data = response.json()
                    logger.debug(f"Health check data: {data}")
                    return HealthResponse(
                        status="healthy",
                        uptime=data.get("uptime", 0),
                        message=data.get("message"),
                        timestamp=data.get("timestamp")
                    )
                else:
                    response_text = response.text[:200] if response.text else ""
                    logger.warning(f"Health check HTTP {response.status_code}: {response_text}")
                    return HealthResponse(
                        status="unhealthy",
                        uptime=0,
                        message=f"HTTP {response.status_code}: {response_text}",
                        timestamp=datetime.now(UTC)
                    )
        except httpx.ConnectError as e:
            logger.debug(f"Health check connection error: {e}")
            return HealthResponse(
                status="unhealthy",
                uptime=0,
                message=f"Connection error: {e}",
                timestamp=datetime.now(UTC)
            )
        except httpx.TimeoutException as e:
            logger.debug(f"Health check timeout: {e}")
            return HealthResponse(
                status="unhealthy",
                uptime=0,
                message=f"Timeout: {e}",
                timestamp=datetime.now(UTC)
            )
        except Exception as e:
            logger.warning(f"Health check unexpected error: {type(e).__name__}: {e}")
            return HealthResponse(
                status="unhealthy",
                uptime=0,
                message=f"{type(e).__name__}: {e}",
                timestamp=datetime.now(UTC)
            )

    async def get_runtime_manifest(self) -> dict:
        """Fetch ``GET /runtime/manifest`` from env-core.

        A 404 is a core that predates the route
        (:class:`EndpointUnsupportedError`); anything else that fails raises a
        plain exception. The caller never invents values from a failed read.
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/runtime/manifest",
                    headers=self._get_headers(),
                    timeout=10.0,
                )
                response.raise_for_status()
                data = response.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                raise EndpointUnsupportedError("/runtime/manifest") from e
            raise Exception(f"Failed to get runtime manifest: {e}") from e
        except httpx.HTTPError as e:
            raise Exception(f"Failed to get runtime manifest: {e}") from e
        except ValueError as e:
            raise Exception(f"Runtime manifest is not JSON: {e}") from e
        if not isinstance(data, dict):
            raise Exception("Runtime manifest response is not an object")
        return data

    async def get_status(self) -> str:
        """
        Get container status.

        Returns:
            "stopped" | "starting" | "running" | "error"
        """
        try:
            container = self.docker_client.containers.get(self.container_name)
            status = container.status

            if status == "running":
                # Check if actually healthy
                health = await self.health_check()
                if health.status == "healthy":
                    return "running"
                else:
                    return "starting"
            elif status == "exited":
                return "stopped"
            elif status == "created":
                return "starting"
            else:
                return "error"
        except docker.errors.NotFound:
            return "stopped"
        except Exception:
            return "error"

    async def get_agent_prompts(self) -> dict[str, object]:
        """
        Get agent prompts from docs files, plus per-file mtimes.

        Returns:
            Dictionary with 'workflow_prompt', 'entrypoint_prompt', and
            'refiner_prompt' content keys, and a 'mtimes' dict keyed by the same
            field names (POSIX mtime floats, or None when the file is missing or
            the env-core predates mtime reporting).
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/config/agent-prompts",
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                data = response.json()
                # Per-file mtimes are additive/optional: older env-cores omit
                # the *_mtime keys, in which case they read as None here.
                mtimes: dict[str, float | None] = {
                    "workflow_prompt": data.get("workflow_prompt_mtime"),
                    "entrypoint_prompt": data.get("entrypoint_prompt_mtime"),
                    "refiner_prompt": data.get("refiner_prompt_mtime"),
                }
                return {
                    "workflow_prompt": data.get("workflow_prompt"),
                    "entrypoint_prompt": data.get("entrypoint_prompt"),
                    "refiner_prompt": data.get("refiner_prompt"),
                    "mtimes": mtimes,
                }
        except httpx.HTTPError as e:
            logger.error(f"Failed to get agent prompts: {e}")
            raise Exception(f"Failed to get agent prompts: {e}")

    async def set_agent_prompts(
        self,
        workflow_prompt: str | None = None,
        entrypoint_prompt: str | None = None,
        refiner_prompt: str | None = None
    ) -> bool:
        """
        Update agent prompts in docs files.

        Args:
            workflow_prompt: Content for docs/WORKFLOW_PROMPT.md (None to skip)
            entrypoint_prompt: Content for docs/ENTRYPOINT_PROMPT.md (None to skip)
            refiner_prompt: Content for docs/REFINER_PROMPT.md (None to skip)

        Returns:
            True if successful
        """
        try:
            payload = {}
            if workflow_prompt is not None:
                payload["workflow_prompt"] = workflow_prompt
            if entrypoint_prompt is not None:
                payload["entrypoint_prompt"] = entrypoint_prompt
            if refiner_prompt is not None:
                payload["refiner_prompt"] = refiner_prompt

            if not payload:
                return True  # Nothing to update

            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/config/agent-prompts",
                    json=payload,
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                return True
        except httpx.HTTPError as e:
            logger.error(f"Failed to set agent prompts: {e}")
            raise Exception(f"Failed to set agent prompts: {e}")

    async def set_agent_handover_config(self, handovers: list[dict], handover_prompt: str) -> bool:
        """
        Update agent handover configuration in JSON file.

        Args:
            handovers: List of handover configs with id, name, prompt fields
            handover_prompt: Instructions for handover tool usage in conversation mode

        Returns:
            True if successful
        """
        try:
            payload = {
                "handovers": handovers,
                "handover_prompt": handover_prompt
            }

            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/config/agent-handovers",
                    json=payload,
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                return True
        except httpx.HTTPError as e:
            logger.error(f"Failed to set agent handover config: {e}")
            raise Exception(f"Failed to set agent handover config: {e}")

    async def set_config(self, config: dict) -> bool:
        """Set config via HTTP API."""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/config/settings",
                    json=config,
                    headers=self._get_headers(),
                    timeout=10.0
                )
                return response.status_code == 200
        except Exception:
            return False

    async def set_credentials(self, credentials_data: dict) -> bool:
        """
        Update credentials in workspace via HTTP API.

        Args:
            credentials_data: Dictionary with keys:
                - credentials_json: List of credentials with full data
                - credentials_readme: Markdown content with redacted credentials

        Returns:
            True if successful
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/config/credentials",
                    json=credentials_data,
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                return True
        except httpx.HTTPError as e:
            logger.error(f"Failed to set credentials: {e}")
            raise Exception(f"Failed to set credentials: {e}")

    async def set_plugins(self, manifest: dict) -> list[dict]:
        """
        Push the plugin manifest and run the container install routine.

        The manifest carries git coordinates + per-mode flags (no file bytes).
        The agent-env writes ``plugins/manifest.json``, fetches/ensures plugin
        files at the pinned ref, regenerates ``settings.json``, and returns a
        per-plugin install result list.

        Args:
            manifest: ``{"plugins": [...], "allowed_tools": [...] | None}``.

        Returns:
            List of per-plugin result dicts
            (``{plugin_name, marketplace_name, source, status, error_message}``).

        Raises:
            Exception: Only on transport/endpoint failure — per-plugin install
            failures are returned as results, not raised.
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/config/plugins",
                    json=manifest,
                    headers=self._get_headers(),
                    # Container-side git clones can take a while; allow ample time.
                    timeout=300.0,
                )
                response.raise_for_status()
                body = response.json()
                return body.get("results", [])
        except httpx.HTTPStatusError as e:
            # Same reasoning as ``get_skills_index``: a 404 from a container
            # that answered is "your core predates this route", which only a
            # rebuild fixes. Every other status came from inside the endpoint.
            if e.response.status_code == 404:
                logger.info(
                    "plugin manifest unsupported on env %s (pre-feature /app/core)",
                    self.env_id,
                )
                raise EndpointUnsupportedError("/config/plugins") from e
            logger.error(f"Failed to set plugins: {e}")
            raise Exception(f"Failed to set plugins: {e}")
        except httpx.HTTPError as e:
            logger.error(f"Failed to set plugins: {e}")
            raise Exception(f"Failed to set plugins: {e}")

    async def set_mcp_servers(self, manifest: dict) -> bool:
        """
        Push the per-mode MCP-provider server manifest to the environment.

        Mirrors ``set_plugins``: the backend sends the per-mode manifest (no
        secrets beyond the bearer tokens that must reach the SDK transport) and
        the env-core persists it as the ``user_mcp.json`` baseline. The next
        session merges it into the SDK runtime config (RD-5). Live updates use
        this same route on credential change without a full config regen.

        Args:
            manifest: ``{"conversation": [entry...], "building": [entry...]}``.

        Returns:
            True if the manifest was persisted successfully.

        Raises:
            Exception: On transport/endpoint failure (caller treats it as
            non-blocking — MCP-provider sync must never break env start).
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/config/mcp-servers",
                    json=manifest,
                    headers=self._get_headers(),
                    timeout=10.0,
                )
                response.raise_for_status()
                return True
        except httpx.HTTPError as e:
            logger.error(f"Failed to set MCP servers: {e}")
            raise Exception(f"Failed to set MCP servers: {e}")

    async def get_plugins_settings(self) -> dict:
        """
        Get current plugins settings from environment.

        Returns:
            Current plugins settings dictionary
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/config/plugins/settings",
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to get plugins settings: {e}")
            raise Exception(f"Failed to get plugins settings: {e}")

    async def get_skills_index(self) -> dict:
        """Fetch the agent's skill index from env-core.

        A container built before this feature has no ``/config/skills`` route
        and answers 404. That is raised as
        :class:`~app.services.environments.adapters.base.EndpointUnsupportedError`
        rather than a flat exception, because it is the one failure here whose
        remedy is a *rebuild* — the cache service turns it into
        ``adapter_unsupported`` so the card and the CLI can say so. Collapsing
        it into the generic error is what made every surface tell the user to
        restart a container that could never grow the route.
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/config/skills",
                    headers=self._get_headers(),
                    timeout=15.0,
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            # Only 404 means "no such route". Any other status is a container
            # that HAS the endpoint and failed inside it — a rebuild is not the
            # fix for that, so it must not borrow the rebuild copy.
            if e.response.status_code == 404:
                logger.info(
                    "skills index unsupported on env %s (pre-feature /app/core)",
                    self.env_id,
                )
                raise EndpointUnsupportedError("/config/skills") from e
            logger.warning(f"Failed to get skills index: {e}")
            raise Exception(f"Failed to get skills index: {e}")
        except httpx.HTTPError as e:
            logger.warning(f"Failed to get skills index: {e}")
            raise Exception(f"Failed to get skills index: {e}")

    def get_local_workspace_file_path(self, relative_path: str) -> Path | None:
        """
        Return the absolute path to a workspace file on the local host filesystem.

        DockerEnvironmentAdapter mounts the workspace directory at
        ``{env_dir}/app/workspace/`` on the host, so files are directly accessible
        without starting the container.

        Args:
            relative_path: Relative path from workspace root (e.g., "files/data.csv").

        Returns:
            Absolute Path if the file exists within the workspace boundary, else None.
        """
        workspace_dir = self.env_dir / "app" / "workspace"
        # Reject obvious traversal sequences early
        if ".." in relative_path or relative_path.startswith("/"):
            logger.warning(f"Rejected path traversal attempt: {relative_path!r}")
            return None
        try:
            candidate = (workspace_dir / relative_path).resolve()
            workspace_resolved = workspace_dir.resolve()
            # Ensure resolved path is strictly inside workspace_dir
            if not str(candidate).startswith(str(workspace_resolved) + "/") and candidate != workspace_resolved:
                logger.warning(
                    f"Path {relative_path!r} resolved outside workspace: {candidate}"
                )
                return None
            if not candidate.exists() or not candidate.is_file():
                return None
            return candidate
        except Exception as e:
            logger.warning(f"Error resolving workspace path {relative_path!r}: {e}")
            return None

    def list_local_workspace_files(self, subfolder: str = "files") -> list[str]:
        """
        List files in a workspace subfolder on the local host filesystem.

        Args:
            subfolder: Subfolder within workspace (default: "files").

        Returns:
            Sorted list of relative paths from the subfolder root.
        """
        target_dir = self.env_dir / "app" / "workspace" / subfolder
        if not target_dir.exists() or not target_dir.is_dir():
            return []
        files = []
        for item in target_dir.rglob("*"):
            if item.is_file():
                files.append(str(item.relative_to(target_dir)))
        return sorted(files)

    async def upload_file(self, file: File) -> bool:
        """Upload file to container workspace via volume."""
        try:
            # Files are written to workspace/files directory
            file_path = self.env_dir / "app" / "workspace" / "files" / file.path
            file_path.parent.mkdir(parents=True, exist_ok=True)

            if isinstance(file.content, bytes):
                file_path.write_bytes(file.content)
            else:
                with open(file_path, 'wb') as f:
                    f.write(file.content.read())

            return True
        except Exception:
            return False

    async def download_file(self, path: str) -> File:
        """Download file from container workspace via volume."""
        file_path = self.env_dir / "app" / "workspace" / "files" / path

        if not file_path.exists():
            raise FileNotFoundError(f"File not found: {path}")

        return File(
            path=path,
            content=file_path.read_bytes(),
            metadata={"size": file_path.stat().st_size}
        )

    async def list_files(self, path: str = "/") -> list[str]:
        """List files in workspace."""
        base_path = self.env_dir / "app" / "workspace" / "files"
        target_path = base_path / path.lstrip("/")

        if not target_path.exists():
            return []

        files = []
        for item in target_path.rglob("*"):
            if item.is_file():
                rel_path = item.relative_to(base_path)
                files.append(str(rel_path))

        return files

    async def delete_file(self, path: str) -> bool:
        """Delete file from workspace."""
        file_path = self.env_dir / "app" / "workspace" / "files" / path

        try:
            if file_path.exists():
                file_path.unlink()
                return True
            return False
        except Exception:
            return False

    async def send_message(self, request: MessageRequest) -> MessageResponse:
        """Send message to agent via HTTP API."""
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{self.base_url}/chat",
                json=request.model_dump(),
                headers=self._get_headers(),
                timeout=120.0
            )

            if response.status_code == 200:
                data = response.json()
                return MessageResponse(**data)
            else:
                raise Exception(f"Agent returned {response.status_code}: {response.text}")

    async def stream_message(self, request: MessageRequest) -> AsyncIterator[str]:
        """Stream message response from agent."""
        async with httpx.AsyncClient() as client:
            async with client.stream(
                "POST",
                f"{self.base_url}/chat/stream",
                json=request.model_dump(),
                headers=self._get_headers(),
                timeout=120.0
            ) as response:
                async for chunk in response.aiter_text():
                    yield chunk

    async def execute_command(
        self, command: str, timeout: int = 60, with_agent_token: bool = False
    ) -> CommandResult:
        """Execute command in container.

        ``with_agent_token`` exports ``AGENT_AUTH_TOKEN`` to the command, read
        inside the container from the file named by ``AGENT_AUTH_TOKEN_FILE``;
        the token value never passes through this process or the exec argv.

        The command runs under coreutils ``timeout`` inside the container (exit
        124 when it fires, a normal result). The blocking Docker exec runs in a
        worker thread and is abandoned after ``timeout + 30`` s as a backstop.
        """
        if with_agent_token:
            # The user command is a separate argv element (``$1``), run via
            # ``eval``, so quoting, multi-line text and the exit code are
            # untouched by the prelude.
            cmd = [
                "timeout", "--kill-after=10s", str(timeout),
                "sh", "-c", f"{_AGENT_TOKEN_PRELUDE}; eval \"$__cinna_cmd\"", "sh", command,
            ]
        else:
            cmd = ["timeout", "--kill-after=10s", str(timeout), "sh", "-c", command]
        # Backstop only: if it fires, the worker thread stays blocked in
        # exec_run (possible only when the Docker daemon hangs). The
        # in-container ``timeout`` is what actually ends the process.
        outer_timeout = timeout + 30

        def _exec():
            container = self.docker_client.containers.get(self.container_name)
            return container.exec_run(cmd=cmd, stdout=True, stderr=True)

        try:
            result = await asyncio.wait_for(asyncio.to_thread(_exec), outer_timeout)
        except TimeoutError:
            return CommandResult(
                exit_code=124,
                stdout="",
                stderr=f"exec did not return within {outer_timeout} s",
                exec_failed=True,
            )
        except Exception as e:
            return CommandResult(exit_code=1, stdout="", stderr=str(e), exec_failed=True)

        return CommandResult(
            exit_code=result.exit_code if result.exit_code is not None else 1,
            stdout=result.output.decode("utf-8", errors="replace") if result.output else "",
            stderr="",
        )

    async def get_workspace_tree(self) -> dict:
        """
        Get workspace tree via HTTP proxy to agent-env.

        Returns:
            Dictionary with full workspace tree structure
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/workspace/tree",
                    headers=self._get_headers(),
                    timeout=30.0  # Tree building can take time for large workspaces
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to get workspace tree: {e}")
            raise Exception(f"Failed to get workspace tree: {e}")

    async def fetch_workspace_item_for_artifact(self, path: str) -> tuple[WorkspaceItemMeta, AsyncIterator[bytes]]:
        """Artifact pull: ``?artifact=1`` asks the env for the reporting zip mode.

        An env built before that mode ignores the parameter and sends no
        ``X-Cinna-Skipped`` header; ``meta.skipped`` is then None.
        """
        return await self.fetch_workspace_item_with_meta(path, _artifact=True)

    async def fetch_workspace_item_with_meta(
        self, path: str, _artifact: bool = False
    ) -> tuple[WorkspaceItemMeta, AsyncIterator[bytes]]:
        """
        Fetch workspace item with metadata via a single HTTP request.

        Parses Last-Modified, Content-Length, Content-Type headers before streaming.
        Returns (WorkspaceItemMeta, async_bytes_iterator).
        On 404, returns meta.exists=False with an empty iterator (does not raise).
        """
        import urllib.parse
        from email.utils import parsedate_to_datetime
        from datetime import timezone

        encoded_path = urllib.parse.quote(path, safe='/')
        url = f"{self.base_url}/workspace/download/{encoded_path}"
        if _artifact:
            url += "?artifact=1"
        headers = self._get_headers()

        async def _empty_stream() -> AsyncIterator[bytes]:
            return
            yield b""  # makes it an async generator

        try:
            client = httpx.AsyncClient(timeout=120.0)
            response = await client.send(
                client.build_request("GET", url, headers=headers),
                stream=True,
            )

            if response.status_code == 404:
                await response.aclose()
                await client.aclose()
                return WorkspaceItemMeta(exists=False), _empty_stream()

            if response.status_code == 400:
                detail = _error_detail(await response.aread())
                await response.aclose()
                await client.aclose()
                raise ValueError(detail or f"Invalid path: {path}")

            response.raise_for_status()

            # Parse metadata from response headers
            modified_at = None
            last_modified_hdr = response.headers.get("last-modified")
            if last_modified_hdr:
                try:
                    modified_at = parsedate_to_datetime(last_modified_hdr)
                    if modified_at.tzinfo is None:
                        modified_at = modified_at.replace(tzinfo=timezone.utc)
                except Exception:
                    modified_at = None

            size_hdr = _pick_response_headers(response, ("content-length",)).get("content-length")
            size = int(size_hdr) if size_hdr and size_hdr.isdigit() else None
            content_type = response.headers.get("content-type")
            skipped = _parse_skipped_header(response.headers.get("x-cinna-skipped")) if _artifact else None

            meta = WorkspaceItemMeta(
                exists=True,
                size=size,
                modified_at=modified_at,
                content_type=content_type,
                skipped=skipped,
            )

            async def _stream() -> AsyncIterator[bytes]:
                try:
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        yield chunk
                finally:
                    await response.aclose()
                    await client.aclose()

            return meta, _stream()

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return WorkspaceItemMeta(exists=False), _empty_stream()
            elif e.response.status_code == 400:
                raise ValueError(f"Invalid path: {path}")
            else:
                logger.error(f"Failed to fetch workspace item with meta: {e}")
                raise Exception(f"Failed to fetch workspace item with meta: {e}")
        except httpx.HTTPError as e:
            logger.error(f"Failed to fetch workspace item with meta: {e}")
            raise Exception(f"Failed to fetch workspace item with meta: {e}")

    async def download_workspace_item(self, path: str) -> AsyncIterator[bytes]:
        """
        Download file or folder via HTTP proxy to agent-env.

        Wraps fetch_workspace_item_with_meta. Raises FileNotFoundError when
        the path does not exist. Streams response to avoid loading entire
        file/zip into memory.

        Args:
            path: Relative path from workspace root

        Yields:
            Bytes chunks
        """
        meta, stream = await self.fetch_workspace_item_with_meta(path)
        if not meta.exists:
            raise FileNotFoundError(f"Path not found: {path}")
        async for chunk in stream:
            yield chunk

    @property
    def _workspace_dir(self) -> Path:
        """Host path of the workspace bind mount."""
        return self.env_dir / "app" / "workspace"

    def _read_workspace_list_file(self, filename: str) -> list[str] | None:
        """Non-empty, non-comment lines of a top-level workspace file, read on the host.

        Returns None when the file is absent under the setup-input rules (a
        top-level symlink, directory or FIFO counts as absent; see
        ``workspace_setup.setup_input_present``).
        """
        try:
            data = read_setup_input(self._workspace_dir, filename, max_bytes=_MAX_LIST_FILE_BYTES)
        except ValueError as e:
            raise Exception(str(e)) from e
        if data is None:
            return None
        lines = data.decode("utf-8", errors="replace").splitlines()
        return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]

    async def _run_install_step(self, label: str, command: str, timeout: int) -> None:
        """Run an install command; raise with a readable reason on any failure."""
        result = await self.execute_command(command, timeout=timeout)
        if result.exec_failed:
            raise Exception(f"Could not run install in container: {result.stderr}")
        if result.exit_code == 124:
            raise Exception(
                f"Failed to install {label}: timed out after {timeout} s\n{tail_output(result.stdout)}"
            )
        if result.exit_code == 137:
            raise Exception(
                f"Failed to install {label}: timed out or was killed (exit 137) after {timeout} s\n"
                f"{tail_output(result.stdout)}"
            )
        if result.exit_code != 0:
            raise Exception(
                f"Failed to install {label} (exit code {result.exit_code}):\n{tail_output(result.stdout)}"
            )

    async def install_custom_packages(self, timeout: int | None = None) -> bool:
        """
        Install custom Python packages from workspace/workspace_requirements.txt.

        This allows agents to install integration-specific packages (odoo-rpc, salesforce-api, etc.)
        that persist across environment rebuilds. Presence and content are read
        from the host bind mount; no exec runs when there is nothing to install.

        Returns:
            True if successful or no packages to install, raises exception on failure
        """
        step_timeout = timeout if timeout is not None else settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS
        try:
            packages = self._read_workspace_list_file(WORKSPACE_REQUIREMENTS_FILE)
            if not packages:
                logger.debug(f"No custom packages to install in {self.container_name}")
                return True

            logger.info(f"Installing {len(packages)} custom package(s) in {self.container_name}")
            await self._run_install_step(
                "custom packages",
                f"uv pip install -r /app/workspace/{WORKSPACE_REQUIREMENTS_FILE}",
                step_timeout,
            )
            logger.info(f"Custom packages installed successfully in {self.container_name}")
            return True

        except Exception as e:
            logger.error(f"Error installing custom packages in {self.container_name}: {e}")
            raise

    async def install_system_packages(self, timeout: int | None = None) -> bool:
        """
        Install system packages from workspace/workspace_system_packages.txt.

        This allows agents to install OS-level tools (ffmpeg, imagemagick, etc.)
        that persist across environment rebuilds. Each line may hold one or more
        whitespace-separated package tokens; a token outside the apt name
        allowlist is rejected, since the list is interpolated into ``sh -c``.

        Returns:
            True if successful or no packages to install, raises exception on failure
        """
        step_timeout = timeout if timeout is not None else settings.WORKSPACE_SETUP_STEP_TIMEOUT_SECONDS
        try:
            lines = self._read_workspace_list_file(WORKSPACE_SYSTEM_PACKAGES_FILE)
            if not lines:
                logger.debug(f"No system packages to install in {self.container_name}")
                return True

            packages: list[str] = []
            for raw_line in lines:
                line = re.sub(r"\s+#.*$", "", raw_line).strip()
                if not line:
                    continue
                tokens = line.split()
                if not all(_APT_PACKAGE_TOKEN_RE.match(token) for token in tokens):
                    raise Exception(
                        f"Invalid line in {WORKSPACE_SYSTEM_PACKAGES_FILE}: {line!r} "
                        "(only package names, optionally with =version, :arch or /release, are allowed)"
                    )
                packages.extend(tokens)

            package_list = " ".join(packages)
            logger.info(f"Installing system packages in {self.container_name}: {package_list}")
            await self._run_install_step(
                "system packages",
                "DEBIAN_FRONTEND=noninteractive apt-get update"
                " && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "
                f"{package_list} && rm -rf /var/lib/apt/lists/*",
                step_timeout,
            )
            logger.info(f"System packages installed successfully in {self.container_name}")
            return True

        except Exception as e:
            logger.error(f"Error installing system packages in {self.container_name}: {e}")
            raise

    async def read_setup_marker(self) -> str | None:
        """Fingerprint of the last fully successful workspace setup, or None.

        None when the marker is missing, unreadable, malformed, or the exec
        itself failed: every one of those means "run setup".
        """
        result = await self.execute_command(f"cat {SETUP_MARKER_PATH} 2>/dev/null")
        if result.exec_failed or result.exit_code != 0:
            return None
        value = result.stdout.strip()
        return value if _FINGERPRINT_RE.match(value) else None

    async def clear_setup_marker(self) -> None:
        """Remove the setup marker before a setup run; best-effort, never raises."""
        result = await self.execute_command(f"rm -f {SETUP_MARKER_PATH}")
        if result.exec_failed or result.exit_code != 0:
            logger.warning(
                f"Could not clear setup marker in {self.container_name} "
                f"(exit code {result.exit_code}): {result.stderr or result.stdout}"
            )

    async def write_setup_marker(self, fingerprint: str) -> None:
        """Store the setup fingerprint inside the container; raise on failure."""
        if not _FINGERPRINT_RE.match(fingerprint):
            raise ValueError("setup fingerprint must be 64 lowercase hex characters")
        marker_dir = os.path.dirname(SETUP_MARKER_PATH)
        result = await self.execute_command(
            f"mkdir -p {marker_dir} && printf %s {fingerprint} > {SETUP_MARKER_PATH}"
        )
        if result.exec_failed or result.exit_code != 0:
            raise Exception(
                f"Could not write setup marker (exit code {result.exit_code}): "
                f"{result.stderr or result.stdout}"
            )

    async def run_workspace_setup_script(self, *, reason: str, timeout: int) -> CommandResult | None:
        """Run ``agent_env_setup.sh`` in the container as root, from the workspace.

        Returns None when the script does not exist (checked on the host bind
        mount). Otherwise returns the exec result for the caller to interpret:
        ``exec_failed`` means the exec could not run; exit 124/137 means the
        in-container timeout fired. ``stdout`` holds the tail of the full log,
        which is written in the container to ``logs/agent_env_setup.log``; one
        byte more than the tail limit is returned so ``tail_output`` can tell a
        truncated log from one that fits exactly.
        """
        if reason not in SETUP_REASONS:
            raise ValueError(f"Unknown workspace setup reason: {reason!r}")
        step_timeout = int(timeout)
        if not setup_input_present(self._workspace_dir, AGENT_ENV_SETUP_SCRIPT):
            return None

        command = (
            "cd /app/workspace && mkdir -p logs"
            f" && DEBIAN_FRONTEND=noninteractive CINNA_SETUP_REASON={reason}"
            " CINNA_WORKSPACE=/app/workspace"
            f" timeout --kill-after=10s {step_timeout} bash {AGENT_ENV_SETUP_SCRIPT}"
            f" > {SETUP_LOG_REL} 2>&1"
            f"; rc=$?; tail -c {OUTPUT_TAIL_BYTES + 1} {SETUP_LOG_REL} 2>/dev/null; exit $rc"
        )
        logger.info(f"Running {AGENT_ENV_SETUP_SCRIPT} in {self.container_name} (reason={reason})")
        return await self.execute_command(command, timeout=step_timeout + 60)

    async def get_logs(self, lines: int = 100, follow: bool = False) -> list[str] | AsyncIterator[str]:
        """Get container logs.

        For ``follow=False`` returns a list of recent log lines (snapshot).

        For ``follow=True`` returns an async generator that yields log lines as
        they arrive. The Docker SDK's ``container.logs(stream=True)`` returns a
        *blocking* iterator backed by a socket; iterating it directly on the
        event loop would stall every other coroutine in the process. We therefore
        drive the blocking iterator on a worker thread (``asyncio.to_thread``)
        that feeds an ``asyncio.Queue``, and the async generator drains the queue.
        The stream ends gracefully (StopAsyncIteration) when the container stops
        or the consumer stops iterating.
        """
        try:
            container = self.docker_client.containers.get(self.container_name)
        except Exception as e:
            logger.warning(f"get_logs: container {self.container_name} unavailable: {e}")
            return [] if not follow else _empty_async_iter()

        if not follow:
            try:
                logs = container.logs(tail=lines).decode(errors="replace")
                return logs.split("\n")
            except Exception as e:
                logger.warning(f"get_logs: failed to read logs for {self.container_name}: {e}")
                return []

        return self._follow_logs(container, lines)

    async def get_logs_window(
        self,
        since: datetime | None,
        until: datetime | None,
        tail: int,
    ) -> str | None:
        """Timestamped container output for a window (audit capture).

        Runs the blocking Docker calls on a worker thread. ``None`` when the
        container is gone; other Docker errors propagate to the caller (the
        audit capture swallows them).
        """
        def _read() -> str | None:
            try:
                container = self.docker_client.containers.get(self.container_name)
            except docker.errors.NotFound:
                return None
            kwargs: dict = {"tail": tail, "timestamps": True}
            if since is not None:
                kwargs["since"] = since
            if until is not None:
                kwargs["until"] = until
            raw = container.logs(**kwargs)
            return raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)

        return await asyncio.to_thread(_read)

    async def _follow_logs(self, container: Container, lines: int) -> AsyncIterator[str]:
        """Stream container logs without blocking the event loop.

        A worker thread iterates the blocking Docker log generator and pushes
        decoded lines onto an asyncio queue; this coroutine yields them. A
        sentinel (None) signals end-of-stream (container stopped / iterator
        exhausted). On consumer cancellation the blocking iterator is closed so
        the worker thread can exit.
        """
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1000)
        loop = asyncio.get_event_loop()
        stop = False

        log_iter = container.logs(stream=True, follow=True, tail=lines)

        def _drain_blocking() -> None:
            try:
                for raw in log_iter:
                    if stop:
                        break
                    line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
                    # Hand the line back to the loop thread; block briefly if the
                    # consumer is slow (bounded queue provides backpressure).
                    fut = asyncio.run_coroutine_threadsafe(queue.put(line), loop)
                    try:
                        fut.result(timeout=30)
                    except Exception:
                        break
            except Exception as e:
                logger.debug(f"_follow_logs: blocking drain ended for {self.container_name}: {e}")
            finally:
                asyncio.run_coroutine_threadsafe(queue.put(None), loop)

        drain_task = asyncio.create_task(asyncio.to_thread(_drain_blocking))

        try:
            while True:
                line = await queue.get()
                if line is None:
                    break
                yield line
        finally:
            stop = True
            try:
                # Closing the underlying socket unblocks the worker thread.
                close = getattr(log_iter, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
            if not drain_task.done():
                drain_task.cancel()
            try:
                await drain_task
            except (asyncio.CancelledError, Exception):
                pass

    # === Helper Methods ===

    async def _run_compose_command(self, args: list[str]) -> str:
        """
        Run docker-compose command.

        Args:
            args: Command arguments (e.g., ["up", "-d"])

        Returns:
            Command output

        Raises:
            RuntimeError: No result within ``COMPOSE_TIMEOUT_SECONDS``.

        The process is stopped on timeout and when the caller is cancelled.
        """
        cmd = ["docker-compose", "-f", str(self.env_dir / "docker-compose.yml")] + args

        logger.debug(f"Running docker-compose: {' '.join(args)} in {self.env_dir}")

        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.env_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), COMPOSE_TIMEOUT_SECONDS
            )
        except TimeoutError as e:
            logger.error(f"docker-compose {' '.join(args)} timed out for {self.container_name}")
            await self._terminate_process(process)
            raise RuntimeError(
                f"docker-compose {' '.join(args)} did not finish within "
                f"{COMPOSE_TIMEOUT_SECONDS} s. Try Rebuild on this environment."
            ) from e
        except asyncio.CancelledError:
            await self._terminate_process(process)
            raise

        if process.returncode != 0:
            stderr_text = stderr.decode()
            logger.error(f"docker-compose {' '.join(args)} FAILED (exit code {process.returncode})")
            logger.error(f"stderr: {stderr_text}")
            raise Exception(f"docker-compose {' '.join(args)} failed: {stderr_text}")

        logger.debug(f"docker-compose {' '.join(args)} completed successfully")
        return stdout.decode()

    @staticmethod
    async def _terminate_process(process: asyncio.subprocess.Process) -> None:
        """SIGTERM, then SIGKILL after the grace period (or at once if cancelled), and reap."""
        if process.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), COMPOSE_TERMINATE_GRACE_SECONDS)
        except TimeoutError:
            pass
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
        await process.wait()

    def get_container(self) -> Container | None:
        """Get Docker container object."""
        try:
            return self.docker_client.containers.get(self.container_name)
        except docker.errors.NotFound:
            return None

    def _remove_container_with_stale_network(self) -> None:
        """Remove the stopped container if its network was deleted and exists again under a new id.

        Docker starts a container by the stored endpoint ``NetworkID``, so after
        the main compose project is taken down and up again, plain ``up`` fails
        with "network <id> not found". ``HostConfig.NetworkMode`` is not checked:
        a never-started container can hold a dead id there and still start.

        Removal is by the inspected id and without ``force``, not through
        ``up --force-recreate``: a concurrent ``start()`` may already have
        replaced the container, and its new one must survive.

        Does nothing when the network is missing altogether (recreating cannot
        help; compose reports it). Docker errors are logged, never raised.
        Blocking.
        """
        try:
            container = self.get_container()
            if container is None or not self._has_stale_network(container):
                return
            container.remove()
            logger.warning(
                f"Container {self.container_name} references a Docker network that no longer exists; recreating it"
            )
        except docker.errors.NotFound:
            logger.info(f"Container {self.container_name} with a stale network is already removed")
        except Exception as e:
            logger.warning(f"Could not check or remove {self.container_name} for a stale network: {e}")

    def _has_stale_network(self, container: Container) -> bool:
        """Whether a stopped container is bound to a deleted network whose name exists again. Blocking."""
        if container.status not in ("created", "exited"):
            return False
        for name, endpoint in container.attrs["NetworkSettings"]["Networks"].items():
            network_id = endpoint.get("NetworkID")
            if network_id and not self._network_exists(network_id) and self._network_exists(name):
                return True
        return False

    def _network_exists(self, id_or_name: str) -> bool:
        """Whether Docker knows the network. Blocking."""
        try:
            self.docker_client.networks.get(id_or_name)
            return True
        except docker.errors.NotFound:
            return False

    async def get_container_id(self) -> str | None:
        """Id of the container, or None when it is missing or Docker can't be asked."""
        def _get_id() -> str | None:
            try:
                return self.docker_client.containers.get(self.container_name).id
            except docker.errors.NotFound:
                return None
            except Exception as e:
                logger.warning(f"Could not read container id of {self.container_name}: {e}")
                return None

        return await asyncio.to_thread(_get_id)

    async def upload_file_to_agent_env(
        self,
        filename: str,
        content: bytes,
    ) -> dict:
        """
        Upload user file to Docker agent-env via HTTP API.

        POST http://{container_name}:{port}/files/upload
        """
        url = f"{self.base_url}/files/upload"

        files = {
            'file': (filename, content, 'application/octet-stream')
        }
        data = {
            'filename': filename
        }
        headers = self._get_headers()

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, files=files, data=data, headers=headers)
            response.raise_for_status()
            return response.json()

    async def upload_files_to_agent_env(
        self,
        files: list[tuple[str, bytes]],
    ) -> list[dict]:
        """
        Upload multiple user files concurrently.

        Uses asyncio.gather for parallel uploads.
        """
        tasks = [self.upload_file_to_agent_env(filename, content) for filename, content in files]
        return await asyncio.gather(*tasks)

    # === Webapp Methods ===

    async def get_webapp_status(self) -> dict:
        """Get webapp metadata from agent-env."""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/webapp/status",
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to get webapp status: {e}")
            raise Exception(f"Failed to get webapp status: {e}")

    async def get_webapp_file(
        self,
        path: str,
        request_headers: dict | None = None,
    ) -> tuple[int, dict, bytes]:
        """
        Proxy a webapp static file request to agent-env.

        Returns (status_code, response_headers, body).
        Passes through caching headers (If-Modified-Since, If-None-Match, ETag, Last-Modified).
        """
        import urllib.parse
        encoded_path = urllib.parse.quote(path, safe='/')

        headers = self._get_headers()
        if request_headers:
            for h in ("if-modified-since", "if-none-match"):
                if h in request_headers:
                    headers[h] = request_headers[h]

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/webapp/{encoded_path}",
                    headers=headers,
                    timeout=30.0
                )
                resp_headers = _pick_response_headers(
                    response,
                    ("content-type", "etag", "last-modified", "cache-control", "content-length"),
                )
                return response.status_code, resp_headers, response.content
        except httpx.HTTPError as e:
            logger.error(f"Failed to get webapp file {path}: {e}")
            raise Exception(f"Failed to get webapp file: {e}")

    async def call_webapp_api(
        self,
        endpoint: str,
        params: dict | None = None,
        timeout: int = 60,
    ) -> tuple[int, bytes]:
        """
        Proxy a webapp data API call to agent-env.

        Returns (status_code, response_body).
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/webapp/api/{endpoint}",
                    json={"params": params or {}, "timeout": timeout},
                    headers=self._get_headers(),
                    timeout=float(timeout) + 10.0,
                )
                return response.status_code, response.content
        except httpx.HTTPError as e:
            logger.error(f"Failed to call webapp API {endpoint}: {e}")
            raise Exception(f"Failed to call webapp API: {e}")

    # === Dashboard component Methods (env-core /dashboards/*) ===

    async def _post_dashboards(
        self, path: str, body: dict, timeout: float
    ) -> httpx.Response:
        """POST a JSON body to env-core's ``/dashboards/<path>``.

        Everything travels in the body, never in the URL, so no params or file
        paths reach an access log (D-C3). Bodies are never logged here either.
        """
        async with httpx.AsyncClient() as client:
            return await client.post(
                f"{self.base_url}/dashboards/{path}",
                json=body,
                headers=self._get_headers(),
                timeout=timeout,
            )

    async def list_dashboard_components(self) -> dict:
        try:
            response = await self._post_dashboards("components", {}, timeout=30.0)
        except httpx.HTTPError as e:
            logger.error(f"Failed to list dashboard components on env {self.env_id}: {e}")
            raise Exception(f"Failed to list dashboard components: {e}")
        if response.status_code == 404:
            logger.info(
                "dashboard components unsupported on env %s (pre-feature /app/core)",
                self.env_id,
            )
            raise EndpointUnsupportedError("/dashboards/components")
        if response.status_code >= 400:
            raise Exception(f"Failed to list dashboard components: HTTP {response.status_code}")
        return response.json()

    async def read_dashboard_file(
        self, component: str, skill: str | None, path: str
    ) -> tuple[int, str | None, bytes]:
        body = {"component": component, "skill": skill, "path": path}
        try:
            response = await self._post_dashboards("file", body, timeout=30.0)
        except httpx.HTTPError as e:
            logger.error(f"Failed to read a dashboard file on env {self.env_id}: {e}")
            raise Exception(f"Failed to read dashboard file: {e}")
        return response.status_code, response.headers.get("content-type"), response.content

    async def run_dashboard_endpoint(
        self,
        component: str,
        skill: str | None,
        endpoint: str,
        params: dict,
        timeout: int | None = None,
    ) -> dict:
        body: dict = {
            "component": component,
            "skill": skill,
            "endpoint": endpoint,
            "params": params,
        }
        if timeout is not None:
            body["timeout"] = timeout
        try:
            # env-core enforces the endpoint's own timeout (≤ 300 s); leave it room.
            response = await self._post_dashboards("run", body, timeout=float(timeout or 300) + 15.0)
        except httpx.HTTPError as e:
            logger.error(f"Failed to run a dashboard endpoint on env {self.env_id}: {e}")
            raise Exception(f"Failed to run dashboard endpoint: {e}")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and "ok" in payload:
            return payload
        if response.status_code == 404:
            raise EndpointUnsupportedError("/dashboards/run")
        raise Exception(f"Failed to run dashboard endpoint: HTTP {response.status_code}")

    async def read_dashboard_source_file(
        self, component: str, skill: str | None
    ) -> tuple[int, str | None, bytes]:
        body = {"component": component, "skill": skill}
        try:
            response = await self._post_dashboards("source-file", body, timeout=30.0)
        except httpx.HTTPError as e:
            logger.error(f"Failed to read a dashboard source file on env {self.env_id}: {e}")
            raise Exception(f"Failed to read dashboard source file: {e}")
        return response.status_code, response.headers.get("content-type"), response.content

    # === Agent REST API (cinna_api) Methods ===

    async def get_agent_api_status(self) -> dict:
        """Get the agent REST API build/run status from env-core."""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/agent-api/_status",
                    headers=self._get_headers(),
                    timeout=10.0,
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to get agent-api status: {e}")
            raise Exception(f"Failed to get agent-api status: {e}")

    async def get_agent_api_spec(self) -> dict:
        """
        Harvest the agent REST API OpenAPI spec from env-core (import-only).

        env-core builds the spec by importing the agent's ``agent_api/`` modules
        and calling ``app.openapi()`` — it never spawns the serving child. The
        returned dict is the raw OpenAPI document.
        """
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/agent-api/openapi.json",
                    headers=self._get_headers(),
                    timeout=30.0,  # import + openapi() can take a moment on first call
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to get agent-api spec: {e}")
            raise Exception(f"Failed to get agent-api spec: {e}")

    async def proxy_agent_api(
        self,
        method: str,
        path: str,
        headers: dict | None = None,
        body: bytes | None = None,
        stream: bool = False,
        timeout: float = 60.0,
        query_string: str | None = None,
    ) -> tuple[int, dict, bytes] | tuple[int, dict, AsyncIterator[bytes]]:
        """
        Proxy an arbitrary HTTP request to the agent's REST API child via env-core.

        env-core spawns the localhost-only serving child on first call, waits for
        health, then forwards. Supports multipart request bodies (passed through
        as raw bytes with the caller's Content-Type) and streaming responses.

        Args:
            method: HTTP verb (GET, POST, ...).
            path: Sub-path under the agent API (e.g. "orders" or "orders/42").
            headers: Request headers to forward (Content-Type, Accept, etc.).
            body: Raw request body bytes (None for bodyless verbs).
            stream: When True, returns an async byte iterator for the response body
                    and the caller is responsible for draining it.
            timeout: Per-request timeout in seconds.
            query_string: Raw, already-encoded query string (without the leading
                    ``?``) to forward verbatim to the producer. Appended to the
                    env-core proxy URL so the producer's handler receives the
                    consumer's query params (FastAPI ``Query(...)`` etc.). Without
                    this the query is silently dropped and handlers see defaults.

        Returns:
            ``(status_code, response_headers, body_bytes)`` when ``stream=False``,
            or ``(status_code, response_headers, async_byte_iterator)`` when
            ``stream=True``.
        """
        import urllib.parse

        encoded_path = urllib.parse.quote(path, safe="/")
        url = f"{self.base_url}/agent-api/proxy/{encoded_path}"
        if query_string:
            url = f"{url}?{query_string}"

        # Merge auth header with caller-supplied headers. The auth token is for
        # the env-core boundary; the agent's own app does not see it.
        fwd_headers = self._get_headers()
        if headers:
            # Drop hop-by-hop / host headers that must not be forwarded verbatim.
            # Accept-Encoding is ours to set (below).
            _SKIP = {"host", "content-length", "connection", "authorization", "accept-encoding"}
            for k, v in headers.items():
                if k.lower() in _SKIP:
                    continue
                fwd_headers[k] = v
        # env-core before 1.0.2 forwards the compressed Content-Length with a
        # decoded body, which breaks every compressed response.
        fwd_headers["Accept-Encoding"] = "identity"
        passed_headers = ("content-type", "cache-control", "content-length", "retry-after")

        if not stream:
            try:
                async with httpx.AsyncClient() as client:
                    response = await client.request(
                        method,
                        url,
                        headers=fwd_headers,
                        content=body,
                        timeout=timeout,
                    )
                    resp_headers = _pick_response_headers(response, passed_headers)
                    return response.status_code, resp_headers, response.content
            except httpx.HTTPError as e:
                logger.error(f"Failed to proxy agent-api {method} {path}: {e}")
                raise Exception(f"Failed to proxy agent-api request: {e}")

        # Streaming passthrough — keep the client + response open until drained.
        client = httpx.AsyncClient(timeout=timeout)
        request = client.build_request(method, url, headers=fwd_headers, content=body)
        response = await client.send(request, stream=True)

        resp_headers = _pick_response_headers(response, passed_headers)

        async def _stream() -> AsyncIterator[bytes]:
            try:
                # No chunk_size: it would hold live events back until it fills.
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        return response.status_code, resp_headers, _stream()

    # === SQLite Database Methods ===

    async def get_database_tables(self, path: str) -> list[dict]:
        """
        Get list of tables and views from SQLite database.

        Args:
            path: Relative path to SQLite file from workspace root

        Returns:
            List of dicts with 'name' and 'type' keys
        """
        import urllib.parse
        encoded_path = urllib.parse.quote(path, safe='/')

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/database/tables/{encoded_path}",
                    headers=self._get_headers(),
                    timeout=10.0
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                raise FileNotFoundError(f"Database file not found: {path}")
            elif e.response.status_code == 400:
                raise ValueError(f"Invalid path: {path}")
            else:
                logger.error(f"Failed to get database tables: {e}")
                raise Exception(f"Failed to get database tables: {e}")
        except httpx.HTTPError as e:
            logger.error(f"Failed to get database tables: {e}")
            raise Exception(f"Failed to get database tables: {e}")

    async def get_database_schema(self, path: str) -> dict:
        """
        Get complete schema for SQLite database.

        Args:
            path: Relative path to SQLite file from workspace root

        Returns:
            Dictionary with path, tables, and views (each with columns)
        """
        import urllib.parse
        encoded_path = urllib.parse.quote(path, safe='/')

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{self.base_url}/database/schema/{encoded_path}",
                    headers=self._get_headers(),
                    timeout=30.0
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                raise FileNotFoundError(f"Database file not found: {path}")
            elif e.response.status_code == 400:
                raise ValueError(f"Invalid path: {path}")
            else:
                logger.error(f"Failed to get database schema: {e}")
                raise Exception(f"Failed to get database schema: {e}")
        except httpx.HTTPError as e:
            logger.error(f"Failed to get database schema: {e}")
            raise Exception(f"Failed to get database schema: {e}")

    async def execute_database_query(
        self,
        path: str,
        query: str,
        page: int | None = None,
        page_size: int | None = None,
        timeout_seconds: int = 30
    ) -> dict:
        """
        Execute SQL query on SQLite database.

        Args:
            path: Relative path to SQLite file from workspace root
            query: SQL query to execute
            page: Page number (1-based) for SELECT queries, None = no pagination
            page_size: Number of rows per page, None = no pagination
            timeout_seconds: Query timeout in seconds

        Returns:
            Dictionary with columns, rows, pagination info, and execution stats
        """
        try:
            payload: dict = {
                "path": path,
                "query": query,
                "timeout_seconds": timeout_seconds
            }
            # Only include pagination if both page and page_size are provided
            if page is not None and page_size is not None:
                payload["page"] = page
                payload["page_size"] = page_size

            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.base_url}/database/query",
                    json=payload,
                    headers=self._get_headers(),
                    timeout=float(timeout_seconds) + 5.0  # Add buffer for network
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to execute database query: {e}")
            return {
                "columns": [],
                "rows": [],
                "total_rows": 0,
                "page": page,
                "page_size": page_size,
                "has_more": False,
                "execution_time_ms": 0,
                "query_type": "OTHER",
                "rows_affected": None,
                "error": str(e),
                "error_type": "execution_error"
            }
