"""Recording key-provisioner stub — the provider's HTTP replaced, nothing else.

WHY IT SUBCLASSES THE REAL PROVISIONER
--------------------------------------
The interesting logic in a provisioner is not the HTTP; it is everything wrapped
around it. The refusal to mint into a project whose spend limit exists but is not
being enforced. The rejection of a create response whose ``api_key`` is null,
rather than storing an empty key. The exact shape of the external ref, including
the ``scopes_requested`` / ``scopes_granted`` fields a later hardening pass will
fill in. A stub that replaced ``mint`` wholesale would test none of that — it
would test the stub, and every one of those rules would be free to rot.

So this overrides exactly one method: ``OpenAIKeyProvisioner._call``, the single
seam through which the real class reaches the network. Everything above it runs
for real.

It is also **not** a ``unittest.mock.patch`` on a module attribute. The stub is
installed through the registry override, so any call site that resolves an
adapter is intercepted no matter which module makes the call — and calls are
counted, so "the stub was never reached" fails loudly instead of passing quietly
while the suite talks to the real provider.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.services.ai_providers.base import ProviderAdminError
from app.services.ai_providers.openai import OpenAIKeyProvisioner
from app.services.ai_providers.openrouter import OpenRouterKeyProvisioner


def _http_error(status: int) -> ProviderAdminError:
    """What ``_http.admin_request`` raises for a vendor status we do not map.

    The code is the generic one and the status rides along, exactly as the
    real mapper builds it — the chat-only path branches on ``http_status``
    (a 400 on the scoped-key create is a scope rejection), never on text.
    """
    return ProviderAdminError("provider_error", f"HTTP {status}", http_status=status)


@dataclass
class AdminCall:
    """One recorded administration request."""

    method: str
    path: str
    json_body: dict | None = None


@dataclass
class ProvisionerRecorder:
    """The call log, plus the assertions worth having on it."""

    calls: list[AdminCall] = field(default_factory=list)
    #: Service accounts the stub says it created, in order.
    minted: list[str] = field(default_factory=list)
    #: Service account ids the stub was asked to destroy, in order (OpenAI),
    #: or key hashes (OpenRouter).
    revoked: list[str] = field(default_factory=list)
    #: Scoped-key creates that succeeded: ``(service_account_id, scopes)``.
    scoped_keys: list[tuple[str, list[str]]] = field(default_factory=list)
    #: Project API key ids the stub was asked to delete (the full-access key a
    #: chat-only mint discards), in order.
    deleted_api_keys: list[str] = field(default_factory=list)
    #: OpenRouter key hashes whose limit was re-applied, with the body sent.
    patched: list[tuple[str, dict]] = field(default_factory=list)

    @property
    def mint_count(self) -> int:
        return len(self.minted)

    @property
    def revoke_count(self) -> int:
        return len(self.revoked)

    def assert_minted(self, times: int = 1) -> None:
        assert self.mint_count == times, (
            f"expected {times} mint(s), got {self.mint_count}. A count of 0 means "
            f"the call went around the registry — i.e. at the real provider."
        )

    def assert_revoked(self, *service_account_ids: str) -> None:
        assert self.revoked == list(service_account_ids), (
            f"expected revocations of {list(service_account_ids)}, got "
            f"{self.revoked}"
        )


class StubOpenAIProvisioner(OpenAIKeyProvisioner):
    """The real OpenAI provisioner with a canned provider behind it.

    Everything is configured as *provider behaviour*, never as a short-circuit of
    our own logic — ``spend_limit_absent=True`` makes the provider report a
    project with no hard limit at all and lets the real refusal fire, rather than
    making the stub refuse.

    **The default is ``inactive`` because that is what a correctly capped project
    returns.** ``enforcement.status`` is the limit's *current* runtime state, not
    its configuration: a project capped at $100 and sitting at $0 reports
    ``inactive``, and reports ``enforcing`` only once it has hit the threshold and
    is already refusing traffic. This default used to be ``enforcing``, which
    described a project that was out of money and made the stub agree with a
    predicate that could never pass against the real provider.
    """

    def __init__(
        self,
        recorder: ProvisionerRecorder,
        *,
        enforcement_status: str = "inactive",
        threshold_cents: int | None = 5000,
        spend_limit_absent: bool = False,
        mint_error: str | None = None,
        revoke_error: str | None = None,
        omit_secret: bool = False,
        project_missing: bool = False,
        on_mint=None,
        scoped_key_status: int | None = None,
        full_key_delete_status: int | None = None,
        account_delete_failures: int = 0,
        omit_full_key_id: bool = False,
    ) -> None:
        self.recorder = recorder
        self.enforcement_status = enforcement_status
        self.threshold_cents = threshold_cents
        self.spend_limit_absent = spend_limit_absent
        self.mint_error = mint_error
        self.revoke_error = revoke_error
        self.omit_secret = omit_secret
        self.project_missing = project_missing
        #: Called once, from inside the create call and before the provider
        #: decides whether it succeeds, so it reaches the failure path as well
        #: as the success one. This is the only way to reproduce a *concurrent*
        #: action landing inside the provider await — the window in which the
        #: key exists and no row names it — without two sessions racing a real
        #: network call. What the callback does is the test's business and is
        #: expected to be a real API request.
        self.on_mint = on_mint
        #: The vendor's HTTP status for the scoped-key create
        #: (``POST …/service_accounts/{sa}/api_keys``), or ``None`` for success.
        self.scoped_key_status = scoped_key_status
        #: The vendor's HTTP status for deleting the full-access key
        #: (``DELETE /projects/{p}/api_keys/{id}``), or ``None`` for success.
        self.full_key_delete_status = full_key_delete_status
        #: How many service-account deletes fail (HTTP 500) before they start
        #: succeeding — a cleanup that fails once and a later stale-revoke
        #: that goes through.
        self.account_delete_failures = account_delete_failures
        #: The create answers with a full-access key whose ``id`` is missing:
        #: a live key the chat-only path cannot delete by handle.
        self.omit_full_key_id = omit_full_key_id

    async def _call(
        self,
        method: str,
        path: str,
        *,
        secret: str,
        json_body: dict | None = None,
        absent_on_404: bool = False,
    ):
        self.recorder.calls.append(AdminCall(method, path, json_body))

        if path.endswith("/spend_limit"):
            # **Read-only, matching the code under test.** The limit is set on the
            # provider's console and Cinna has no way to write one, so this stub
            # answers a GET and nothing else. A write arriving here is a genuine
            # regression and falls through to the unhandled-path assertion at the
            # bottom rather than being quietly served.
            if method == "GET":
                if self.spend_limit_absent:
                    # What ``absent_on_404`` produces: no limit row at all.
                    return None
                return {
                    "threshold_amount": self.threshold_cents,
                    "currency": "USD",
                    "interval": "month",
                    "enforcement": {"status": self.enforcement_status},
                }

        if path.endswith("/service_accounts") and method == "POST":
            if self.on_mint is not None:
                # Fires exactly once — a second mint in the same test is a
                # retry, and re-running the concurrent action would race a
                # window the test has already closed.
                #
                # **Before the provider decides whether it succeeds**, so the
                # hook reaches the failure path too. It used to fire after the
                # key was created, which meant a concurrent action could only
                # ever land inside a *successful* mint — and the write the
                # failure path makes (``pending`` with a retry time, which
                # resurrects a row somebody else settled) was unreachable from
                # the suite as a result.
                hook, self.on_mint = self.on_mint, None
                hook()
            if self.mint_error:
                raise ProviderAdminError(self.mint_error)
            index = len(self.recorder.minted) + 1
            service_account_id = f"svc_{index}"
            self.recorder.minted.append(service_account_id)
            return {
                "id": service_account_id,
                "name": (json_body or {}).get("name"),
                # Nullable in the provider's own schema. ``omit_secret``
                # reproduces that, and the real code must treat it as a hard
                # failure rather than as an empty key.
                "api_key": (
                    None
                    if self.omit_secret
                    else {
                        "value": f"sk-proj-minted-{index}",
                        **(
                            {}
                            if self.omit_full_key_id
                            else {"id": f"key_{index}"}
                        ),
                    }
                ),
            }

        if method == "POST" and path.endswith("/api_keys"):
            # A key on an existing service account. The vendor answers with a
            # **flat** ``value`` (not ``api_key.value``) — the shape the
            # chat-only parser is written against.
            service_account_id = path.split("/service_accounts/", 1)[1].split("/")[0]
            if self.scoped_key_status is not None:
                raise _http_error(self.scoped_key_status)
            index = service_account_id.rsplit("_", 1)[-1]
            self.recorder.scoped_keys.append(
                (service_account_id, list((json_body or {}).get("scopes") or []))
            )
            return {
                "id": f"key_scoped_{index}",
                "object": "organization.project.service_account.api_key",
                "name": (json_body or {}).get("name"),
                "value": f"sk-proj-minted-{index}-chat",
            }

        if method == "DELETE" and "/api_keys/" in path:
            if self.full_key_delete_status is not None:
                raise _http_error(self.full_key_delete_status)
            key_id = path.rsplit("/", 1)[-1]
            self.recorder.deleted_api_keys.append(key_id)
            return {
                "id": key_id,
                "object": "organization.project.api_key.deleted",
                "deleted": True,
            }

        if method == "DELETE" and "/service_accounts/" in path:
            if self.revoke_error:
                raise ProviderAdminError(self.revoke_error)
            if self.account_delete_failures > 0:
                self.account_delete_failures -= 1
                raise _http_error(500)
            self.recorder.revoked.append(path.rsplit("/", 1)[-1])
            return None

        if method == "GET":
            if self.project_missing:
                raise ProviderAdminError("project_not_found")
            return {"id": path.rsplit("/", 1)[-1], "object": "organization.project"}

        raise AssertionError(f"unexpected administration call: {method} {path}")


class StubOpenRouterProvisioner(OpenRouterKeyProvisioner):
    """The real OpenRouter provisioner with a canned management API behind it.

    Same rule as :class:`StubOpenAIProvisioner`: only ``_call`` is replaced, so
    the limit validation, the hash requirement and the ref shape run for real.
    Keys are ``sk-or-v1-minted-N`` with hash ``hash_N``.
    """

    def __init__(
        self,
        recorder: ProvisionerRecorder,
        *,
        mint_status: int | None = None,
        revoke_status: int | None = None,
        patch_status: int | None = None,
        omit_hash: bool = False,
        on_patch=None,
        on_mint=None,
    ) -> None:
        self.recorder = recorder
        self.mint_status = mint_status
        #: 404 reproduces an already-deleted key: ``absent_on_404`` turns it
        #: into ``None`` exactly as ``_http.admin_request`` does.
        self.revoke_status = revoke_status
        self.patch_status = patch_status
        self.omit_hash = omit_hash
        #: Called once, inside the first ``PATCH /keys/{hash}`` and before it
        #: answers — the window in which a policy re-apply awaits the vendor
        #: and a concurrent rotate can re-mint the row under it.
        self.on_patch = on_patch
        #: Called once, inside the first ``POST /keys`` and before it answers —
        #: the window in which a mint has read the Provider's config and an
        #: admin edit of that config can land.
        self.on_mint = on_mint

    async def _call(
        self,
        method: str,
        path: str,
        *,
        secret: str,
        json_body: dict | None = None,
        absent_on_404: bool = False,
    ):
        self.recorder.calls.append(AdminCall(method, path, json_body))

        if path == "/keys" and method == "GET":
            return {"data": []}

        if path == "/keys" and method == "POST":
            if self.on_mint is not None:
                hook, self.on_mint = self.on_mint, None
                hook()
            if self.mint_status is not None:
                raise _http_error(self.mint_status)
            index = len(self.recorder.minted) + 1
            key_hash = f"hash_{index}"
            self.recorder.minted.append(key_hash)
            return {
                "key": f"sk-or-v1-minted-{index}",
                "data": (
                    {"name": (json_body or {}).get("name")}
                    if self.omit_hash
                    else {"hash": key_hash, "name": (json_body or {}).get("name")}
                ),
            }

        if path.startswith("/keys/") and method == "DELETE":
            if self.revoke_status is not None:
                if self.revoke_status == 404 and absent_on_404:
                    self.recorder.revoked.append(path.rsplit("/", 1)[-1])
                    return None
                raise _http_error(self.revoke_status)
            self.recorder.revoked.append(path.rsplit("/", 1)[-1])
            return {"deleted": True}

        if path.startswith("/keys/") and method == "PATCH":
            if self.on_patch is not None:
                hook, self.on_patch = self.on_patch, None
                hook()
            if self.patch_status is not None:
                raise _http_error(self.patch_status)
            self.recorder.patched.append(
                (path.rsplit("/", 1)[-1], dict(json_body or {}))
            )
            return {"data": {"hash": path.rsplit("/", 1)[-1]}}

        raise AssertionError(f"unexpected OpenRouter call: {method} {path}")
