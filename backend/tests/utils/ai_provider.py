"""Helpers for replacing AI provider adapters in tests.

The registry override — never ``unittest.mock.patch`` on a module attribute.
See ``tests/stubs/provider_adapter_stub.py`` for why, and for why the stubs wrap
the real adapters rather than replacing them.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from app.services.ai_providers import registry
from app.services.ai_providers.base import ProbeResult

# The scope list a chat-only OpenAI key is created with, re-exported so the API
# tests can assert the request body without importing ``app.services``.
from app.services.ai_providers.openai import CHAT_ONLY_SCOPES  # noqa: F401
from app.services.ai_providers.openrouter import OpenRouterKeyProvisioner
from tests.stubs.key_provisioner_stub import (
    ProvisionerRecorder,
    StubOpenAIProvisioner,
    StubOpenRouterProvisioner,
)
from tests.stubs.provider_adapter_stub import (
    ProviderProbeRecorder,
    RecordingProviderAdapter,
)


def _every_adapter() -> list:
    """Every credential adapter and every Provider-only adapter (OpenRouter).

    ``all_adapters`` lists credential types only; an OpenRouter Provider is
    resolved through the Provider lookup, so leaving it out would let a mint
    or a verify for it reach the real vendor.
    """
    adapters = list(registry.all_adapters())
    for adapter in registry.all_provider_adapters():
        if all(adapter is not seen for seen in adapters):
            adapters.append(adapter)
    return adapters


@contextmanager
def stub_all_providers(
    result: ProbeResult | None = None,
) -> Iterator[ProviderProbeRecorder]:
    """Intercept **every** provider's model listing, keeping every provider fact.

    One stub per real adapter, all sharing one call log. Yields the recorder, so
    the test can assert how many probes happened and which providers they went
    to.

    Covering every type (rather than only the one the test names) means a request
    that resolves to an unexpected provider is still intercepted instead of
    escaping to the network — while the wrapping keeps the credential bag, SDK
    engines and display names identical to production inside the block.
    """
    outcome = result or ProbeResult(ok=True, models=[], reason=None)
    recorder = ProviderProbeRecorder()
    stubs = [
        RecordingProviderAdapter(real, outcome, recorder)
        for real in _every_adapter()
    ]
    with registry.override_for_tests(*stubs):
        yield recorder


def probe_success(models: list[str]) -> ProbeResult:
    """A successful listing."""
    return ProbeResult(ok=True, models=models, reason=None)


def probe_skip(reason: str) -> ProbeResult:
    """A benign skip — the credential is fine, the listing is not applicable."""
    return ProbeResult(ok=True, models=[], reason=reason)


def probe_invalid_key() -> ProbeResult:
    """A real auth rejection."""
    return ProbeResult(ok=False, models=[], reason="invalid_key")


@contextmanager
def stub_minting_providers(
    *,
    openrouter: dict | None = None,
    **provisioner_kwargs,
) -> Iterator[tuple[ProviderProbeRecorder, ProvisionerRecorder]]:
    """Every provider stubbed, with OpenAI's key provisioner stubbed too.

    Wraps the real adapters exactly as :func:`stub_all_providers` does — so every
    provider fact (bag slots, SDK engine, display name, required fields) stays
    true inside the block — and additionally gives the OpenAI adapter a
    :class:`StubOpenAIProvisioner`, which is the *real* provisioner with only its
    HTTP replaced.

    ``provisioner_kwargs`` configure the stubbed provider's behaviour, never our
    own logic: ``spend_limit_absent=True`` makes the provider report a project
    with no hard limit and lets the real refusal fire. ``on_mint=<callable>`` is
    the one exception to "provider behaviour only", and it is a *timing* control
    rather than a behaviour one: it fires inside the create call, which is the
    only place a test can stand in the window where a key exists at the provider
    and nothing in our database names it yet.

    OpenRouter gets a :class:`StubOpenRouterProvisioner` configured by the
    ``openrouter`` dict (``mint_status``, ``revoke_status``, ``patch_status``,
    ``omit_hash``, ``on_patch``, ``on_mint``); it shares the administration recorder.

    Yields both recorders: probes, and administration calls.
    """
    outcome = ProbeResult(ok=True, models=[], reason=None)
    probes = ProviderProbeRecorder()
    provisioning = ProvisionerRecorder()
    stubs = []
    for real in _every_adapter():
        if isinstance(real.key_provisioner, OpenRouterKeyProvisioner):
            provisioner = StubOpenRouterProvisioner(
                provisioning, **(openrouter or {})
            )
        elif real.supports_minting:
            provisioner = StubOpenAIProvisioner(provisioning, **provisioner_kwargs)
        else:
            provisioner = None
        stubs.append(
            RecordingProviderAdapter(real, outcome, probes, provisioner)
        )
    with registry.override_for_tests(*stubs):
        yield probes, provisioning


KEY_PROVISIONING_EVENT = "ai_key_provisioning_updated"


@contextmanager
def captured_socket_events() -> Iterator[list[dict]]:
    """Every Socket.IO emit inside the block, as ``{event, data, room}``.

    The connector is swapped where ``event_service`` reads it, so an event
    that never reached the emit path is simply absent — the list is the
    evidence, not a mock's call count.
    """
    from unittest.mock import patch

    from tests.stubs.socketio_stub import StubSocketIOConnector

    stub = StubSocketIOConnector()
    with patch("app.services.events.event_service.socketio_connector", stub):
        yield stub.emitted_events


def key_provisioning_events(emitted: list[dict], room: str | None = None) -> list[dict]:
    """The ``ai_key_provisioning_updated`` events among ``emitted``, optionally
    only those sent to ``room``; each item is ``{"room", "meta"}``."""
    return [
        {"room": item["room"], "meta": item["data"]["meta"]}
        for item in emitted
        if isinstance(item.get("data"), dict)
        and item["data"].get("type") == KEY_PROVISIONING_EVENT
        and (room is None or item["room"] == room)
    ]
