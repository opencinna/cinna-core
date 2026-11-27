"""OpenRouter provider adapter and its key provisioner.

A **Provider type**, not a credential type. OpenRouter speaks the OpenAI REST
dialect, so every key minted through it lands on an ``openai_compatible`` child
credential pointed at :data:`OPENROUTER_BASE_URL` (decision D7). That is why the
adapter declares ``type = AICredentialType.OPENAI_COMPATIBLE`` and overrides
:attr:`provider_type` with ``"openrouter"``: the registry serves it only to
Provider lookups, so stubbing or resolving OpenRouter never replaces the plain
``openai_compatible`` credential adapter.

``minted`` only. One shared OpenRouter key is what it has always been: an
``openai_compatible`` fixed-key Provider with the base URL typed in.

WHAT A MINTED KEY CARRIES
-------------------------
An OpenRouter key is inference-only by nature — it cannot manage keys,
credits or the account — so every key is recorded ``access: "chat_only"`` and
the adapter forces it (``scoped_keys_forced``). Its blast radius is bounded by
the **per-key** spend limit the Provider's config names (``limit_usd`` /
``limit_reset``), which is set on the key at mint time and re-applied to every
existing key when the admin edits it.
"""
from __future__ import annotations

import logging

from app.models.credentials.ai_credential import AICredentialType
from app.services.ai_providers import _http
from app.services.ai_providers.base import (
    MintCheckpoint,
    MintedKey,
    ProviderAdminError,
    ProvisionScope,
    SpendLimitStatus,
)
from app.services.ai_providers.openai_compatible import OpenAICompatibleAdapter

logger = logging.getLogger(__name__)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

_DEFAULT_LIMIT_USD = 10
_DEFAULT_LIMIT_RESET = "monthly"
_LIMIT_RESETS = ("daily", "weekly", "monthly")


def _limit_usd(config: dict) -> float | None:
    """The configured per-key limit, or ``None`` when absent or unusable."""
    raw = (config or {}).get("limit_usd")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _limit_reset(config: dict) -> str | None:
    raw = (config or {}).get("limit_reset")
    return raw if raw in _LIMIT_RESETS else None


class OpenRouterKeyProvisioner:
    """Creates and destroys one OpenRouter API key per member.

    Every call goes through :meth:`_call` (plain ``httpx`` via
    ``_http.admin_request``), the same seam the OpenAI provisioner has: a test
    subclasses this and overrides ``_call`` alone, so the ref shape and the
    secret checks still run for real.

    The secret is a **management key** — it can create and delete keys but not
    call a model.
    """

    supports_scoped_keys = True
    scoped_keys_forced = True

    def _headers(self, secret: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
        }

    async def _call(
        self,
        method: str,
        path: str,
        *,
        secret: str,
        json_body: dict | None = None,
        absent_on_404: bool = False,
    ) -> dict | list | None:
        """The one place this provisioner touches the network."""
        return await _http.admin_request(
            method,
            f"{OPENROUTER_BASE_URL}{path}",
            headers=self._headers(secret),
            json_body=json_body,
            absent_on_404=absent_on_404,
        )

    def default_config(self) -> dict:
        return {
            "limit_usd": _DEFAULT_LIMIT_USD,
            "limit_reset": _DEFAULT_LIMIT_RESET,
        }

    def validate_config(self, config: dict) -> None:
        if _limit_usd(config) is None:
            raise ValueError(
                "An OpenRouter provider needs a spend limit per key (USD) "
                "greater than zero; every key it creates carries that limit."
            )

    def config_schema(self) -> dict:
        """What an administrator must supply to connect an OpenRouter account."""
        return {
            "fields": [
                {
                    "name": "limit_usd",
                    "label": "Spend limit per key (USD)",
                    "type": "number",
                    "required": True,
                    "default": _DEFAULT_LIMIT_USD,
                    "help": (
                        "Set on every key this provider creates. Changing it "
                        "updates the keys members already hold."
                    ),
                },
                {
                    "name": "limit_reset",
                    "label": "Limit resets",
                    "type": "select",
                    "options": [*_LIMIT_RESETS, None],
                    "required": False,
                    "default": _DEFAULT_LIMIT_RESET,
                },
            ]
        }

    async def verify_admin_access(self, secret: str, config: dict) -> str:
        """List keys — the cheapest call only a management key can make."""
        payload = await self._call("GET", "/keys", secret=secret)
        if not isinstance(payload, dict) or not isinstance(
            payload.get("data"), list
        ):
            raise ProviderAdminError("provider_error", "unexpected keys shape")
        return "openrouter"

    async def verify_spend_limit(
        self, secret: str, config: dict
    ) -> SpendLimitStatus:
        """No vendor call: the limit is per key, and it is ours to set.

        Capped iff the Provider's config names a positive ``limit_usd``.
        """
        limit = _limit_usd(config)
        if limit is None:
            return SpendLimitStatus(enforcement_status="absent")
        return SpendLimitStatus(
            enforcement_status="inactive",
            threshold_cents=round(limit * 100),
            currency="usd",
            interval=_limit_reset(config),
        )

    async def mint(
        self,
        secret: str,
        *,
        label: str,
        scope: ProvisionScope,
        checkpoint: MintCheckpoint | None = None,
    ) -> MintedKey:
        """Create one key carrying the Provider's per-key limit.

        One vendor call, so there is nothing to checkpoint between calls.
        """
        config = scope.config or {}
        limit = _limit_usd(config)
        if limit is None:
            raise ProviderAdminError("key_limit_not_configured")
        limit_reset = _limit_reset(config)

        payload = await self._call(
            "POST",
            "/keys",
            secret=secret,
            json_body={"name": label, "limit": limit, "limit_reset": limit_reset},
        )
        if not isinstance(payload, dict):
            raise ProviderAdminError("provider_error", "unexpected create shape")
        key = payload.get("key")
        if not key:
            raise ProviderAdminError("no_secret_returned")
        data = payload.get("data")
        key_hash = data.get("hash") if isinstance(data, dict) else None
        if not key_hash:
            # The key exists and nothing names it: the hash is the only handle
            # the management API accepts. Raising discards the secret rather
            # than storing a key nobody can revoke; the console is the record.
            logger.error(
                "OpenRouter create-key returned no hash for '%s'; the key "
                "cannot be revoked through the API and must be deleted by "
                "hand.", label,
            )
            raise ProviderAdminError("no_key_handle")

        return MintedKey(
            api_key=str(key),
            external_ref={
                "key_hash": str(key_hash),
                "limit_usd": limit,
                "limit_reset": limit_reset,
                "scopes_requested": [],
                "scopes_granted": None,
                "access": "chat_only",
            },
        )

    async def revoke(self, secret: str, external_ref: dict) -> None:
        """Delete the key. A 404 is success: it is already gone."""
        key_hash = (external_ref or {}).get("key_hash")
        if not key_hash:
            raise ProviderAdminError("incomplete_external_ref")
        await self._call(
            "DELETE", f"/keys/{key_hash}", secret=secret, absent_on_404=True
        )

    async def apply_key_policy(
        self, secret: str, external_ref: dict, config: dict
    ) -> None:
        """Re-apply the Provider's per-key limit to one existing key."""
        key_hash = (external_ref or {}).get("key_hash")
        if not key_hash:
            raise ProviderAdminError("incomplete_external_ref")
        limit = _limit_usd(config)
        if limit is None:
            # ``"limit": None`` would *remove* the cap at the vendor. A config
            # without a usable limit is a misconfiguration, never "uncapped".
            raise ProviderAdminError("key_limit_not_configured")
        await self._call(
            "PATCH",
            f"/keys/{key_hash}",
            secret=secret,
            json_body={"limit": limit, "limit_reset": _limit_reset(config)},
        )


class OpenRouterAdapter(OpenAICompatibleAdapter):
    """Provider type ``openrouter``; its children are ``openai_compatible``."""

    provider_type = "openrouter"  # type: ignore[assignment]
    type = AICredentialType.OPENAI_COMPATIBLE
    label = "OpenRouter"
    fixed_base_url = OPENROUTER_BASE_URL
    requires_base_url = False
    requires_model = True
    #: An OpenRouter Provider only mints; one shared OpenRouter key is an
    #: ``openai_compatible`` fixed key (decision P-8).
    supports_fixed_key = False
    key_provisioner = OpenRouterKeyProvisioner()
