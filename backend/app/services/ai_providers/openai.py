"""OpenAI provider adapter and its key provisioner.

WHAT A MINTED KEY CARRIES
-------------------------
**Chat-only by default.** A Provider with ``chat_only`` (the create default for
this type) mints each member a key restricted to :data:`CHAT_ONLY_SCOPES` —
model listing plus the inference endpoints — by creating the service account,
creating a *scoped* key on it, and deleting the full-access key the create
returned. The ref records ``access: "chat_only"`` and the granted scopes.

``scopes_granted`` is the requested list once the scoped-key create answered
200: the vendor echoes no scopes on create or read, and rejects any unknown
scope with a 400, so the 200 is the only grant evidence there is. Containers
stay reachable from a chat-only key — the vendor gates them by
``api.responses.read``, which Responses itself needs.

**Full access** is what a Provider with ``chat_only=false`` mints, what a
rotate with ``chat_only=false`` mints, and what every key minted before scoping
existed carries: write access to the project's API resources, recorded as
``access: "full"`` (legacy refs carry no ``access`` and are read by
:func:`~app.services.ai_providers.base.key_access`).

Either way the project's monthly spend limit bounds the blast radius, and it is
checked *before* a key exists.

**Cinna never sets that limit — it only reads it.** The administrator configures
it on the provider's console, which is the only place it can be authoritative:
the same organisation is reachable from the console and from any number of other
tools, so a threshold stored on this side is a second copy that goes stale
without anything noticing. There is no local value and no fallback.

ONE PROJECT
-----------
Single-project only. A project per user was considered and dropped: projects
cannot be deleted (archive only, and archive is irreversible), the ceiling is
about 2,000 per organisation, and archived projects are retained — so
project-per-user is a one-way ratchet that buys roughly 2,000 *lifetime*
provisions and two permanent failure classes no retry can resolve. Service
accounts have no documented ceiling, are genuinely deletable, and per-user cost
attribution is available under one project anyway.
"""
from __future__ import annotations

import logging

from app.models.credentials.ai_credential import AICredentialType
from app.services.ai_providers import _http
from app.services.ai_providers.base import (
    BaseProviderAdapter,
    MintCheckpoint,
    MintedKey,
    ProbeResult,
    ProviderAdminError,
    ProvisionScope,
    SpendLimitStatus,
)

logger = logging.getLogger(__name__)

_MODELS_URL = "https://api.openai.com/v1/models"
_ADMIN_BASE = "https://api.openai.com/v1/organization"

#: The scopes a chat-only key is created with.
#:
#: Source: ``GET /v1/organization/projects/{id}/roles`` — the permissions of the
#: project *member* role that cover model listing and inference. Probed live
#: (feature facts 5): ``GET /v1/models`` answers 200 and the admin/file
#: endpoints 403 with such a key. The POST inference lanes are unverified until
#: the orchestrator's billable lane B1 runs. Containers are not deniable while
#: Responses is allowed (both gate on ``api.responses.read``).
#:
#: A vendor that renames one of these answers the scoped-key create with a 400,
#: which is mapped to ``scopes_rejected`` by status, never by message text.
CHAT_ONLY_SCOPES: tuple[str, ...] = (
    "api.model.read",
    "api.model.audio.request",
    "api.model.chat_completions.request",
    "api.model.embeddings.request",
    "api.model.images.request",
    "api.model.realtime.request",
    "api.responses.read",
    "api.responses.write",
)

_PROJECT_ID_REQUIRED = (
    "A per-user-keys provider needs the project id it mints into; the "
    "project's spend limit is what bounds every key it creates."
)


def _list_models_blocking(api_key: str) -> list[str]:
    """List OpenAI models via GET /v1/models.

    ``httpx`` rather than the ``openai`` SDK, which is only present transitively
    today (via litellm) and is not a declared dependency.
    """
    payload = _http.get_json(_MODELS_URL, {"Authorization": f"Bearer {api_key}"})
    return _http.ids_from_openai_shape(payload)


class OpenAIKeyProvisioner:
    """Creates and destroys one service account per user, in one project.

    Every call goes over plain ``httpx``. The ``openai`` package is pinned at a
    version whose ``resources/`` contains no administration namespace at all, and
    is present only transitively (via litellm) — promoting a transitive pin
    across three major versions to reach four endpoints is the wrong trade, and
    it is the decision this tree already made and wrote down for the model
    listers.
    """

    # The provider has two create endpoints and they return the secret in two
    # different places: creating a service account nests it at
    # ``api_key.value``, while creating a key on an *existing* service account
    # returns a flat top-level ``value``. Both are used (the second for a
    # chat-only key), and each has its own parser — one that "handles both"
    # reads whichever field it finds and cannot tell a shape change from a
    # missing secret.

    supports_scoped_keys = True
    scoped_keys_forced = False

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
        """The one place this provisioner touches the network.

        Every administration call goes through here, which is what makes the rest
        of this class testable without a network and without patching a module
        attribute: a test subclasses it and overrides ``_call`` alone, so the
        spend-cap predicate, the null-secret rejection, the two distinct response
        parsers and the external-ref shape all still run for real. A stub that
        replaced ``mint`` instead would be testing the stub.
        """
        return await _http.admin_request(
            method,
            f"{_ADMIN_BASE}{path}",
            headers=self._headers(secret),
            json_body=json_body,
            absent_on_404=absent_on_404,
        )

    def _project_id(self, config: dict) -> str:
        project_id = (config or {}).get("project_id")
        if not project_id:
            raise ProviderAdminError("no_project_configured")
        return str(project_id)

    def default_config(self) -> dict:
        """No defaults: the project id is the admin's to name."""
        return {}

    def validate_config(self, config: dict) -> None:
        """A minting OpenAI Provider names the project it mints into."""
        if not str((config or {}).get("project_id") or "").strip():
            raise ValueError(_PROJECT_ID_REQUIRED)

    async def apply_key_policy(
        self, secret: str, external_ref: dict, config: dict
    ) -> None:
        """Nothing per key: the cap is the project's, set on the console."""
        return None

    def config_schema(self) -> dict:
        """What an administrator must supply to connect an organisation."""
        return {
            "fields": [
                {
                    "name": "project_id",
                    "label": "Project ID",
                    "required": True,
                    "help": (
                        "The project minted keys are created in. Set its monthly "
                        "spend limit in the OpenAI console — Cinna reads that "
                        "limit and will not mint into an uncapped project."
                    ),
                },
                {
                    "name": "organization_id",
                    "label": "Organization ID",
                    "required": False,
                },
            ]
        }

    async def verify_admin_access(
        self, secret: str, config: dict
    ) -> str:
        """Read-only administration call. Returns the project id it reached."""
        project_id = self._project_id(config)
        payload = await self._call(
            "GET", f"/projects/{project_id}", secret=secret
        )
        if not isinstance(payload, dict) or not payload.get("id"):
            raise ProviderAdminError("provider_error", "unexpected project shape")
        return str(payload["id"])

    async def verify_spend_limit(
        self, secret: str, config: dict
    ) -> SpendLimitStatus:
        """Read the project's spend limit.

        A project with no limit comes back as ``absent`` — an explicit state, not
        a ``None`` for a caller to interpret. Whether any of these counts as a cap
        is :attr:`SpendLimitStatus.is_capped`'s business, not this method's.
        """
        project_id = self._project_id(config)
        payload = await self._call(
            "GET",
            f"/projects/{project_id}/spend_limit",
            secret=secret,
            absent_on_404=True,
        )
        if not isinstance(payload, dict):
            return SpendLimitStatus(enforcement_status="absent")
        enforcement = payload.get("enforcement")
        status = "inactive"
        if isinstance(enforcement, dict) and enforcement.get("status"):
            status = str(enforcement["status"])
        threshold = payload.get("threshold_amount")
        return SpendLimitStatus(
            enforcement_status=status,
            threshold_cents=int(threshold) if threshold is not None else None,
            currency=payload.get("currency"),
            interval=payload.get("interval"),
        )

    async def mint(
        self,
        secret: str,
        *,
        label: str,
        scope: ProvisionScope,
        checkpoint: MintCheckpoint | None = None,
    ) -> MintedKey:
        """Create one service account and return its key.

        **Refuses to mint into an uncapped project**, checked here rather than at
        the call site so there is one implementation of the precondition and no
        second opinion about what "capped" means.

        ``scope.chat_only`` selects the scoped sequence
        (:meth:`_narrow_to_chat_only`). **A full-access key is never returned
        when a chat-only one was asked for**: every failure on that path deletes
        the service account (and with it every key on it) and raises.
        """
        config = scope.config or {}
        project_id = self._project_id(config)

        limit = await self.verify_spend_limit(secret, config)
        if not limit.is_capped:
            raise ProviderAdminError("project_not_capped")

        payload = await self._call(
            "POST",
            f"/projects/{project_id}/service_accounts",
            secret=secret,
            # ``create_service_account_only`` is deliberately NOT sent: with it,
            # the response's ``api_key`` is null and there is no secret to
            # return. The create endpoint takes no ``scopes``; a chat-only key
            # is a second create on the service account, below.
            json_body={"name": label},
        )
        if not isinstance(payload, dict):
            raise ProviderAdminError("provider_error", "unexpected create shape")

        service_account_id = payload.get("id")
        api_key = payload.get("api_key")

        if scope.chat_only:
            return await self._narrow_to_chat_only(
                secret,
                project_id=project_id,
                label=label,
                service_account_id=(
                    str(service_account_id) if service_account_id else None
                ),
                full_key_id=(
                    str(api_key.get("id") or "") or None
                    if isinstance(api_key, dict)
                    else None
                ),
                full_key_returned=isinstance(api_key, dict),
                checkpoint=checkpoint,
            )

        # ``api_key`` is nullable in the provider's own schema. A null here is a
        # hard failure, never an empty key: an empty key stored on a child row is
        # indistinguishable from a real one until the moment somebody uses it.
        if not isinstance(api_key, dict) or not api_key.get("value"):
            raise ProviderAdminError("no_secret_returned")
        # **A missing id is representable, never an empty string.** It used to be
        # ``str(service_account_id or "")``, which put a falsy placeholder where
        # a handle belongs and made an absent id indistinguishable from a
        # provider that returned one. ``api_key_id`` immediately below has
        # always been nullable for exactly this reason; the two now agree.
        #
        # Not a raise, deliberately, and this is the one case where refusing the
        # response is the worse option. The service account already exists at the
        # provider by the time this line runs; raising discards the only two
        # handles we will ever have for it (``project_id`` and ``api_key_id``)
        # and leaves the key live with nothing but the provider's own console
        # naming it. Recording ``None`` keeps the mint honest in both directions:
        # the member gets the working key they were promised, ``revoke`` fails
        # loudly with a ``revoke_failed`` event carrying what handles there are,
        # and the gap is logged here rather than being discovered at revoke time.
        if not service_account_id:
            logger.error(
                "OpenAI create-service-account returned no id for project %s; "
                "the minted key cannot be revoked through the administration "
                "API and must be destroyed by hand.", project_id,
            )

        return MintedKey(
            api_key=str(api_key["value"]),
            external_ref={
                "project_id": project_id,
                "service_account_id": (
                    str(service_account_id) if service_account_id else None
                ),
                "api_key_id": str(api_key.get("id") or "") or None,
                # A full-access key: no scope list was sent.
                "scopes_requested": [],
                "scopes_granted": None,
                "access": "full",
            },
        )

    async def _narrow_to_chat_only(
        self,
        secret: str,
        *,
        project_id: str,
        label: str,
        service_account_id: str | None,
        full_key_id: str | None,
        full_key_returned: bool,
        checkpoint: MintCheckpoint | None,
    ) -> MintedKey:
        """The scoped sequence (decision P-1, D6), after the account exists.

        1. Name the service account in a committed ref (``checkpoint``) before
           any further vendor call, so a crash from here on leaves a row the
           next attempt's stale-revoke can clean up.
        2. Create a key with :data:`CHAT_ONLY_SCOPES` on that account.
        3. Delete the full-access key the account create returned.

        Any failure deletes the service account and raises; if that delete
        fails too the error is ``scoped_mint_cleanup_failed`` and the
        checkpointed ref is what names the account for the next attempt.

        ``full_key_returned`` is whether the create answered with an
        ``api_key`` object at all. Null means no full-access key exists, so
        there is nothing to delete and the scoped key is the only one. An
        object without an ``id`` is a live full-access key we cannot delete by
        handle: the whole service account goes, and the mint fails
        ``no_key_handle`` (D6 — a full-access key never outlives a chat-only
        mint).
        """
        if not service_account_id:
            # No handle for the account, so nothing to scope and nothing to
            # delete it by. Destroy the full key by its own id if we have one.
            if full_key_id:
                try:
                    await self._call(
                        "DELETE",
                        f"/projects/{project_id}/api_keys/{full_key_id}",
                        secret=secret,
                        absent_on_404=True,
                    )
                except ProviderAdminError:
                    logger.error(
                        "OpenAI create-service-account returned no id for "
                        "project %s and its full-access key %s could not be "
                        "deleted; destroy it by hand.",
                        project_id, full_key_id,
                    )
            raise ProviderAdminError("no_service_account_id")

        scopes = list(CHAT_ONLY_SCOPES)
        if checkpoint is not None:
            kept = await checkpoint(
                {
                    "project_id": project_id,
                    "service_account_id": service_account_id,
                    "api_key_id": full_key_id,
                    "scopes_requested": scopes,
                    "scopes_granted": None,
                    "access": "full",
                    "stage": "service_account_created",
                }
            )
            if not kept:
                await self._delete_service_account(
                    secret, project_id, service_account_id
                )
                raise ProviderAdminError("claim_lost")

        if full_key_returned and not full_key_id:
            await self._delete_service_account(
                secret, project_id, service_account_id
            )
            raise ProviderAdminError("no_key_handle")

        try:
            payload = await self._call(
                "POST",
                f"/projects/{project_id}/service_accounts/"
                f"{service_account_id}/api_keys",
                secret=secret,
                json_body={"name": label, "scopes": scopes},
            )
        except ProviderAdminError as exc:
            await self._delete_service_account(
                secret, project_id, service_account_id
            )
            raise ProviderAdminError(
                "scopes_rejected"
                if exc.http_status == 400
                else "scoped_key_failed",
                http_status=exc.http_status,
            ) from exc

        scoped_value, scoped_id = self._parse_scoped_key(payload)
        if not scoped_value:
            await self._delete_service_account(
                secret, project_id, service_account_id
            )
            raise ProviderAdminError("no_secret_returned")

        if full_key_id:
            try:
                deleted = await self._call(
                    "DELETE",
                    f"/projects/{project_id}/api_keys/{full_key_id}",
                    secret=secret,
                )
            except ProviderAdminError:
                deleted = None
            if not (isinstance(deleted, dict) and deleted.get("deleted") is True):
                await self._delete_service_account(
                    secret, project_id, service_account_id
                )
                raise ProviderAdminError("full_key_delete_failed")

        return MintedKey(
            api_key=scoped_value,
            external_ref={
                "project_id": project_id,
                "service_account_id": service_account_id,
                "api_key_id": scoped_id,
                "scopes_requested": scopes,
                "scopes_granted": scopes,
                "access": "chat_only",
            },
        )

    @staticmethod
    def _parse_scoped_key(payload: object) -> tuple[str | None, str | None]:
        """The key-on-an-existing-service-account response: **flat** ``value``.

        Its own parser, deliberately — see the class comment. A nested
        ``api_key.value`` here is a shape change and reads as no secret.
        """
        if not isinstance(payload, dict):
            return None, None
        value = payload.get("value")
        key_id = payload.get("id")
        return (
            str(value) if value else None,
            str(key_id) if key_id else None,
        )

    async def _delete_service_account(
        self, secret: str, project_id: str, service_account_id: str
    ) -> None:
        """Undo a scoped mint that cannot finish. Raises
        ``scoped_mint_cleanup_failed`` when the vendor refuses the delete."""
        try:
            await self._call(
                "DELETE",
                f"/projects/{project_id}/service_accounts/{service_account_id}",
                secret=secret,
                absent_on_404=True,
            )
        except ProviderAdminError as exc:
            logger.error(
                "Could not delete OpenAI service account %s in project %s "
                "after a failed chat-only mint (%s); the next attempt revokes "
                "it from the recorded ref.",
                service_account_id, project_id, exc.code,
            )
            raise ProviderAdminError("scoped_mint_cleanup_failed") from exc

    async def revoke(self, secret: str, external_ref: dict) -> None:
        """Destroy the service account, and with it the key.

        A 404 is success: the thing we were asked to destroy is gone. Treating it
        as a failure would make an already-revoked key retry forever.
        """
        ref = external_ref or {}
        project_id = ref.get("project_id")
        service_account_id = ref.get("service_account_id")
        if not project_id or not service_account_id:
            raise ProviderAdminError("incomplete_external_ref")
        await self._call(
            "DELETE",
            f"/projects/{project_id}/service_accounts/{service_account_id}",
            secret=secret,
            absent_on_404=True,
        )


class OpenAIAdapter(BaseProviderAdapter):
    type = AICredentialType.OPENAI
    label = "OpenAI"
    account_config_display_name = "OpenAI"
    account_config_slug = "openai"
    sdk_engine = "opencode/openai"
    bag_key_api_key = "openai_api_key"

    # One of the two providers whose administration API can create a key (the
    # other is OpenRouter).
    key_provisioner = OpenAIKeyProvisioner()

    async def list_models(
        self, api_key: str, base_url: str | None = None
    ) -> ProbeResult:
        return await _http.run_listing(_list_models_blocking, api_key)
