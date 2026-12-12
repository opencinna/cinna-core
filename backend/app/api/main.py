from fastapi import APIRouter

from app.api.routes import (
    a2a,
    access_tokens,
    addons,
    admin_ai_keys,
    admin_environments,
    admin_ai_providers,
    admin_llm_providers,
    admin_oauth_apps,
    admin_routing,
    admin_user_groups,
    brand_theme,
    capabilities,
    capabilities_agent_tools,
    agent_api,
    agent_api_public,
    agent_api_request_tools,
    agent_dashboards,
    agent_dashboard_tools,
    dashboard_chat,
    artifact_agent_api,
    artifact_links,
    artifacts,
    agent_git,
    agent_skills,
    agent_status,
    agent_webhooks,
    app_data,
    app_sync,
    bundles,
    catalog,
    catalog_items,
    cli,
    activities,
    agents,
    agentic_teams,
    ai_credentials,
    app_auth,
    credentials,
    credential_shares,
    desktop_auth,
    desktop_download,
    environments,
    external_a2a,
    external_account_config,
    external_credentials,
    external_agents,
    identity,
    identity_contacts,
    improvement_requests,
    installs,
    acp_connectors,
    mcp_connectors,
    mcp_consent,
    mcp_directory,
    mcp_providers,
    events,
    files,
    github,
    guest_shares,
    input_tasks,
    invitations,
    knowledge,
    knowledge_sources,
    llm_plugins,
    login,
    mail_servers,
    mfa,
    messages,
    user_messages,
    user_message_agent_tools,
    notification_settings,
    oauth,
    oauth_apps,
    oauth_credentials,
    agent_env_credentials,
    agent_github,
    plugin_mcp_proxy,
    plugin_needs,
    private,
    security_events,
    server_config,
    server_channels,
    sessions,
    shared_workspace,
    skills,
    ssh_keys,
    task_agent_api,
    task_protocol_api,
    task_triggers,
    user_channels,
    users,
    user_dashboards,
    dashboard_tiles,
    user_groups,
    user_workspaces,
    utils,
    voice_transcription,
    webhooks,
    webapp,
    webapp_chat,
    webapp_interface_config,
    webapp_public,
    webapp_share,
    workspace,
)
from app.api.routes.guest_shares import guest_router as guest_share_auth_router
from app.api.routes.webapp_share import public_router as webapp_share_public_router
from app.core.config import settings

api_router = APIRouter()
api_router.include_router(login.router)
api_router.include_router(oauth.router)
api_router.include_router(users.router)
# Anonymous invitation lookup/accept. Its own module and its own tag so the
# generated client keeps the public surface separate from the superuser one
# on /users/*, and so the non-enumeration rules stay in one file.
api_router.include_router(invitations.router)
# MFA enrollment / management routes — must register before app_data so
# the more-specific /users/me/mfa/* prefix wins over /users/me/* wildcards.
api_router.include_router(mfa.router)
api_router.include_router(app_data.router)  # Must be after users.router (shares /users/me/* prefix space)
api_router.include_router(utils.router)
api_router.include_router(agent_status.router)   # Must be before agents.router — /agents/status vs /agents/{id}
api_router.include_router(agent_skills.router)
# Skills catalog. Two routers under one `skills` tag → one SkillsService in the
# generated client: the catalog itself, and the agent-scoped publish/install
# verbs that write catalog state.
api_router.include_router(skills.router)
api_router.include_router(skills.agent_router)
api_router.include_router(agents.router)
api_router.include_router(installs.router)  # Bundle install actions on /agents/{id}
api_router.include_router(agent_git.router)  # Git-backed checkout/pull/push on /agents
api_router.include_router(bundles.router)
api_router.include_router(catalog_items.router)  # Must be before catalog.router — /catalog/items vs /catalog/{bundle_id}
api_router.include_router(catalog.router)
api_router.include_router(agent_webhooks.router)
api_router.include_router(agent_api.router)  # /agents/{id}/agent-api/* (owner preview + tokens)
api_router.include_router(agent_api_public.router)  # /agent-api/{id}/* (consumer, token auth)
api_router.include_router(agentic_teams.router)
api_router.include_router(access_tokens.router)
api_router.include_router(guest_shares.router)
api_router.include_router(guest_share_auth_router)
api_router.include_router(credential_shares.router)  # Must be before credentials.router for /shared-with-me
api_router.include_router(credentials.router)
api_router.include_router(ai_credentials.router)
api_router.include_router(oauth_credentials.router, prefix="/credentials", tags=["credentials"])
api_router.include_router(ssh_keys.router)
api_router.include_router(github.router)
api_router.include_router(environments.router)
api_router.include_router(environments.console_ws_router)
# Voice transcription relay: WS /speech/stream + GET /speech/usage, and the
# superuser /admin/voice-transcription/* helpers.
api_router.include_router(voice_transcription.router)
api_router.include_router(voice_transcription.admin_router)
api_router.include_router(sessions.router)
# Improvement requests span /sessions/*, /agents/*, and /improvement-requests/*,
# so the router carries no prefix. Registered after sessions/agents; neither of
# those declares a colliding path, so nothing here is shadowed.
api_router.include_router(improvement_requests.router)
api_router.include_router(messages.router)
api_router.include_router(workspace.router)
# Dashboard chat + component-ref resolve, before the ``/dashboards/{id}`` routes.
api_router.include_router(dashboard_chat.router)
api_router.include_router(user_dashboards.router)
# Agent-component tiles (``/dashboards/{id}/blocks/{id}/component/*``) and the
# agent-scoped component routes (``/agents/{id}/dashboards/*``).
api_router.include_router(dashboard_tiles.router)
api_router.include_router(agent_dashboards.router)
# The agent's tile tools (``/agent/dashboards/*``, agent-env token).
api_router.include_router(agent_dashboard_tools.router)
# The agent's messages_send tool (``/agent/messages/drafts``, agent-env token).
api_router.include_router(user_message_agent_tools.router)
# The producer's capability-request tools (``/agent/api-requests/*``, agent-env token).
api_router.include_router(agent_api_request_tools.router)
api_router.include_router(capabilities_agent_tools.router)  # /agent/capabilities (env tools)
api_router.include_router(user_workspaces.router)
api_router.include_router(notification_settings.router)
api_router.include_router(activities.router)
api_router.include_router(security_events.router)
api_router.include_router(events.router)
api_router.include_router(knowledge.router)
api_router.include_router(knowledge_sources.router)
api_router.include_router(admin_environments.router)
api_router.include_router(admin_llm_providers.router)
api_router.include_router(admin_oauth_apps.router)  # /admin/oauth-apps (superuser)
api_router.include_router(oauth_apps.router)  # /oauth-apps (enabled apps, signed-in users)
# /admin/ai-providers/* — the provider surface, including the adapters
# projection that used to live on /admin/provider-adapters. Registered after
# admin_llm_providers only for readability; the two prefixes do not overlap.
api_router.include_router(admin_ai_providers.router)
# /admin/ai-credentials/keys/* — one resource per real API key. Separate from
# admin_llm_providers because the unit differs: that router administers records,
# this one the keys a record hands out, which for a minted provider is one per
# member.
api_router.include_router(admin_ai_keys.router)
api_router.include_router(admin_routing.router)
# /admin/user-groups/* — superuser group + membership management; the
# share-picker search for every authenticated user is /user-groups/search.
api_router.include_router(admin_user_groups.router)
api_router.include_router(user_groups.router)
api_router.include_router(server_config.router)
# /brand-theme (public) and /admin/brand-theme/* (superuser).
api_router.include_router(brand_theme.router)
api_router.include_router(server_channels.router)
# Per-user channel settings on /users/me/channels/*. Separate router from
# server_channels: that one is superuser-only and its projections carry the
# webhook token, so the two must not share a response model by accident.
api_router.include_router(user_channels.router)
api_router.include_router(files.router)
api_router.include_router(llm_plugins.router)
api_router.include_router(plugin_needs.router)
api_router.include_router(addons.router)  # /addons/directory (Cinna Desktop Add picker)
api_router.include_router(capabilities.router)  # /capabilities (search, proposals, trust)
api_router.include_router(mcp_directory.router)  # /mcp-directory/* (superuser)
api_router.include_router(input_tasks.router)
# Before task_agent_api: its /agent/tasks/{task_id}/... patterns would capture /protocol/*.
api_router.include_router(task_protocol_api.router)
api_router.include_router(task_agent_api.router)
api_router.include_router(agent_env_credentials.router)
api_router.include_router(agent_github.router)
api_router.include_router(plugin_mcp_proxy.router)
api_router.include_router(task_triggers.router, prefix="/tasks", tags=["task-triggers"])
api_router.include_router(webhooks.router, prefix="/hooks", tags=["webhooks"])
api_router.include_router(mail_servers.router)
api_router.include_router(webapp.router)
api_router.include_router(webapp_interface_config.router)
api_router.include_router(webapp_share.router)
api_router.include_router(webapp_share_public_router)
api_router.include_router(webapp_chat.router)
api_router.include_router(webapp_public.router)
api_router.include_router(shared_workspace.router)
api_router.include_router(a2a.router)        # /a2a/{agent_id}/ (latest / v1.0)
api_router.include_router(a2a.v1_router)     # /a2a/v1.0/{agent_id}/
api_router.include_router(a2a.v03_router)    # /a2a/v0.3/{agent_id}/
api_router.include_router(acp_connectors.router)
api_router.include_router(mcp_connectors.router)
api_router.include_router(mcp_consent.router)
api_router.include_router(mcp_providers.router)  # /mcp-providers/* (consumer connect helper)
api_router.include_router(identity.router)
api_router.include_router(identity_contacts.router)
api_router.include_router(cli.router)
api_router.include_router(desktop_auth.router)
api_router.include_router(desktop_download.router)  # /desktop/download (public installer redirect)
api_router.include_router(app_auth.router)
api_router.include_router(app_sync.router)
api_router.include_router(external_agents.router)
api_router.include_router(external_account_config.router)
api_router.include_router(external_credentials.router)
api_router.include_router(external_a2a.router)
api_router.include_router(artifacts.router)
api_router.include_router(artifact_links.router)
api_router.include_router(artifact_agent_api.router)
api_router.include_router(artifact_agent_api.environment_router)
api_router.include_router(user_messages.router)


if settings.ENVIRONMENT == "local":
    api_router.include_router(private.router)
