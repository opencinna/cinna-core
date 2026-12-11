"""Which credentials are a user's sign-in to a plugin's MCP server.

Such a credential is never linked to an agent, written to an environment, shared
or matched to a credential slot: Cinna itself sends its token, to the one server
it is for. Everything that could let it out asks here.
"""
from sqlalchemy import Select
from sqlmodel import Session, col, select

from app.models.credentials.credential import Credential, CredentialType
from app.models.plugins.plugin_mcp_connection import PluginMcpConnection


def plugin_sign_in_ids() -> Select:
    """The ids of every such credential, for a ``NOT IN``."""
    return select(PluginMcpConnection.credential_id).where(  # type: ignore[return-value]
        col(PluginMcpConnection.credential_id).is_not(None)
    )


def is_plugin_sign_in(session: Session, credential: Credential) -> bool:
    if credential.type != CredentialType.MCP_PROVIDER:
        return False
    return (
        session.exec(
            select(PluginMcpConnection.id).where(
                PluginMcpConnection.credential_id == credential.id
            )
        ).first()
        is not None
    )
