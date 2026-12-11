from pydantic import BaseModel
from datetime import datetime
from typing import Optional, Any


class HealthCheckResponse(BaseModel):
    """Health check response model"""
    status: str  # "healthy" | "degraded" | "unhealthy"
    timestamp: datetime
    uptime: int  # Seconds since startup
    message: str | None = None


class AgentPromptsResponse(BaseModel):
    """Agent prompts from docs files"""
    workflow_prompt: str | None = None
    entrypoint_prompt: str | None = None
    refiner_prompt: str | None = None
    # Per-file POSIX mtimes — additive/optional so older backends ignore them
    # and newer env-cores populate them for the prompt-sync reconcile tiebreak.
    workflow_prompt_mtime: float | None = None
    entrypoint_prompt_mtime: float | None = None
    refiner_prompt_mtime: float | None = None


class AgentPromptsUpdate(BaseModel):
    """Update agent prompts in docs files"""
    workflow_prompt: str | None = None
    entrypoint_prompt: str | None = None
    refiner_prompt: str | None = None


class ChatRequest(BaseModel):
    """Chat message request"""
    message: str
    session_id: Optional[str] = None  # External SDK session ID (for Claude SDK resumption)
    # How session_id was created: "acp" = by the OpenCode 2 (ACP) adapter, None =
    # an older engine (OpenCode 1.x ids are never loaded, see OpenCodeAdapter).
    session_protocol: Optional[str] = None
    backend_session_id: Optional[str] = None  # Backend database session ID (for handover tracking)
    mode: str = "conversation"  # "building" | "conversation"
    system_prompt: Optional[str] = None
    session_state: Optional[dict] = None  # Backend-managed state context (e.g., previous_result_state)
    include_extra_instructions: Optional[str] = None  # Absolute path to file whose contents are
    # inlined into a one-time <extra_instructions> block prepended to the message before the SDK
    # call. Generic/reusable — any feature can pass a different path. None = no injection.
    extra_instructions_prepend: Optional[str] = None  # Optional static text prepended before the
    # file contents inside the <extra_instructions> block.


class ChatResponse(BaseModel):
    """Chat message response"""
    response: str
    session_id: Optional[str] = None
    metadata: dict = {}


class CredentialsUpdate(BaseModel):
    """Update credentials in workspace"""
    credentials_json: list[dict]  # Full credentials data
    credentials_readme: str  # Redacted README for agent prompt
    service_account_files: list[dict] | None = None  # Standalone SA JSON key files
    # SSH key bundles written directly into ~/.ssh/ (never into workspace/credentials/).
    # Each entry: {credential_id, private_key, public_key, passphrase, host_aliases}.
    # The private key and passphrase are NOT exposed to scripts via credentials.json —
    # they only live as on-disk files for standard SSH tools to consume.
    ssh_keys: list[dict] | None = None
    # `file` credentials written to credentials/files/<credential_id>/<filename>.
    # Each entry: {credential_id, filename, content_base64}. The content never
    # appears in credentials.json, which carries only `file_path` and metadata.
    secret_files: list[dict] | None = None


class FileNode(BaseModel):
    """Single file or folder node in workspace tree"""
    name: str
    type: str  # "file" | "folder"
    path: str  # Relative path from workspace root
    size: int | None = None  # Bytes (None for folders until summarized)
    modified: datetime | None = None
    children: list['FileNode'] | None = None  # Only for folders


class FolderSummary(BaseModel):
    """Summary statistics for a folder"""
    fileCount: int
    totalSize: int  # Bytes


class WorkspaceTreeResponse(BaseModel):
    """Complete workspace tree with main folders"""
    files: FileNode
    logs: FileNode
    scripts: FileNode
    docs: FileNode
    app_data: FileNode
    webapp: FileNode | None = None
    agent_api: FileNode | None = None
    summaries: dict[str, FolderSummary]


class AgentHandoverUpdate(BaseModel):
    """Update agent handover configuration"""
    handovers: list[dict]  # Array of {id, name, prompt} objects
    handover_prompt: str  # Prompt text to append to conversation mode system prompt


class AgentHandoverResponse(BaseModel):
    """Agent handover configuration response"""
    handovers: list[dict]
    handover_prompt: str


class FileUploadResponse(BaseModel):
    """Response for file upload endpoint"""
    path: str  # Relative path: ./uploads/document.pdf
    filename: str  # Final filename (may differ from requested if conflict)
    size: int  # File size in bytes
    message: str


# SQLite Database Models

class DatabaseTableEntry(BaseModel):
    """Simple table/view entry with name and type"""
    name: str
    type: str  # "table" | "view"


class SQLiteColumnInfo(BaseModel):
    """Column information for a SQLite table/view"""
    name: str
    type: str  # SQLite type: TEXT, INTEGER, REAL, BLOB, NULL
    nullable: bool
    primary_key: bool


class SQLiteTableInfo(BaseModel):
    """Information about a table or view in SQLite database"""
    name: str
    type: str  # "table" | "view"
    columns: list[SQLiteColumnInfo]


class SQLiteDatabaseSchema(BaseModel):
    """Complete schema information for a SQLite database"""
    path: str  # Relative path to database file
    tables: list[SQLiteTableInfo]
    views: list[SQLiteTableInfo]


class SQLiteQueryRequest(BaseModel):
    """Request to execute SQL query on SQLite database"""
    path: str  # Relative path to SQLite file
    query: str  # SQL query to execute
    page: int | None = None  # Page number (1-based), None = no pagination
    page_size: int | None = None  # Rows per page, None = no pagination
    timeout_seconds: int = 30  # Query timeout


class SQLiteQueryResult(BaseModel):
    """Result from SQL query execution"""
    columns: list[str]  # Column names
    rows: list[list[Any]]  # Row data as list of lists
    total_rows: int  # Total row count (for SELECT queries)
    page: int | None  # Current page (None if no pagination)
    page_size: int | None  # Page size used (None if no pagination)
    has_more: bool  # Whether more pages exist
    execution_time_ms: float  # Query execution time
    query_type: str  # "SELECT" | "INSERT" | "UPDATE" | "DELETE" | "OTHER"
    rows_affected: int | None = None  # For DML queries
    error: str | None = None  # Error message if query failed
    error_type: str | None = None  # "syntax_error" | "timeout" | "file_error" | "execution_error"


# Plugin Models

class PluginInfo(BaseModel):
    """Information about a single plugin"""
    marketplace_name: str
    plugin_name: str
    path: str  # Full path in workspace: /app/workspace/plugins/[marketplace]/[plugin]
    conversation_mode: bool
    building_mode: bool
    version: str | None = None
    commit_hash: str | None = None


class PluginGitCoords(BaseModel):
    """Git coordinates for fetching a marketplace plugin's files."""
    url: str                      # Repo to clone (marketplace repo or external plugin repo)
    ref: str | None = None        # Commit hash (preferred) or branch to check out
    subdir: str = ""              # Subdirectory within the repo holding the plugin files


class PluginArchiveCoords(BaseModel):
    """Where a ``catalog`` plugin's files are fetched from, and how to trust them.

    ``sha256`` is over the exact bytes the backend will serve and is verified
    before anything is extracted; ``ref`` is the immutable skill-package
    revision id, which doubles as the ``.cinna_plugin_ref`` idempotency marker
    (unlike a git branch it can never move, so a matching marker is proof the
    files on disk are the right ones).
    """
    url: str
    sha256: str
    ref: str
    description: str | None = None


class PluginManifestEntry(BaseModel):
    """One plugin in the workspace plugin manifest.

    Source-agnostic on-disk layout: files always land at
    /app/workspace/plugins/<marketplace_name>/<plugin_name>/.
    """
    marketplace_name: str
    plugin_name: str
    source: str = "marketplace"   # "marketplace" | "bundle" | "catalog"
    git: PluginGitCoords | None = None  # None for bundle/catalog source
    # Set only for source="catalog". None on a catalog entry means the backend
    # could not resolve the revision (package or snapshot gone) — the installer
    # reports it as a failure rather than pruning the skill away.
    archive: PluginArchiveCoords | None = None
    conversation_mode: bool = True
    building_mode: bool = True
    disabled: bool = False
    version: str | None = None
    commit_hash: str | None = None
    # The plugin's MCP servers that Cinna signs in to (plugin_mcp.py):
    # server name → {"mode": "proxy" | "hidden", "link_id": …}.
    mcp: dict[str, Any] | None = None


class PluginManifest(BaseModel):
    """Backend-authored plugin manifest pushed to /config/plugins.

    Replaces the old base64 file-push payload: carries git coordinates +
    flags, not file bytes. The container install routine materializes files
    and regenerates settings.json from this.
    """
    plugins: list[PluginManifestEntry] = []
    allowed_tools: list[str] | None = None  # Merged into settings.json (pass-through)
    github: bool = False  # A plugin needs a GitHub repository: set up gh and git


class PluginInstallResult(BaseModel):
    """Per-plugin result returned by the container install routine."""
    plugin_name: str
    marketplace_name: str
    source: str = "marketplace"
    status: str  # "installed" | "failed" | "skipped"
    error_message: str | None = None


class PluginsInstallResponse(BaseModel):
    """Response of POST /config/plugins after running the install routine."""
    status: str
    results: list[PluginInstallResult] = []
    installed_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0


class PluginsSettingsResponse(BaseModel):
    """Current plugins settings"""
    active_plugins: list[PluginInfo]


class McpServerManifestEntry(BaseModel):
    """One credential-derived remote MCP server in the per-mode manifest.

    Built by the backend's ``collect_mcp_provider_manifest``. ``headers`` may
    carry an ``Authorization: Bearer …`` token — the only place an
    mcp_provider token reaches the container, mirroring the embedded LLM key in
    opencode.json. Files are written 0o600.
    """
    key: str                         # namespaced SDK server key (cinna_mcp_<id>)
    url: str                         # container-reachable endpoint URL
    transport: str = "streamable-http"  # "streamable-http" | "sse"
    headers: dict[str, str] = {}


class McpServerManifest(BaseModel):
    """Backend-authored per-mode MCP-provider manifest pushed to
    ``/config/mcp-servers``.

    Persisted by the env-core as the ``user_mcp.json`` baseline; the SDK
    adapters merge the matching mode's entries into the runtime MCP config at
    session start (RD-5).
    """
    conversation: list[McpServerManifestEntry] = []
    building: list[McpServerManifestEntry] = []


class McpServersResponse(BaseModel):
    """Response of POST /config/mcp-servers."""
    status: str
    conversation_count: int = 0
    building_count: int = 0


class SkillIssuePublic(BaseModel):
    """One flagged condition on a skill: a stable code plus a human sentence.

    Mirrors ``skill_manifest.SkillIssue``. The ``code`` is the contract a client
    branches on (status tone, disabled verbs); ``message`` is what a person
    reads; ``paths`` is populated only for ``code="secrets"``.
    """
    code: str
    message: str = ""
    paths: list[str] = []


class SkillCredentialDeclaration(BaseModel):
    """One credential slot a skill declares in its ``SKILL.md`` frontmatter.

    Non-secret by construction: a slot is a ``Credential.service_uri`` value
    and a credential type, never a value.
    """
    slot: str
    type: str
    description: str | None = None


class SkillEntry(BaseModel):
    """One row of the agent's skill index, as env-core reports it.

    Shape-identical to ``skill_manifest.SkillEntry.to_dict()`` — the parser is
    the authority, this model only types it for FastAPI. ``frontmatter`` is
    deliberately absent: the index is metadata for the UI, and a skill body's
    custom keys are none of the backend's business until the catalog publishes
    them.
    """
    name: str
    description: str = ""
    source: str = "local"          # "local" | "plugin" | "catalog"
    plugin_ref: str | None = None  # "<marketplace>/<plugin>" for plugin skills
    path: str = ""
    has_scripts: bool = False
    has_dashboards: bool = False
    user_invocable: bool = True
    model_invocable: bool = True
    size_bytes: int = 0
    error: SkillIssuePublic | None = None
    warning: SkillIssuePublic | None = None
    secret_paths: list[str] = []
    credentials: list[SkillCredentialDeclaration] = []


class SkillsIndexResponse(BaseModel):
    """Response of GET /config/skills.

    ``hash`` is the workspace ``skills/`` tree hash — the backend cache
    short-circuits on it, so it must move whenever the tree does and must NOT
    move for anything else (plugin skills are therefore not folded into it;
    a plugin change already forces its own resync).
    """
    hash: str
    skills: list[SkillEntry] = []
    errors: list[str] = []


class CommandStreamRequest(BaseModel):
    """Request to stream a shell command execution via SSE."""
    command: str                         # Full shell command string to execute
    exec_id: str                         # UUID string for interrupt routing
    timeout: int = 300                   # Timeout in seconds; enforced by asyncio.wait_for
    max_output_bytes: int = 262144       # 256 KB output cap; enforced by byte tracking
