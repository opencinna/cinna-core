"""Wire shapes of an agent's plugin set-up checklist (no tables)."""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import model_validator
from sqlmodel import Field, SQLModel

from app.models.agents.addons import AddonCredentialIssuePublic


class PluginNeedsGitHub(SQLModel):
    """The agent owner's GitHub sign-in, and whether the agent may use it."""

    enabled: bool
    state: Literal["signed_out", "connected", "reconnect"]
    #: ``None`` for anybody but the owner.
    login: str | None = None
    #: Since somebody else used the agent, its plugins get no sign-in until the
    #: owner allows it again. ``None`` also when no plugin would want one.
    closed_at: datetime | None = None


class PluginNeedsRepository(SQLModel):
    role: str
    #: ``None``: not chosen yet, or hidden from a caller who isn't the owner.
    url: str | None = None
    #: The url's account; without a url, the account the plugin suggests.
    owner: str | None = None
    access: Literal["read", "write"]
    description: str | None = None
    #: The plugin sets the url: the owner confirms it instead of choosing.
    fixed: bool
    status: Literal[
        "ready",
        "needs_choice",
        "needs_sign_in",
        "needs_reconnect",
        "needs_access",
        "unsupported_host",
        "unknown",
    ]
    #: Where the owner lets Cinna's GitHub app in; only with ``needs_access``.
    install_url: str | None = None


class PluginNeedsMcpServer(SQLModel):
    server: str
    description: str | None = None
    status: Literal["ready", "needs_sign_in", "error", "unknown"]
    message: str | None = None
    #: The host that signs the owner in; ``None`` unless Cinna manages it.
    sign_in_host: str | None = None


class PluginMcpSignInPublic(SQLModel):
    """A sign-in to a plugin's MCP server, ready for the owner's browser."""

    authorize_url: str
    #: Where that url leads, to be shown before it is opened.
    sign_in_host: str
    #: The MCP server's own host, to be shown beside ``sign_in_host``.
    server_host: str
    #: The two are of unrelated sites: the server sends its users elsewhere.
    cross_site: bool
    credential_id: uuid.UUID


class PluginNeedsItem(SQLModel):
    """What one installed plugin needs, and whether the user has to do anything."""

    link_id: uuid.UUID
    #: ``<name>@<marketplace>``
    plugin: str
    title: str
    #: False: there is a step the user can take.
    ready: bool
    credentials: list[AddonCredentialIssuePublic] = Field(default_factory=list)
    repositories: list[PluginNeedsRepository] = Field(default_factory=list)
    mcp: list[PluginNeedsMcpServer] = Field(default_factory=list)


class AgentPluginNeedsPublic(SQLModel):
    github: PluginNeedsGitHub
    plugins: list[PluginNeedsItem]


class PluginRepositoryBind(SQLModel):
    #: ``null`` clears the choice, or takes the confirmation back.
    url: str | None
    #: What the caller was shown the plugin asks for; required with a url. A
    #: plugin that changed since answers 409 ``changed``.
    access: Literal["read", "write"] | None = None

    @model_validator(mode="after")
    def _access_with_url(self) -> "PluginRepositoryBind":
        if self.url is not None and self.access is None:
            raise ValueError("access is required with a url")
        return self
