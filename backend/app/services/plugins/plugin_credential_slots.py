"""Credential slots a marketplace plugin declares, and their OAuth app.

A plugin declares slots in ``.cinna-plugin/plugin.json`` and in its skills'
``SKILL.md`` ``credentials:`` blocks. The snapshot analyser stores them all on
``components["credentials"]`` (plugin first, then skills, not deduped); every
reader goes through :func:`merged_credential_slots` for the effective list.
"""

from collections.abc import Iterable
from typing import Any

from sqlmodel import Session

from app.models.credentials.oauth_app import OAuthAppRef
from app.services.credentials.oauth_app_service import OAuthAppService

OAUTH2_APP_TYPE = "oauth2_app"


def credential_slots(
    declarations: Iterable[dict[str, Any]], source: str
) -> list[dict[str, Any]]:
    """Parsed declarations as component slots ``{slot, type, description, source}``.

    ``source`` is ``"plugin"`` or ``"skill:<name>"``.
    """
    return [
        {
            "slot": item["slot"],
            "type": item["type"],
            "description": item.get("description"),
            "source": source,
        }
        for item in declarations
        if isinstance(item, dict) and item.get("slot") and item.get("type")
    ]


def merged_credential_slots(components: dict | None) -> list[dict[str, Any]]:
    """The effective slots of a plugin: deduped on ``(type, slot)``.

    The first occurrence wins; plugin-manifest slots come first, so
    ``.cinna-plugin/plugin.json`` wins on description over a skill.
    """
    raw = (components or {}).get("credentials") or []
    merged: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], int] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        slot, slot_type = item.get("slot"), item.get("type")
        if not isinstance(slot, str) or not isinstance(slot_type, str):
            continue
        key = (slot_type, slot)
        if key in seen:
            kept = merged[seen[key]]
            if not kept["description"] and item.get("description"):
                kept["description"] = item["description"]
            continue
        seen[key] = len(merged)
        merged.append(
            {
                "slot": slot,
                "type": slot_type,
                "description": item.get("description"),
                "source": item.get("source") or "plugin",
            }
        )
    return merged


def slots_to_specs(slots: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Frozen credential specs (``parse_credential_spec`` input) for slots."""
    return [
        {
            "name": slot["slot"],
            "type": slot["type"],
            "service_uri": slot["slot"],
            "description": slot.get("description"),
            "provided_by": "user",
            "source": slot.get("source"),
        }
        for slot in slots
    ]


def resolve_oauth_app(session: Session, slot: str) -> OAuthAppRef | None:
    """The best-matching enabled OAuth app for a slot URI, or None."""
    matches = OAuthAppService.match_enabled(session, slot)
    if not matches:
        return None
    return OAuthAppRef(id=matches[0].id, name=matches[0].name)
