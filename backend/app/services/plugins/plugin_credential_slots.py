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


def _with_extras(target: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """``target`` plus ``item``'s ``auth``/``fields`` when present (copied).

    The optional ``api_token`` slot keys (``.cinna-plugin/plugin.json`` only)
    are carried only when declared, so undeclared slots stay byte-identical.
    """
    if item.get("auth"):
        target["auth"] = dict(item["auth"])
    if item.get("fields"):
        target["fields"] = [dict(entry) for entry in item["fields"]]
    return target


def _merge_extras(kept: dict[str, Any], item: dict[str, Any]) -> None:
    """Merge a later duplicate's ``auth``/``fields`` into ``kept``.

    The first ``auth`` wins (a later one fills a missing one); ``fields`` are
    unioned by ``key``, the first occurrence winning.
    """
    if not kept.get("auth") and item.get("auth"):
        kept["auth"] = dict(item["auth"])
    extra = item.get("fields") or []
    if not extra:
        return
    fields = kept.setdefault("fields", [])
    known = {entry.get("key") for entry in fields}
    for entry in extra:
        if isinstance(entry, dict) and entry.get("key") not in known:
            known.add(entry.get("key"))
            fields.append(dict(entry))


def credential_slots(
    declarations: Iterable[dict[str, Any]], source: str
) -> list[dict[str, Any]]:
    """Parsed declarations as component slots ``{slot, type, description, source}``.

    ``source`` is ``"plugin"`` or ``"skill:<name>"``. ``auth``/``fields`` are
    added only when the declaration carries them.
    """
    return [
        _with_extras(
            {
                "slot": item["slot"],
                "type": item["type"],
                "description": item.get("description"),
                "source": source,
            },
            item,
        )
        for item in declarations
        if isinstance(item, dict) and item.get("slot") and item.get("type")
    ]


def merged_credential_slots(components: dict | None) -> list[dict[str, Any]]:
    """The effective slots of a plugin: deduped on ``(type, slot)``.

    The first occurrence wins; plugin-manifest slots come first, so
    ``.cinna-plugin/plugin.json`` wins on description over a skill. A later
    duplicate fills a missing description or ``auth`` and adds ``fields``
    whose ``key`` is new.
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
            _merge_extras(kept, item)
            continue
        seen[key] = len(merged)
        merged.append(
            _with_extras(
                {
                    "slot": slot,
                    "type": slot_type,
                    "description": item.get("description"),
                    "source": item.get("source") or "plugin",
                },
                item,
            )
        )
    return merged


def slots_to_specs(slots: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Frozen credential specs (``parse_credential_spec`` input) for slots.

    ``auth``/``fields`` keys are added only when the slot carries them, so a
    slot without them yields the same spec as before (no spurious
    ``has_update``).
    """
    return [
        _with_extras(
            {
                "name": slot["slot"],
                "type": slot["type"],
                "service_uri": slot["slot"],
                "description": slot.get("description"),
                "provided_by": "user",
                "source": slot.get("source"),
            },
            slot,
        )
        for slot in slots
    ]


def resolve_oauth_app(session: Session, slot: str) -> OAuthAppRef | None:
    """The best-matching enabled OAuth app for a slot URI, or None."""
    matches = OAuthAppService.match_enabled(session, slot)
    if not matches:
        return None
    return OAuthAppRef(id=matches[0].id, name=matches[0].name)
