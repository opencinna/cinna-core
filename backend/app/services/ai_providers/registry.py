"""The provider adapter registry.

One lookup replaces the per-provider ``if/elif`` chains and five-entry tables
that used to live in six unrelated modules.

**The test seam is here, deliberately.** Provider I/O must be replaceable
without ``unittest.mock.patch`` on a module attribute: a patched module
attribute stops intercepting the moment the call site is rewritten to reach the
provider by another route, and it does so silently — the patch target still
resolves, the test still passes, and the suite starts making real HTTPS calls.
:func:`override_for_tests` swaps what the registry *returns*, so any call that
goes through the registry is intercepted no matter which module makes it, and a
call that does not go through the registry fails loudly against a stub that
counts its invocations.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from app.models.credentials.ai_credential import AICredentialType
from app.services.ai_providers.anthropic import AnthropicAdapter
from app.services.ai_providers.base import AIProviderAdapter
from app.services.ai_providers.google import GoogleAdapter
from app.services.ai_providers.minimax import MiniMaxAdapter
from app.services.ai_providers.openai import OpenAIAdapter
from app.services.ai_providers.openai_compatible import OpenAICompatibleAdapter
from app.services.ai_providers.openrouter import OpenRouterAdapter


class UnknownProviderError(LookupError):
    """No adapter serves the requested credential type."""


# The one dictionary keyed on AICredentialType members in the codebase. It is
# inside this package on purpose — see ``base`` for the property and
# ``tests/architecture/provider_adapter_registry_test.py`` for its enforcement.
# Declaration order follows the enum so derived orderings (the credential bag's
# key order, for one) stay stable.
_ADAPTERS: dict[AICredentialType, AIProviderAdapter] = {
    AICredentialType.ANTHROPIC: AnthropicAdapter(),
    AICredentialType.MINIMAX: MiniMaxAdapter(),
    AICredentialType.OPENAI_COMPATIBLE: OpenAICompatibleAdapter(),
    AICredentialType.OPENAI: OpenAIAdapter(),
    AICredentialType.GOOGLE: GoogleAdapter(),
}

# The **Provider-type** lookup (``AIProvider.provider_type``), keyed by plain
# string. Every credential-type adapter serves the Provider type of the same
# value; OpenRouter is a Provider type only — its children are
# ``openai_compatible`` — so it appears here and not in ``_ADAPTERS``.
# Declaration order: the credential adapters in enum order, OpenRouter right
# after OpenAI.
_PROVIDER_ADAPTERS: dict[str, AIProviderAdapter] = {}
for _cred_type, _adapter in _ADAPTERS.items():
    _PROVIDER_ADAPTERS[_cred_type.value] = _adapter
    if _cred_type is AICredentialType.OPENAI:
        _openrouter = OpenRouterAdapter()
        _PROVIDER_ADAPTERS[_openrouter.provider_type] = _openrouter

# Populated only by ``override_for_tests``. A module-level dict rather than a
# ContextVar because the test client runs the app on a different thread from the
# test function, and a ContextVar set in the test would not be visible there.
_overrides: dict[AICredentialType, AIProviderAdapter] = {}
_provider_overrides: dict[str, AIProviderAdapter] = {}


def _provider_type_of(adapter: AIProviderAdapter) -> str | None:
    """The Provider type an adapter serves; a plain test object may lack the
    attribute, in which case it is its credential type's value."""
    declared = getattr(adapter, "provider_type", None)
    if declared:
        return str(declared)
    resolved = _coerce(getattr(adapter, "type", None))
    return resolved.value if resolved is not None else None


def _coerce(cred_type: AICredentialType | str | None) -> AICredentialType | None:
    """Best-effort coercion of a credential ``type`` to the enum.

    Rows load their ``type`` as either the enum or a plain string depending on
    the path, and callers pass raw request values. ``None`` means "no such
    provider", which callers translate into their own not-supported answer
    rather than an exception.
    """
    if isinstance(cred_type, AICredentialType):
        return cred_type
    if cred_type is None:
        return None
    try:
        return AICredentialType(cred_type)
    except ValueError:
        return None


def find_adapter(
    cred_type: AICredentialType | str | None,
) -> AIProviderAdapter | None:
    """The adapter for ``cred_type``, or ``None`` when nothing serves it.

    Use this where an unknown type is a normal outcome (probing a credential
    whose ``type`` column holds something the enum no longer has). Use
    :func:`get_adapter` where it is a bug.
    """
    resolved = _coerce(cred_type)
    if resolved is None:
        return None
    override = _overrides.get(resolved)
    if override is not None:
        return override
    return _ADAPTERS.get(resolved)


def get_adapter(cred_type: AICredentialType | str) -> AIProviderAdapter:
    """The adapter for ``cred_type``. Raises when nothing serves it."""
    adapter = find_adapter(cred_type)
    if adapter is None:
        raise UnknownProviderError(
            f"No AI provider adapter for credential type {cred_type!r}"
        )
    return adapter


def all_adapters() -> list[AIProviderAdapter]:
    """Every adapter, in enum declaration order, overrides applied."""
    return [
        _overrides.get(cred_type, adapter)
        for cred_type, adapter in _ADAPTERS.items()
    ]


def find_provider_adapter(
    provider_type: str | AICredentialType | None,
) -> AIProviderAdapter | None:
    """The adapter serving **Provider** type ``provider_type``, or ``None``.

    Use this wherever the question is about an ``ai_provider`` row (connect,
    verify, mint, revoke); use :func:`find_adapter` for a credential's type.
    """
    if provider_type is None:
        return None
    key = str(getattr(provider_type, "value", provider_type))
    override = _provider_overrides.get(key)
    if override is not None:
        return override
    return _PROVIDER_ADAPTERS.get(key)


def all_provider_adapters() -> list[AIProviderAdapter]:
    """Every Provider-type adapter, in declaration order, overrides applied."""
    return [
        _provider_overrides.get(provider_type, adapter)
        for provider_type, adapter in _PROVIDER_ADAPTERS.items()
    ]


def supported_types() -> list[AICredentialType]:
    """Every credential type the registry serves, in enum declaration order."""
    return list(_ADAPTERS)


@contextmanager
def override_for_tests(
    *adapters: AIProviderAdapter,
    for_all: AIProviderAdapter | None = None,
) -> Iterator[None]:
    """Replace registry entries for the duration of the block.

    ``override_for_tests(stub)`` replaces the entry for ``stub.type`` in both
    lookups; ``override_for_tests(for_all=stub)`` replaces every credential
    entry with one object.

    **An adapter whose Provider type differs from its credential type**
    (OpenRouter: ``openrouter`` vs ``openai_compatible``) replaces only the
    Provider lookup, so stubbing OpenRouter never swaps out the plain
    ``openai_compatible`` credential adapter.

    Prefer one stub per provider (``tests/utils/ai_provider.stub_all_providers``
    builds them by wrapping the real adapters). ``for_all`` hands the same object
    to every type, which also replaces every per-provider *fact* — the bag slots,
    the SDK engine, the display name — and that reshapes anything reading them.

    Restores the previous mapping on exit, including on exception, so a failing
    test cannot leak a stub into the next one.

    Raises :class:`UnknownProviderError` for an adapter whose ``type`` resolves
    to no provider: such an entry could never be looked up, so the override would
    silently be a no-op and the test would reach the real provider.
    """
    previous = dict(_overrides)
    previous_providers = dict(_provider_overrides)
    try:
        if for_all is not None:
            for cred_type in _ADAPTERS:
                _overrides[cred_type] = for_all
        for adapter in adapters:
            resolved = _coerce(adapter.type)
            if resolved is None:
                raise UnknownProviderError(
                    f"Cannot override provider type {adapter.type!r}: it resolves "
                    f"to no AICredentialType, so the override would never be used."
                )
            provider_type = _provider_type_of(adapter)
            if provider_type is not None:
                _provider_overrides[provider_type] = adapter
            if provider_type in (None, resolved.value):
                _overrides[resolved] = adapter
        yield
    finally:
        _overrides.clear()
        _overrides.update(previous)
        _provider_overrides.clear()
        _provider_overrides.update(previous_providers)
