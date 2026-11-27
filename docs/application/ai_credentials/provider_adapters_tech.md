# AI Provider Adapters — Technical Reference

The registry that answers every "what does this provider do" question in one place.

> This is a **tech-only** document: the adapter package has no user-facing behaviour of its own. Its consumers are documented in [ai_credentials](ai_credentials.md) / [ai_credentials_tech](ai_credentials_tech.md) and [admin_ai_credential_provisioning](admin_ai_credential_provisioning.md) / [_tech](admin_ai_credential_provisioning_tech.md).

---

## An adapter describes a **type**. It never describes a Provider.

Read this before anything else in this file, because the word "provider" arrives here with three histories and they will re-converge unless the rule is written down.

| Term | What it names | Where it lives |
|------|---------------|----------------|
| **Type** | The **vendor** as a Provider sees it: `anthropic`, `openai`, `openrouter`, `google`, `minimax`, `openai_compatible` (`AIProviderType`). The **credential type** (`AICredentialType`) is what a Provider's children are: the same set minus `openrouter`, whose children are `openai_compatible`. An adapter has both: `type` (credential type) and `provider_type` (defaults to `type.value`, `"openrouter"` for the OpenRouter adapter) | `AIProviderType` / `AICredentialType` |
| **Adapter** | The server-side module that knows how to talk to one type | `app/services/ai_providers/*`, projected as `ProviderAdapterPublic` |
| **Provider** | An **entity an administrator creates**: one key source plus the rule for who automatically gets a key from it | `AIProvider`, table `ai_provider`, surface `/admin/ai-providers` — see [admin_ai_credential_provisioning](admin_ai_credential_provisioning.md) |

So:

- An adapter is **per type**, and there is one of each. `registry.all_adapters()` is the whole set, and it is the same set on an instance with no providers connected as on one with twenty.
- A Provider is **per configuration**, created and deleted by an administrator. Several Providers may share one type; a type with no Provider is still a type this server supports.
- The package directory is called `ai_providers/` and the class is `AIProviderAdapter`. **Those names predate the vocabulary split and were deliberately not churned.** They mean "adapter for an AI vendor", and the identifier that names the new entity is `AIProvider` in `app/models/credentials/provider_admin_credential.py`, not anything in this package.
- In user-visible copy the word **Provider** means the entity. The vendor is called the **type** — on the admin surface it is the `Type` column, and the create wizard's first step picks a type before anything else, because the shape of the rest of the form depends on it.

The consequence for this file: nothing an adapter declares may be a function of what an administrator has connected. That is a property of the projection, not a style preference, and it is asserted — see [`GET /api/v1/admin/ai-providers/adapters`](#get-apiv1adminai-providersadapters).

---

## Files

| Path | Contents |
|------|----------|
| `backend/app/services/ai_providers/__init__.py` | Package facade — re-exports the contract types and the registry functions |
| `backend/app/services/ai_providers/base.py` | The `AIProviderAdapter` Protocol, `BaseProviderAdapter` (shared implementation), `ProbeResult`, the probe reason codes, `KeyClassification`, and the optional-capability types `KeyProvisioner` / `MintedKey` / `ProvisionScope` / `SpendLimitStatus` / `ProviderAdminError` |
| `backend/app/services/ai_providers/registry.py` | `_ADAPTERS` (the one dict keyed on `AICredentialType`), `find_adapter` / `get_adapter` / `all_adapters` / `supported_types`, `UnknownProviderError`, and the `override_for_tests` seam |
| (registry, Provider-type lookup) | `_PROVIDER_ADAPTERS` (keyed by Provider type string), `find_provider_adapter` / `all_provider_adapters`, and `_provider_overrides` — see [Registry](#registry-and-the-test-seam) |
| `backend/app/services/ai_providers/_http.py` | Shared blocking-HTTP helpers: `get_json`, `ids_from_openai_shape`, `ok_result`, `map_auth_error`, `run_listing` (probes) and `_admin_error`, `_request_blocking`, `admin_request` (administration calls) |
| `backend/app/services/ai_providers/anthropic.py` | `AnthropicAdapter` — the `sk-ant-oat` / `sk-ant-api` classification rule |
| `backend/app/services/ai_providers/openai.py` | `OpenAIAdapter` **and** `OpenAIKeyProvisioner`, including the pinned `CHAT_ONLY_SCOPES` and the chat-only mint sequence |
| `backend/app/services/ai_providers/openrouter.py` | `OpenRouterAdapter` (extends `OpenAICompatibleAdapter`) **and** `OpenRouterKeyProvisioner` — the second provisioner |
| `backend/app/services/ai_providers/google.py` | `GoogleAdapter` — the one adapter that lists through a vendor SDK (`google-genai`) |
| `backend/app/services/ai_providers/minimax.py` | `MiniMaxAdapter` — catalog-only, no model-list endpoint; `connectable = False` (listed, but no new MiniMax Provider can be connected; existing ones keep working) |
| `backend/app/services/ai_providers/openai_compatible.py` | `OpenAICompatibleAdapter` — a shape rather than a vendor |
| `backend/tests/architecture/provider_adapter_registry_test.py` | The executable form of the package's property (below), plus contract-completeness checks over every registered adapter |
| `backend/tests/unit/ai_provider_adapters_test.py` | Per-adapter unit tests (31) |
| `backend/tests/utils/ai_provider.py` | `stub_all_providers` / `stub_minting_providers` and the `probe_*` result builders |
| `backend/tests/stubs/provider_adapter_stub.py`, `backend/tests/stubs/key_provisioner_stub.py` | The recording stubs installed through `override_for_tests` |

---

## The property this package enforces

> **No dictionary keyed on `AICredentialType` members may be declared outside `app/services/ai_providers/`.**

`ALLOWED_PROVIDER_TABLE_MODULES` in the architecture test is **an empty set and is meant to stay empty**. If a table is genuinely provider-shaped it belongs on an adapter; if it is not provider-shaped it is not keyed on `AICredentialType`.

A scattered `cred.type == AICredentialType.ANTHROPIC` inside a feature is deliberately **not** forbidden — that is provider-specific *logic*, which lives with its feature. A per-provider *table* is what forces an edit in N files when a provider is added, and that is what the test catches. (The alternative property — forbid the comparisons — was measured at 26 comparisons across nine modules, would have needed a six-file allowlist, and would still have missed five hardcoded provider constants passed as *arguments* in one route handler.)

### The known hole: tables keyed on the enum's string values

`{"anthropic": …, "openai": …}` is a per-provider table and no AST check can tell it from any other string-keyed dict. **Two such tables exist today**, both in `environment_lifecycle._write_opencode_config` (`backend/app/services/environments/environment_lifecycle.py`, around lines 2601 and 2685):

| Table | Shape | Assessment |
|-------|-------|-----------|
| provider name → OpenCode provider id (`"openai_compatible"` → `"custom"`) | genuinely provider-shaped | **Belongs on the adapter one day.** Not absorbed in this pass |
| provider name → the already-extracted local API-key variable | dispatch over local variables | Not provider-shaped in the sense the property means; it does not belong on an adapter |

Neither is covered, deliberately: widening the predicate to catch string-keyed dicts would mean guessing, and the guesses would have to be waved through by an allowlist — and an **empty allowlist is the entire basis of the test's design**. This is recorded rather than silently tolerated. Green means no per-provider table keyed on the enum *members* is declared outside the package.

### What else the test asserts

`test_registry_serves_every_credential_type`, `test_registry_order_follows_the_enum`, `test_every_adapter_declares_the_full_contract`, `test_adapter_types_are_unique_and_match_their_registry_slot`, `test_a_declared_provisioner_implements_the_whole_contract`, `test_anthropic_never_declares_a_key_provisioner`, `test_provisioner_config_fields_fit_the_stored_config_model`, plus three tests that exercise the AST scan itself against a planted fixture tree (so a scan that silently stopped walking would fail).

---

## The adapter contract

`AIProviderAdapter` is a `typing.Protocol`, not a base class — a test can substitute a plain object through `override_for_tests` without inheriting anything. The five shipped adapters extend `BaseProviderAdapter`, which supplies the defaults.

### Declared data

| Attribute | Meaning |
|-----------|---------|
| `type` | The `AICredentialType` this adapter serves |
| `label` | Human name. The single answer to "what is this provider called" |
| `account_config_display_name` | What `GET /external/account-config` calls it. **The empty string is a deliberate sentinel** meaning "use the credential's own free-form name" — `openai_compatible` only |
| `account_config_slug` | Stable slug the native client keys its provider descriptor on |
| `sdk_engine` | `<engine>/<provider>` for the AddEnvironment SDK picker. The single declaration of that mapping |
| `bag_key_api_key` / `bag_key_base_url` / `bag_key_model` | Credential-bag slot names; the latter two are `None` for providers that carry neither |
| `requires_base_url` / `requires_model` | The server-side "which fields does this provider require" answer — the authority behind the 400s the create/update routes raise |
| `supports_model_listing` | Whether the provider publishes a model-list endpoint at all |
| `issues_oauth_tokens` | Whether `classify_key` can ever answer `is_oauth_token=True`. Exists for the callers that must **decrypt** a key in order to classify it: for an API-key-only provider the answer is known in advance and the decrypt is pure cost |
| `connectable` | `True` by default; `False` for MiniMax. `AIProvidersService.create` refuses a non-connectable type (`400`); the adapters endpoint still lists it so existing Providers keep a label |
| `supports_fixed_key` | `True` by default; `False` for OpenRouter (minted only). `create` refuses `fixed_key` for it |
| `fixed_base_url` | `None`, or the base URL the adapter fixes (OpenRouter). Create and PATCH refuse a different one; the owned credential gets this URL |
| `provider_type` | `type.value` unless overridden (OpenRouter: `"openrouter"`) |
| `key_provisioner` | `KeyProvisioner \| None`. Non-`None` on `OpenAIAdapter` and `OpenRouterAdapter` — but see [Two kinds of `None`](#two-kinds-of-none) before reading the other four as one group |

### Derived properties

| Property | Derivation |
|----------|-----------|
| `bag_keys` | The declared slots, in declaration order |
| `catalog_engine_provider` | `sdk_engine.partition("/")` → `(engine, provider)`. Derived rather than declared: these were two separate five-entry tables in two modules holding the same mapping in two encodings |
| `supports_minting` | `key_provisioner is not None` |
| `supports_scoped_keys` / `scoped_keys_forced` | Read off the provisioner (`False` when there is none). OpenAI: scoped yes, forced no. OpenRouter: both yes |

### Behaviour

| Method | Contract |
|--------|----------|
| `classify_key(api_key) -> KeyClassification` | `is_oauth_token`, `env_var_name`, `label`. Every provider answers; API-key-only providers always answer `is_oauth_token=False`, which is what lets a caller ask **without** first checking `cred.type == ANTHROPIC`. `env_var_name` is non-`None` only for Anthropic (`ANTHROPIC_API_KEY` vs `CLAUDE_CODE_OAUTH_TOKEN`) |
| `apply_to_bag(bag, data)` | Writes decrypted credential data into the environment credential bag. Touches only the slots this adapter declares, so a provider cannot clobber another's |
| `list_models(api_key, base_url=None) -> ProbeResult` | Pure I/O. No DB access, never logs the key, blocking HTTP via `anyio.to_thread` |

### Import rule

Nothing in this package may import a service that imports it back — models, stdlib and HTTP clients only. `ProbeResult` and the reason codes live in `base.py` rather than in `model_discovery_service` for exactly that reason (that module imports `ai_credentials_service`, and an adapter reaching back would close the cycle). `model_discovery_service` **re-exports** them so existing import paths keep working.

---

## Probe results and reason codes

| Constant | Meaning |
|----------|---------|
| `OAUTH_TOKEN_UNSUPPORTED` | An Anthropic OAuth token — cannot call the models endpoint, but the credential is fine |
| `NO_LIST_ENDPOINT` | The provider publishes no model list (catalog-only) |
| `NO_BASE_URL` | An OpenAI-compatible credential with no base URL — nowhere to ask |
| `UNSUPPORTED_TYPE` | The credential's `type` resolves to no adapter |
| `SKIP_REASONS` | `frozenset` of the four above |
| `ERROR_INVALID_KEY` (`"invalid_key"`) | A real auth rejection |

`ProbeResult.ok` is `True` for both a successful listing **and** a benign skip; `False` only on `invalid_key`. `ProbeResult.is_skip` is `ok and reason in SKIP_REASONS`.

### Known gap — a vendor SDK's own error bypasses the `invalid_key` mapping

`_http.run_listing` maps **only** `httpx.HTTPStatusError` to `invalid_key`. `google-genai` raises `google.genai.errors.ClientError`, which is not an `httpx` exception, so a rejected Google key propagates instead of mapping.

**Index by symptom:**

- **A 500 from Test Connection** when the Google key is bad, instead of the normal "invalid key" result.
- **`"ClientError"` recorded as the failure reason in the model-discovery cron**, instead of `invalid_key`.

**Pre-existing, not introduced by the adapter package** — the single `except` around the old dispatch had the identical hole — and preserved deliberately: fixing it is a behaviour change that wants its own test. Stated at the mapping site (`_http.run_listing`'s docstring) and repeated on `GoogleAdapter.list_models`.

### What `ids_from_openai_shape` tolerates, and what it refuses

**A payload that is neither an object nor an array raises** (`TypeError`), exactly as the per-provider listers it replaced did. An earlier draft of this package let that case fall through to an empty list, and the docstring described the tolerance without the consequence chain. The chain is the reason the raise is back:

1. An empty list is not a neutral value here — it is the **success** branch.
2. `discover_models_for_credential` takes that branch by overwriting `discovered_models` with `[]` **and clearing `models_discovery_error`** (the `_http` docstring calls it `refresh_credential_models`, which is not the name it has). A garbled response therefore wipes a good cached model list *and* erases the record that anything went wrong.
3. `model_health` then reads the wiped cache as "empty but present", skips both its discovery branch and its unverified guard, and reports **OK** — so a broken provider response silently flips health from `UNVERIFIED` to `OK`.

A raise instead records the exception class name against the credential and leaves the previous list alone, which is what every other malformed-response case in this module does.

The tolerance that *is* deliberate is exactly two things:

- A **bare array** is accepted where the Anthropic and OpenAI listers would have raised. (The openai-compatible lister *looked* like it already handled one — `payload.get("data", payload if isinstance(payload, list) else [])` — but `.get` on a list raises before the default is evaluated, so that branch was dead.)
- Individual **entries** that are not dicts, or carry no `id`, are skipped rather than raising. This one does yield a short list on the success branch, so a response with some unusable entries caches the usable ones — bounded by there being a well-formed envelope around them.

---

## Registry and the test seam

```python
from app.services.ai_providers import registry

registry.find_adapter(cred_type)   # -> AIProviderAdapter | None   (unknown type is a normal outcome)
registry.get_adapter(cred_type)    # -> AIProviderAdapter          (raises UnknownProviderError; unknown type is a bug)
registry.all_adapters()            # -> list, in enum declaration order, overrides applied
registry.supported_types()         # -> list[AICredentialType], in enum declaration order
registry.find_provider_adapter(provider_type)  # -> adapter | None, keyed by Provider type (incl. "openrouter")
registry.all_provider_adapters()   # -> list, declaration order, OpenRouter after OpenAI
```

**Every minting call site resolves the provisioner from the Provider row** (`ai_providers_service.provisioner_for`), never from the credential type: an OpenRouter Provider's credential type is `openai_compatible`, which has no provisioner. `override_for_tests` writes the credential-type override and also the provider-type one; an adapter whose `provider_type != type.value` overrides **only** the provider lookup, so stubbing OpenRouter never replaces the plain `openai_compatible` adapter.

`_coerce` accepts the enum, a plain string, or `None`, because rows load their `type` as either the enum or a string depending on the path and callers pass raw request values.

### `override_for_tests`

```python
with registry.override_for_tests(stub):            # replaces the entry for stub.type
with registry.override_for_tests(for_all=stub):    # replaces every entry with one object
```

**The test seam is in the registry deliberately.** A `unittest.mock.patch` on a module attribute stops intercepting the moment a call site is rewritten to reach the provider by another route — and it does so *silently*: the patch target still resolves, the test still passes, and the suite starts making real HTTPS calls. Overriding what the registry *returns* intercepts any call that goes through the registry, whichever module makes it; a call that bypasses the registry fails loudly against a stub that counts its invocations.

- `_overrides` is a **module-level dict, not a `ContextVar`** — the test client runs the app on a different thread from the test function, and a `ContextVar` set in the test would not be visible there.
- Restores the previous mapping on exit including on exception, so a failing test cannot leak a stub into the next one.
- Raises `UnknownProviderError` for an adapter whose `type` resolves to no provider: such an override could never be looked up, so it would silently be a no-op and the test would reach the real provider.
- Prefer one stub per provider (`tests/utils/ai_provider.stub_all_providers` builds them by wrapping the real adapters). `for_all` hands the same object to every type, which also replaces every per-provider *fact* — bag slots, SDK engine, display name — and reshapes anything reading them.

---

## The six adapters (five credential types)

| Type | `label` | `account_config_display_name` / `slug` | `sdk_engine` | bag key | Lists models | OAuth | Mints |
|------|---------|--------------------------------------|--------------|---------|--------------|-------|-------|
| `ANTHROPIC` | Anthropic | Anthropic / `anthropic` | `claude-code/anthropic` | `anthropic_api_key` | yes | **yes** | no |
| `MINIMAX` | MiniMax | MiniMax / `minimax` | `claude-code/minimax` | `minimax_api_key` | no (`NO_LIST_ENDPOINT`) | no | no | Not connectable.
| `OPENAI_COMPATIBLE` | OpenAI-Compatible | `""` (sentinel) / `openai_compatible` | `opencode/openai_compatible` | `openai_compatible_api_key` (+ base_url, model) | yes, needs base URL | no | no |
| `OPENAI` | OpenAI | OpenAI / `openai` | `opencode/openai` | `openai_api_key` | yes | no | **yes** |
| `openrouter` (Provider type; credential type `OPENAI_COMPATIBLE`) | OpenRouter | inherited from `openai_compatible` | `opencode/openai_compatible` | `openai_compatible_api_key` (+ base_url, model) | yes (inherited) | no | **yes** (minted only; `fixed_base_url` `https://openrouter.ai/api/v1`; requires `model`) |
| `GOOGLE` | Google | **Gemini** / `gemini` | `opencode/google` | `google_api_key` | yes (via `google-genai`) | no | no |

### Two kinds of `None`

The `Mints` column has two `yes`es (OpenAI, OpenRouter) and the rest `no`; the `no`s are **not the same fact**. The distinction is stated on `key_provisioner` in `base.py` and is repeated here because a reader who groups them will write the wrong sentence:

- **Anthropic's `None` is permanent, and it is a fact about the provider rather than about us.** Its administration API can list and update API keys and cannot create them — in the API and in every SDK. No amount of work on this side changes that. Which is why an Anthropic key added by hand is a **first-class path**, not a fallback or a degraded mode, and why nothing here should ever be written that reads as "minting is coming for Anthropic".
- **MiniMax, Google and `openai_compatible` are `None` because nobody has built one.** That is an absence of work, not a provider limitation, and a future pass may fill any of them in.

`supports_minting` is the predicate every caller asks; nothing reads `key_provisioner` itself to decide anything.

Two further notes worth keeping:

- **Google's display name is `Gemini` on purpose.** The native/desktop bundle has always called this provider "Gemini"; the browser calls it "Google" in one place and "Google AI" in two others. Reconciling those three is a follow-up, and it must not be done by quietly changing what the desktop client receives.
- **`httpx` rather than a vendor SDK** is a decision this tree already made and wrote down: the `openai` package is present only transitively (via litellm) and `anthropic` is not a dependency at all. Google is the exception because its listing has no documented REST shape we rely on.

---

## The optional minting capability

`KeyProvisioner` is a `Protocol` an adapter may declare on `key_provisioner`. Every method raises `ProviderAdminError` for a provider-side failure, so callers branch on a stable code rather than on an HTTP status they would have to re-interpret.

| Method | Purpose |
|--------|---------|
| `mint(secret, *, label, scope, checkpoint=None) -> MintedKey` | Create one key. OpenAI **refuses to mint into an uncapped project**; OpenRouter bounds the key with the Provider's per-key limit. Returns the key plus the handles needed to revoke it. `scope.chat_only` asks for a chat-only key; `checkpoint` is an async callable `(partial_ref) -> bool` that records a partial ref under the held claim and returns False if the claim was lost |
| `default_config() -> dict` | Config keys merged under what a create request omitted (OpenRouter: `limit_usd` 10, `limit_reset` `monthly`; OpenAI `{}`) |
| `validate_config(config)` | Raises `ValueError(message)`; the per-type shape rule (OpenAI `project_id`; OpenRouter `limit_usd` > 0) |
| `apply_key_policy(secret, external_ref, config)` | Re-apply the Provider's per-key policy to one existing key; a no-op where nothing applies (OpenAI) |
| `supports_scoped_keys` / `scoped_keys_forced` | attributes, see above |
| `revoke(secret, external_ref) -> None` | Destroy the key. A 404 is success — the thing we were asked to destroy is gone; treating it as a failure would make an already-revoked key retry forever |
| `verify_admin_access(secret, config) -> str` | Read-only administration call. Returns the provider-side id it reached |
| `verify_spend_limit(secret, config) -> SpendLimitStatus` | Read the project's cap |
| `config_schema() -> dict` | What an administrator must supply to connect a per-user-keys Provider of this type. Published verbatim as `admin_config_schema` by `GET /admin/ai-providers/adapters` |

**There is no `ensure_spend_limit`, and its absence is deliberate.** The protocol had one, along with an editable `spend_limit_cents` and an "Apply spend limit" action; all three were removed. The spend limit is the provider console's to own — the same organisation is reachable from the console and from any other tool pointed at it, so a threshold stored on this side is a second copy that goes stale unobserved, and a stale figure shown as the project's cap is worse than none. The cap is read, checked and never written. No fallback value exists anywhere.

### `SpendLimitStatus.is_capped` is the predicate, defined once

```python
@property
def is_capped(self) -> bool:
    return self.enforcement_status != "absent" and bool(self.threshold_cents)
```

**The cap is the limit's existence, not its `enforcement.status`.** `enforcement_status` is one of `enforcing` / `inactive` / `absent`, an explicit value in every case — but only `absent` is ours, synthesized from the provider's 404. The other two are the provider's own **runtime** states and are equally capped: the generated types describe the object as *"Represents a hard spend limit configured at the project level"* and its status as *"Whether the hard spend limit is **currently** enforcing"*. A project capped at $100 sitting at $0 reports `inactive`; it reports `enforcing` only once it has hit the threshold and is already 429-ing with `project_spend_limit_exceeded`.

Monitoring a threshold *without* enforcing it is a different object entirely — a project **spend alert**, a separate endpoint carrying a `notification_channel`, which this code never reads. If a `project.spend_limit` came back, a hard limit is configured.

> This predicate shipped as `enforcement_status == "enforcing"`, which inverted the gate: it refused every healthy capped project and would have admitted only an exhausted one, where a minted key is dead on arrival. It could not pass in the state it was written to allow. The reasoning that produced it was sound — `threshold_amount` alone really is the naive field — but the correct signal was one level up, in whether the object exists at all.

Every caller asks this object; none re-derives the rule. `threshold_cents` is **integer cents**, with the unit in the name at every layer because an off-by-100 here is a hundred-fold cap.

### `ProviderAdminError` codes

Raised by `_http._admin_error` (which also sets the optional `http_status` on the error) and by the provisioner itself. The provider's own response body is **never** stored — it is unbounded, occasionally echoes request material, and a reason code is what an operator can act on.

| Code | Source |
|------|--------|
| `invalid_admin_secret` | HTTP 401 / 403 |
| `project_not_found` | HTTP 404 |
| `project_spend_limit_exceeded` / `organization_spend_limit_exceeded` | HTTP 429 with the matching `error.code` |
| `rate_limited` | HTTP 429 otherwise |
| `provider_error` | any other HTTP status, or an unexpected response shape |
| `provider_unreachable` | an `httpx` transport failure (DNS, connect, read timeout) |
| `no_project_configured` | the configuration is incomplete |
| `no_secret_returned` | the create response carried no key secret |
| `no_service_account_id` / `no_key_handle` | (chat-only OpenAI) the create returned no service-account id, or a full-access `api_key` object with no id; (OpenRouter) the create returned no `data.hash` |
| `scopes_rejected` / `scoped_key_failed` / `full_key_delete_failed` | a chat-only mint's scoped-key create answered `400` / failed otherwise / the full-access key delete failed; the service account is deleted |
| `scoped_mint_cleanup_failed` | the service-account delete itself failed; the checkpointed ref still names it, so the row backs off to `pending` |
| `claim_lost` | a checkpoint reported the claim gone; the account just created is deleted |
| `key_limit_not_configured` | (OpenRouter) no usable `limit_usd` in the Provider's config |
| `incomplete_external_ref` | a revoke was asked for with handles it cannot use |
| `project_not_capped` | `mint` refused because `is_capped` was False |

**The 429 split is deliberate.** Two entirely different conditions share that status: an ordinary rate limit (retry later, nothing is wrong) and a spend cap that has been reached (retrying will never help). The provider distinguishes them in `error.code`; collapsing them would produce a converge loop that burns its whole attempt budget against an exhausted account.

### `OpenAIKeyProvisioner` — endpoints and the one test seam

All calls go over plain `httpx` against `https://api.openai.com/v1/organization`. The pinned `openai` package contains **no administration namespace at all** and is present only transitively; promoting a transitive pin across three major versions to reach four endpoints is the wrong trade.

| Call | Endpoint |
|------|----------|
| `verify_admin_access` | `GET /projects/{project_id}` |
| `verify_spend_limit` | `GET /projects/{project_id}/spend_limit` (`absent_on_404=True`) |
| `mint` (full access) | `POST /projects/{project_id}/service_accounts` — `{name: label}` |
| `mint` (chat-only, step 1) | the same create; its response `api_key` is a full-access key |
| `mint` (chat-only, step 2) | `POST /projects/{project_id}/service_accounts/{id}/api_keys` — `{name, scopes: CHAT_ONLY_SCOPES}` (flat `value` / `id` in the response) |
| `mint` (chat-only, step 3) | `DELETE /projects/{project_id}/api_keys/{full_key_id}` — expects `deleted: true` |
| `revoke` | `DELETE /projects/{project_id}/service_accounts/{service_account_id}` (`absent_on_404=True`) |

`_call` is **the one place this provisioner touches the network**, and that is what makes the class testable without a network and without patching a module attribute: `tests/stubs/key_provisioner_stub.py` subclasses it and overrides `_call` alone, so the spend-cap predicate, the null-secret rejection, the response parser and the external-ref shape all still run for real. A stub that replaced `mint` would be testing the stub.

Two details in `mint` that are load-bearing:

- **`create_service_account_only` is deliberately not sent.** With it, the response's `api_key` is null and there is no secret to return.
- **A null `api_key` is a hard failure (`no_secret_returned`), never an empty key.** An empty key stored on a child row is indistinguishable from a real one until the moment somebody uses it.

The provider has two create endpoints returning the secret in two different places — creating a service account nests it at `api_key.value`, creating a key on an *existing* service account returns a flat top-level `value`. The chat-only path uses both and parses the second with its own parser (`_parse_scoped_key`). The rest of this paragraph predates that and is kept for the reason it gives: its **own** parser: one that "handles both" reads whichever field it finds and cannot tell a shape change from a missing secret.

### Chat-only mint (OpenAI) and `CHAT_ONLY_SCOPES`

`CHAT_ONLY_SCOPES` (pinned in `openai.py`): `api.model.read`, `api.model.audio.request`, `api.model.chat_completions.request`, `api.model.embeddings.request`, `api.model.images.request`, `api.model.realtime.request`, `api.responses.read`, `api.responses.write`. Pinned from the permissions of the project's member role (`GET /v1/organization/projects/{id}/roles`) and from free-endpoint probes; the paid endpoints are confirmed by live verification, not by this code. Containers stay reachable because the vendor gates them by `api.responses.read`.

`mint` with `scope.chat_only` (D6), in order: create the service account; **checkpoint** the ref (`stage: service_account_created`, `access: "full"`, `scopes_granted: null`); create a scoped key on the account; delete the full-access key the create returned; return the scoped key. Branches: a null `api_key` on the create means no full key exists and the scoped key is the only one; an `api_key` object **without an id** deletes the whole service account and raises `no_key_handle`; no service-account id deletes the full key by id (best effort) and raises `no_service_account_id`; a checkpoint returning False deletes the account and raises `claim_lost`; a failure at the scoped create or the full-key delete deletes the account and raises `scopes_rejected` / `scoped_key_failed` / `full_key_delete_failed`; if that account delete fails, `scoped_mint_cleanup_failed` (the next attempt's stale revoke deletes the account from the checkpointed ref). `revoke` is unchanged: deleting the account kills every key on it.

### `OpenRouterKeyProvisioner`

Base `https://openrouter.ai/api/v1`, `Authorization: Bearer <management key>`, one `_call` seam like OpenAI's. `supports_scoped_keys = scoped_keys_forced = True` (inference-only keys).

| Call | Endpoint |
|------|----------|
| `verify_admin_access` | `GET /keys` (returns `"openrouter"`) |
| `verify_spend_limit` | no vendor call: capped iff the Provider's config has `limit_usd` > 0 (`threshold_cents = round(limit_usd * 100)`, `interval = limit_reset`) |
| `mint` | `POST /keys` `{name, limit, limit_reset}` → `{data: {hash}, key}`. No `key` → `no_secret_returned`; no `data.hash` → `no_key_handle` (the key is discarded, not stored) |
| `revoke` | `DELETE /keys/{key_hash}` (`absent_on_404=True`, so a 404 is success); no hash → `incomplete_external_ref` |
| `apply_key_policy` | `PATCH /keys/{key_hash}` `{limit, limit_reset}`; never sends a null limit (that would remove the cap), `key_limit_not_configured` instead |

`config_schema()` publishes `limit_usd` (`number`, required) and `limit_reset` (`select`: daily, weekly, monthly, null). The re-apply after a Provider edit and its conditional ref write live in `KeyProvisioningService.reapply_policy_now` (see the provisioning tech doc). A limit edited during an in-flight mint is applied by `_catch_up_key_policy` once the key settles `provisioned`; a vendor refusal leaves the key on its old limit and emits `policy_reapply_failed`. The admin form pre-fills both fields from the schema's `default`s (10, `monthly`).

### `key_access(external_ref)`

The only place the access rule is written: `access` in the ref wins; a ref without it is `chat_only` when `scopes_granted` is a non-empty list, else `full`; no ref gives `None`.

### `MintedKey.external_ref` shape

```json
{
  "project_id": "proj_…",
  "service_account_id": "svc_acct_…",
  "api_key_id": "key_…",
  "scopes_requested": [],
  "scopes_granted": null,
  "access": "full"
}
```

A chat-only OpenAI ref carries `scopes_requested` and `scopes_granted` both set to `CHAT_ONLY_SCOPES` (`scopes_granted` is the requested list once the scoped create answered 200: the vendor echoes no scopes) and `"access": "chat_only"`. An OpenRouter ref is `{"key_hash", "limit_usd", "limit_reset", "scopes_requested": [], "scopes_granted": null, "access": "chat_only"}`. Refs from before `access` existed are read through `key_access`.

`scopes_requested` / `scopes_granted` are recorded on **every** external ref; a full-access mint (`chat_only=false` or a legacy key) sends no `scopes` and records `scopes_granted: null`, a chat-only OpenAI mint sends `CHAT_ONLY_SCOPES` — see [What a minted key carries](admin_ai_credential_provisioning.md#what-a-minted-key-carries). Nothing here claims a chat-only key is verified narrowed. 

---

## `GET /api/v1/admin/ai-providers/adapters`

Superuser only. `ProviderAdaptersPublic` → `{ "data": [ProviderAdapterPublic], "count": int }`.

Handled by `list_provider_adapters` in `backend/app/api/routes/admin_ai_providers.py`, declared **above** `/{provider_id}` so the literal segment wins the match. It moved here from `/admin/provider-adapters` — a router deleted with `/admin/provider-admin-credentials` — **unchanged in shape**. It sits on the Providers router because that is the surface that consumes it, not because it describes a Provider: it describes the **types** a Provider may be created for.

Derived from `registry.all_provider_adapters()`, so a further type appears the moment its adapter is registered — no list to update, and no way for this endpoint to disagree with the validation it describes.

| Field | Source |
|-------|--------|
| `type` (`AIProviderType`), `credential_type` (`AICredentialType`), `label`, `account_config_display_name`, `account_config_slug`, `sdk_engine` | adapter attributes, verbatim (`type` is the adapter's `provider_type`) |
| `connectable`, `supports_fixed_key`, `supports_scoped_keys`, `scoped_keys_forced`, `fixed_base_url` | adapter attributes / provisioner properties (`supports_fixed_key` is how a client knows OpenRouter is minted-only) |
| `requires_base_url`, `requires_model`, `supports_model_listing`, `issues_oauth_tokens`, `supports_minting` | adapter attributes, verbatim |
| `admin_config_schema` | `adapter.key_provisioner.config_schema()`, or `None` when the adapter cannot mint |

`supports_minting` is the server's whole answer to *"may an administrator choose per-user keys for this type"*. A Provider carries its own administration secret, so minting has no precondition beyond the adapter being able to do it, and `AIProvidersService._validate_shape` — the rule that raises the `400` — reads exactly this one term. The create wizard gates its "Per-user keys" tile on the same field.

### `can_mint_now` is gone, and why it had to go

The projection used to publish a second field, `can_mint_now`, defined as `supports_minting and type in connected_types` where `connected_types` was a `SELECT DISTINCT provider_type` over the providers table. Under the superseded model that conjunction was correct: a minted managed credential borrowed a *separately connected* organisation's secret, so "is an organisation of this type connected" was a real precondition answered on a different tab.

Under the provider model the Provider **is** the organisation, and the conjunction became circular. It answered `false` for the first OpenAI Provider an administrator ever connects — the case the create wizard exists to serve — so a client gating on it could never reach per-user keys at all. The field is removed rather than redefined: one term, in one place, published under the name of the fact it states.

**The property that replaced it is asserted, not asked for.** `tests/api/ai_credentials/admin_ai_providers_test.py::test_provider_adapters_says_which_provider_can_mint` reads the projection into a `by_type` map, connects a fixed-key Provider and a minted one, reads it again, and asserts `after == by_type`. That equality is the whole point and it is not recoverable from the individual field assertions above it: it says **no field on this projection may become a function of what is connected**, which is precisely the defect `can_mint_now` had. A future field computed from a query against `ai_provider` fails that line rather than shipping and being discovered by an administrator who cannot create their first Provider. The same test also asserts the retired key is absent from the payload, so it cannot come back silently under its old name.

> **Envelope note.** This endpoint returns `{data, count}`; `GET /admin/ai-providers/` and `GET /ai-credentials/provisioning` return bare arrays. See [Known gaps](admin_ai_credential_provisioning.md#known-gaps).

---

## What the adapters absorbed

Half A of this phase moved existing per-provider tables onto the adapters rather than adding new ones. What used to be declared elsewhere and is now derived:

| Was | Now |
|-----|-----|
| `_TYPE_TO_SDK_ENGINE` in `managed_ai_credentials_service` **and** a byte-identical copy in a second module | `adapter.sdk_engine`, via `_sdk_engine_for()` |
| A third encoding of the same mapping split into `(engine, provider)` tuples in `external_account_config_service` | `adapter.catalog_engine_provider`, derived by splitting `sdk_engine` on `/` |
| `SDK_API_KEY_MAP` / `CREDENTIAL_TYPE_TO_BAG_KEY` / `make_empty_credential_bag` / `apply_credential_to_bag` declaring the provider axis a second time in `sdk_constants` | derived from the adapters; `sdk_constants` keeps only the **SDK-engine** axis (`SDK_TO_CREDENTIAL_TYPE`, `SDK_CREDENTIAL_COMPATIBILITY`, …) |
| Four per-provider model listers inside `model_discovery_service`'s dispatch | `adapter.list_models`, one `registry.find_adapter` lookup |
| The `sk-ant-oat` prefix test written out independently in six places | `adapter.classify_key`; `utils.detect_anthropic_credential_type` is a facade over it — see [anthropic_credential_types_tech](anthropic_credential_types_tech.md) |

---

## Integration points

- [ai_credentials_tech](ai_credentials_tech.md) — the probe path, `model_discovery_service`, `sdk_constants`, the credential bag
- [admin_ai_credential_provisioning](admin_ai_credential_provisioning.md) / [_tech](admin_ai_credential_provisioning_tech.md) — Providers (the entity), per-user key minting, and everything the `KeyProvisioner` capability feeds. `AIProvidersService._validate_shape` is the enforcing reader of `supports_minting`, `requires_base_url` and `requires_model`
- [anthropic_credential_types_tech](anthropic_credential_types_tech.md) — `classify_key` and the two Anthropic environment variables
- [Multi-SDK environments](../../agents/agent_environment_core/multi_sdk.md) — the SDK-engine axis `sdk_engine` feeds, and the credential bag the adapters fill
