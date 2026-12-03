from abc import ABC, abstractmethod
from typing import AsyncIterator, BinaryIO
from uuid import UUID
from pathlib import Path
from pydantic import BaseModel
from datetime import datetime


#: Why only SOME adapter methods raise :class:`EndpointUnsupportedError`.
#:
#: ``get_skills_index`` and ``set_plugins`` raise it; ``set_credentials``,
#: ``set_config``, ``set_mcp_servers`` and ``get_plugins_settings`` still
#: collapse a 404 into a generic exception. That asymmetry is about where the
#: answer can be PUT, not about which routes can 404 — the others plausibly
#: can, and ``set_mcp_servers`` demonstrably has (a stale ``/app/core`` 404s
#: until the env is rebuilt).
#:
#: The split pays for itself only where a caller persists the reason and a
#: surface reads it back: the skills cache writes ``skills_error`` onto the
#: environment row, and the plugin sync returns ``unsupported_syncs`` to a
#: client. The other four are fire-and-forget syncs with no cached reason
#: column and no surface to carry a remedy, so classifying them would produce a
#: more precise exception that nothing can act on. Giving them one means first
#: giving them somewhere to report it — a bigger change than this, and a real
#: follow-up rather than a decision already made.


class EndpointUnsupportedError(Exception):
    """The container answered, but does not have the endpoint that was called.

    Raised only for a **404 from a reachable container**, which for env-core
    means one thing: this container's ``/app/core`` was built before the route
    existed. That is a different condition from "the environment is unreachable"
    and it has a different fix — a rebuild replaces ``/app/core`` from the
    template, a restart re-runs the same image and can never add a route.

    It exists because callers cannot recover that distinction from a flattened
    ``Exception(str(e))``: by the time the transport error is a string, "no such
    route" and "no such container" look identical, and every surface downstream
    then has to guess which remedy to name. Adapters raise this; the cache
    services map it to their own ``adapter_unsupported`` reason code.
    """

    def __init__(self, endpoint: str, message: str | None = None):
        self.endpoint = endpoint
        super().__init__(message or f"Environment has no {endpoint} endpoint")


class LocalFilesAccessInterface(ABC):
    """
    Optional mixin for adapters that can provide direct local filesystem access
    to workspace files without requiring the container to be running.

    This is a capability interface — it is NOT required by EnvironmentAdapter.
    Adapters that implement this interface allow features like dashboard blocks
    to read files directly from disk, bypassing container communication entirely.

    The design is intentionally encapsulated within the adapter layer:
    - Callers check ``isinstance(adapter, LocalFilesAccessInterface)`` to detect support
    - Adapters that do NOT implement this interface fall back to the standard
      ``download_workspace_item()`` path, which requires the container to be running

    In distributed or cloud environments, adapters may still implement this interface
    if they auto-sync workspace files to a local cache directory, making the interface
    valid even in multi-server setups.
    """

    @abstractmethod
    def get_local_workspace_file_path(self, relative_path: str) -> Path | None:
        """
        Return the absolute local filesystem path for a workspace file,
        or None if the file is not accessible locally.

        Args:
            relative_path: Path relative to the workspace root (e.g., "files/data.csv").
                           Must not contain absolute paths or directory traversal sequences.

        Returns:
            Absolute Path object if the file exists and is safely within the workspace.
            None if the file does not exist, is outside the workspace boundary,
            or if the relative_path contains traversal sequences (``..``, absolute paths).

        Security:
            Implementations MUST resolve the path and verify the result stays within
            the workspace directory to prevent directory traversal attacks.
        """
        pass

    @abstractmethod
    def list_local_workspace_files(self, subfolder: str = "files") -> list[str]:
        """
        List files available locally under a workspace subfolder.

        Args:
            subfolder: Subfolder within workspace to list (default: "files").

        Returns:
            List of relative paths from the subfolder root (e.g., ["report.csv", "data/output.json"]).
            Empty list if the subfolder does not exist or is not accessible.
        """
        pass


class File(BaseModel):
    """Transport-agnostic file abstraction"""
    model_config = {"arbitrary_types_allowed": True}

    path: str
    content: bytes | BinaryIO
    metadata: dict = {}


class WorkspaceItemMeta(BaseModel):
    """Metadata for a workspace item returned alongside the byte stream."""
    exists: bool
    size: int | None = None
    modified_at: datetime | None = None   # tz-aware UTC
    content_type: str | None = None
    # Artifact pulls only: what the env's zipper left out of a folder (dotfiles,
    # outside-pointing symlinks), relative to the folder. None when the env
    # predates the report (or for a single file).
    skipped: list[str] | None = None


class EnvInitConfig(BaseModel):
    """Configuration for environment initialization"""
    env_name: str  # e.g., "python-env-basic"
    env_version: str  # e.g., "1.0.0"
    agent_id: UUID
    workspace_id: str  # Unique workspace identifier (env_id)


class MessageRequest(BaseModel):
    """Message request to agent"""
    session_id: UUID
    message: str
    history: list[dict]  # Previous messages
    context: dict  # Session context and metadata


class MessageResponse(BaseModel):
    """Message response from agent"""
    response: str
    metadata: dict | None = None


class HealthResponse(BaseModel):
    """Health check response"""
    status: str  # "healthy" | "degraded" | "unhealthy"
    uptime: int  # Seconds
    message: str | None = None
    timestamp: datetime


class CommandResult(BaseModel):
    """Command execution result"""
    exit_code: int
    stdout: str
    stderr: str
    # True when the exec itself could not run (container missing, Docker API
    # error, exec did not return in time), as opposed to the command running
    # and exiting non-zero. Exit code 124 with ``exec_failed=False`` means the
    # in-container ``timeout`` killed the command.
    exec_failed: bool = False


class EnvironmentAdapter(ABC):
    """
    Abstract adapter for environment operations.

    All environment types (Docker, SSH, HTTP, K8s) must implement this interface.
    This provides a transport-agnostic way to interact with agent environments.
    """

    # === Lifecycle Management ===

    @abstractmethod
    async def initialize(self, config: EnvInitConfig) -> bool:
        """
        Initialize the environment.

        Args:
            config: Environment initialization configuration

        Returns:
            True if initialization successful

        Raises:
            Exception if initialization fails
        """
        pass

    @abstractmethod
    async def start(self) -> bool:
        """
        Start the environment (container/process).

        Returns:
            True if started successfully
        """
        pass

    @abstractmethod
    async def stop(self) -> bool:
        """
        Stop the environment gracefully.

        Returns:
            True if stopped successfully
        """
        pass

    @abstractmethod
    async def restart(self) -> bool:
        """
        Restart the environment.

        Returns:
            True if restarted successfully
        """
        pass

    @abstractmethod
    async def delete(self) -> bool:
        """
        Delete the environment and all associated resources.

        This should:
        - Stop the container if running
        - Remove the container
        - Remove volumes
        - Remove networks
        - Clean up any other resources

        Returns:
            True if deletion successful
        """
        pass

    @abstractmethod
    async def health_check(self) -> HealthResponse:
        """
        Check if environment is healthy and responsive.

        Returns:
            HealthResponse with status and details
        """
        pass

    @abstractmethod
    async def get_runtime_manifest(self) -> dict:
        """Read what the running environment runs (env-core ``GET /runtime/manifest``).

        Returns:
            ``{"manifest": <image manifest JSON or None>, "live": {"opencode":
            str|None, "claude_code_cli": str|None, "claude_agent_sdk":
            str|None}}``. ``manifest`` is ``/etc/cinna/image-manifest.json``
            (None on an image built before versioning); ``live`` comes from
            the binaries in the container.

        Raises:
            EndpointUnsupportedError: the container answered 404 — its
                ``/app/core`` predates the route.
            Exception: any other failure (unreachable, timeout, bad JSON).

            The lifecycle records nothing on either; stored values stay.
        """
        pass

    @abstractmethod
    async def get_status(self) -> str:
        """
        Get current environment status.

        Returns:
            Status string: "stopped" | "starting" | "running" | "error"
        """
        pass

    async def is_container_running(self) -> bool:
        """
        Cheap liveness probe — is the container still alive?

        Concrete default wrapping ``get_status()`` (returns True for "running"
        or "starting"). Used by the lifecycle's critical-state branching to
        distinguish "a setup step failed while the container is up" from "the
        container is gone". Adapters may override for a cheaper probe.
        """
        return await self.get_status() in {"running", "starting"}

    # --- Workspace setup (see services/environments/workspace_setup.py) ---
    # Not abstract so adapters without a container keep loading; the lifecycle
    # calls these on every start, so a container adapter must implement them.

    async def get_container_id(self) -> str | None:
        """Id of the environment's container, or None when there is none.

        The lifecycle compares it before and after ``start()`` to detect a
        container that ``start()`` replaced (its in-container state is gone).
        """
        raise NotImplementedError

    async def read_setup_marker(self) -> str | None:
        """Fingerprint stored in the container by the last fully successful setup, or None."""
        raise NotImplementedError

    async def clear_setup_marker(self) -> None:
        """Remove the setup marker from the container; best-effort, log and don't raise."""
        raise NotImplementedError

    async def write_setup_marker(self, fingerprint: str) -> None:
        """Store the setup fingerprint inside the container; raise on failure."""
        raise NotImplementedError

    async def run_workspace_setup_script(self, *, reason: str, timeout: int) -> CommandResult | None:
        """Run ``agent_env_setup.sh`` in the container; None when the script is absent."""
        raise NotImplementedError

    @abstractmethod
    async def rebuild(
        self,
        template_dir: Path,
        template_core_dir: Path,
        rebuild_overwrite_files: list[str],
        was_running: bool
    ) -> bool:
        """
        Rebuild environment with updated core files while preserving workspace.

        This operation:
        1. Stops the container if running
        2. Overwrites infrastructure files from template (Dockerfile, pyproject.toml, etc.)
        3. Updates core system files from template
        4. Rebuilds the Docker image
        5. Starts the container if it was running before

        Args:
            template_dir: Path to template root directory
            template_core_dir: Path to template's core directory
            rebuild_overwrite_files: List of template root files to overwrite in instance
            was_running: Whether container was running before rebuild

        Returns:
            True if rebuild successful

        Raises:
            Exception if rebuild fails
        """
        pass

    # === Configuration Management ===

    @abstractmethod
    async def get_agent_prompts(self) -> dict[str, object]:
        """
        Get agent prompts from docs files, plus per-file mtimes.

        Returns:
            Dictionary with:
            - 'workflow_prompt', 'entrypoint_prompt', 'refiner_prompt':
              ``str | None`` content
            - 'mtimes': ``dict[str, float | None]`` keyed by the same prompt
              field names — POSIX mtimes of the backing files, or ``None`` when
              the file is missing or the env-core does not report mtimes
              (backward compatible — older env-cores omit them).
        """
        pass

    @abstractmethod
    async def set_agent_prompts(self, workflow_prompt: str | None = None, entrypoint_prompt: str | None = None, refiner_prompt: str | None = None) -> bool:
        """
        Update agent prompts in docs files.

        Args:
            workflow_prompt: Content for docs/WORKFLOW_PROMPT.md (None to skip)
            entrypoint_prompt: Content for docs/ENTRYPOINT_PROMPT.md (None to skip)
            refiner_prompt: Content for docs/REFINER_PROMPT.md (None to skip)

        Returns:
            True if successful
        """
        pass

    @abstractmethod
    async def set_agent_handover_config(self, handovers: list[dict], handover_prompt: str) -> bool:
        """
        Update agent handover configuration in JSON file.

        Args:
            handovers: List of handover configs with id, name, prompt fields
            handover_prompt: Instructions for handover tool usage in conversation mode

        Returns:
            True if successful
        """
        pass

    @abstractmethod
    async def set_config(self, config: dict) -> bool:
        """
        Set or update environment configuration.

        Args:
            config: Key-value configuration (env vars, settings, etc.)

        Returns:
            True if config set successfully
        """
        pass

    @abstractmethod
    async def set_credentials(self, credentials: list[dict]) -> bool:
        """
        Set or update credentials in the environment.

        Args:
            credentials: List of decrypted credentials to mount/inject

        Returns:
            True if credentials set successfully
        """
        pass

    @abstractmethod
    async def set_plugins(self, manifest: dict) -> list[dict]:
        """
        Push the plugin manifest and run the container install routine.

        Args:
            manifest: Dictionary containing:
                - plugins: List of manifest entries (git coords + per-mode flags)
                - allowed_tools: Optional allowed-tools list (pass-through)

        Returns:
            List of per-plugin install result dicts
            (``{plugin_name, marketplace_name, source, status, error_message}``).
        """
        pass

    @abstractmethod
    async def get_plugins_settings(self) -> dict:
        """
        Get current plugins settings from environment.

        Returns:
            Current plugins settings dictionary
        """
        pass

    @abstractmethod
    async def get_skills_index(self) -> dict:
        """Fetch the agent's skill index from the environment.

        Returns:
            ``{"hash": str, "skills": [entry dict], "errors": [str]}`` as
            reported by env-core ``GET /config/skills``.

        Raises:
            EndpointUnsupportedError: the container answered 404 — its
                ``/app/core`` predates this route and only a rebuild adds it.
            Exception: any other failure (unreachable, timeout, transport).

            Callers treat both as "no index available" and keep the last cached
            one; they differ only in the remedy they name.
        """
        pass

    # --- Dashboard components (env-core ``/dashboards/*``, all POST) ---
    #
    # A 404 on the listing means the container's ``/app/core`` predates the
    # routes: :class:`EndpointUnsupportedError`. The other three answer 404 for
    # a missing or refused file too, so they return the status instead.

    @abstractmethod
    async def list_dashboard_components(self) -> dict:
        """``{"components": [{name, skill, component_json, findings, size_bytes}]}``.

        Raises:
            EndpointUnsupportedError: the container answered 404.
            Exception: any other failure (unreachable, timeout, transport).
        """
        pass

    @abstractmethod
    async def read_dashboard_file(
        self, component: str, skill: str | None, path: str
    ) -> tuple[int, str | None, bytes]:
        """A file of a component's folder: ``(status_code, content_type, body)``."""
        pass

    @abstractmethod
    async def run_dashboard_endpoint(
        self,
        component: str,
        skill: str | None,
        endpoint: str,
        params: dict,
        timeout: int | None = None,
    ) -> dict:
        """Run one of a component's endpoints.

        Returns env-core's body: ``{"ok": true, "value": …}`` or
        ``{"ok": false, "code": "not_found|invalid_input|call_failed",
        "message": …, "stderr_tail"?: …}``.

        Raises:
            EndpointUnsupportedError: a 404 that is not such a body.
            Exception: any other failure (unreachable, timeout, transport).
        """
        pass

    @abstractmethod
    async def read_dashboard_source_file(
        self, component: str, skill: str | None
    ) -> tuple[int, str | None, bytes]:
        """The component's ``source.file``: ``(status_code, content_type, body)``."""
        pass

    @abstractmethod
    async def set_mcp_servers(self, manifest: dict) -> bool:
        """
        Push the per-mode MCP-provider server manifest to the environment.

        The manifest carries the credential-derived remote MCP servers for both
        modes (conversation / building) that are injected into the SDK runtime
        config (OpenCode ``opencode.json`` ``"mcp"`` block / Claude Code
        ``options.mcp_servers``). The env-core persists it as a baseline so a
        session picks it up without a full config regeneration (RD-5).

        Args:
            manifest: ``{"conversation": [entry...], "building": [entry...]}``
                where each entry is
                ``{"key", "url", "transport", "headers"}`` from
                ``CredentialsService.collect_mcp_provider_manifest``.

        Returns:
            True if the manifest was persisted successfully.
        """
        pass

    # === File Operations ===

    @abstractmethod
    async def upload_file(self, file: File) -> bool:
        """
        Upload a file to the environment's workspace.

        Args:
            file: File object (path, content, metadata)

        Returns:
            True if upload successful
        """
        pass

    @abstractmethod
    async def download_file(self, path: str) -> File:
        """
        Download a file from the environment's workspace.

        Args:
            path: Path to file in environment

        Returns:
            File object with content
        """
        pass

    @abstractmethod
    async def list_files(self, path: str = "/") -> list[str]:
        """
        List files in environment's workspace.

        Args:
            path: Directory path to list

        Returns:
            List of file paths
        """
        pass

    @abstractmethod
    async def delete_file(self, path: str) -> bool:
        """
        Delete a file from the environment's workspace.

        Args:
            path: Path to file to delete

        Returns:
            True if deletion successful
        """
        pass

    @abstractmethod
    async def get_workspace_tree(self) -> dict:
        """
        Get complete workspace directory tree structure.

        Returns:
            Dictionary with workspace tree (files, logs, scripts, docs) and summaries
            Format matches WorkspaceTreeResponse from agent-env
        """
        pass

    @abstractmethod
    async def download_workspace_item(self, path: str) -> AsyncIterator[bytes]:
        """
        Download a file or folder from workspace (as zip if folder).

        Args:
            path: Relative path from workspace root (e.g., "files/data.csv")

        Yields:
            Bytes chunks for streaming download

        Raises:
            FileNotFoundError: Path doesn't exist
            ValueError: Invalid path (directory traversal attempt)
            Exception: Download failed
        """
        pass

    @abstractmethod
    async def fetch_workspace_item_with_meta(self, path: str) -> tuple["WorkspaceItemMeta", AsyncIterator[bytes]]:
        """
        Fetch a workspace item together with its file metadata in one round-trip.

        Returns (WorkspaceItemMeta, async_bytes_iterator).
        When the file does not exist, return meta with exists=False and an empty
        async iterator — do NOT raise FileNotFoundError.

        Args:
            path: Relative path from workspace root (e.g., "app-data/storage/STATUS.md")

        Returns:
            Tuple of (WorkspaceItemMeta, AsyncIterator[bytes])
        """
        pass

    async def fetch_workspace_item_for_artifact(
        self, path: str
    ) -> tuple["WorkspaceItemMeta", AsyncIterator[bytes]]:
        """Like :meth:`fetch_workspace_item_with_meta`, for an artifact publish.

        An adapter that can ask the environment for the artifact zip mode
        (outside-pointing symlinks skipped, omissions reported in
        ``meta.skipped``) overrides this; the default is the plain fetch.
        """
        return await self.fetch_workspace_item_with_meta(path)

    # === Message Communication ===

    @abstractmethod
    async def send_message(self, request: MessageRequest) -> MessageResponse:
        """
        Send a message to the agent and get response.

        Args:
            request: Message request with session_id, message, history, context

        Returns:
            Agent's response message
        """
        pass

    @abstractmethod
    async def stream_message(self, request: MessageRequest) -> AsyncIterator[str]:
        """
        Stream agent response in chunks (for real-time UI).

        Args:
            request: Message request

        Yields:
            Response chunks as they're generated
        """
        pass

    # === Command Execution ===

    @abstractmethod
    async def execute_command(
        self, command: str, timeout: int = 60, with_agent_token: bool = False
    ) -> CommandResult:
        """
        Execute a command in the environment.

        Args:
            command: Shell command to execute
            timeout: Command timeout in seconds
            with_agent_token: Export AGENT_AUTH_TOKEN to the command (read
                inside the environment from its token file; off by default)

        Returns:
            Command result with exit code, stdout, stderr
        """
        pass

    # === Logs & Monitoring ===

    @abstractmethod
    async def get_logs(self, lines: int = 100, follow: bool = False) -> list[str] | AsyncIterator[str]:
        """
        Get logs from the environment.

        Args:
            lines: Number of recent log lines to retrieve
            follow: If True, stream logs in real-time

        Returns:
            List of log lines, or async iterator if follow=True
        """
        pass

    async def get_logs_window(
        self,
        since: datetime | None,
        until: datetime | None,
        tail: int,
    ) -> str | None:
        """Container output (with timestamps) for a time window, for the audit log.

        ``since``/``until`` bound the window (either may be None); ``tail``
        caps the line count from the end. Returns ``None`` when the adapter
        cannot read output (default: not supported). Must not block the event
        loop; may raise — the audit capture swallows every error.
        """
        return None

    # === User File Upload (via HTTP API) ===

    @abstractmethod
    async def upload_file_to_agent_env(
        self,
        filename: str,
        content: bytes,
    ) -> dict:
        """
        Upload user file to agent environment via HTTP API.

        This uploads files through the agent-env's file upload endpoint,
        which handles sanitization, conflict resolution, and proper placement
        in the workspace/uploads/ directory.

        Args:
            filename: Suggested filename (agent-env may sanitize/rename)
            content: File bytes

        Returns:
            dict with:
                "path": str (e.g., "./uploads/filename.pdf"),
                "filename": str (final filename, may differ if conflict),
                "size": int (bytes)
        """
        pass

    @abstractmethod
    async def upload_files_to_agent_env(
        self,
        files: list[tuple[str, bytes]],  # [(filename, content), ...]
    ) -> list[dict]:
        """
        Upload multiple user files to agent environment (batch operation).

        Uploads files concurrently via HTTP API for better performance.

        Args:
            files: List of (filename, content) tuples

        Returns:
            List of file info dicts (same format as upload_file_to_agent_env)
        """
        pass
