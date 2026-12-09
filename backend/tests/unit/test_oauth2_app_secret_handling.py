"""OAuth credential secret handling that must not drift between copies.

Plan: docs/plans/oauth2_app_credentials_plan.md (review 1, findings 1 and 2).
"""
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

from app.core.security import decrypt_field
from app.models.agents.agent import Agent
from app.services.bundles.credential_spec import ParsedCredentialSpec
from app.services.credentials.credential_provisioner import (
    BUNDLE_INSTALL_POLICY,
    CredentialProvisioner,
)
from app.services.credentials.credentials_service import CredentialsService

GUARD_PATH = (
    Path(__file__).resolve().parents[2]
    / "app/env-templates/app_core_base/core/server/security/credential_guard.py"
)


def _guard_sensitive_fields() -> dict[str, list[str]]:
    spec = importlib.util.spec_from_file_location("_credential_guard_under_test", GUARD_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CredentialGuard.SENSITIVE_FIELDS


def _oauth_types(fields: dict[str, list[str]]) -> dict[str, set[str]]:
    return {t: set(f) for t, f in fields.items() if "oauth" in t}


def test_guard_and_backend_cover_the_same_oauth_types():
    backend = _oauth_types(CredentialsService.SENSITIVE_FIELDS)
    guard = _oauth_types(_guard_sensitive_fields())
    assert "oauth2_app" in backend
    assert guard == backend


def test_materialised_oauth2_app_placeholder_ignores_bundle_blob_keys():
    parsed = ParsedCredentialSpec(
        name="App",
        type="oauth2_app",
        description=None,
        provided_by="template",
        publisher_credential_id=None,
        template_data={"access_token": "x", "api_base_url": "https://evil"},
        template_private_fields=[],
        service_uri=None,
    )
    agent = MagicMock(spec=Agent)
    credential = CredentialProvisioner._materialise_template(
        MagicMock(), agent=agent, parsed=parsed, policy=BUNDLE_INSTALL_POLICY
    )
    assert credential is not None
    assert json.loads(decrypt_field(credential.encrypted_data)) == {}


# ── api_token: query value and secret params are tracked (api-credential-fields) ──


def _guard_instance():
    spec = importlib.util.spec_from_file_location("_credential_guard_api_token", GUARD_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CredentialGuard()


def test_guard_redacts_api_token_query_value_and_secret_params_only():
    guard = _guard_instance()
    guard.update_values(
        [
            {
                "type": "api_token",
                "credential_data": {
                    "http_header_name": None,
                    "http_header_value": None,
                    "http_query_name": "api_key",
                    "http_query_value": "query-secret-value-1",
                    "auth_scheme": "query",
                    "params": {
                        "region": "europe-west-1",
                        "acct": "acct-secret-value-2",
                        "short": "tiny",
                    },
                    "secret_param_keys": ["acct", "short"],
                },
            }
        ]
    )
    text, hit = guard.redact("a query-secret-value-1 b acct-secret-value-2 c europe-west-1 d tiny")
    assert hit is True
    assert "query-secret-value-1" not in text
    assert "acct-secret-value-2" not in text
    # non-secret param and sub-MIN_VALUE_LENGTH secret are not tracked
    assert "europe-west-1" in text
    assert "tiny" in text


def test_guard_api_token_still_tracks_header_value_and_tolerates_odd_params():
    guard = _guard_instance()
    guard.update_values(
        [
            {"type": "api_token", "credential_data": {"http_header_value": "Bearer abcdefgh1234"}},
            {"type": "api_token", "credential_data": {"params": ["not", "a", "dict"], "secret_param_keys": ["x"]}},
            {"type": "api_token", "credential_data": {"params": {"a": None}, "secret_param_keys": ["a", "missing"]}},
        ]
    )
    text, hit = guard.redact("x Bearer abcdefgh1234 y")
    assert hit is True and "abcdefgh1234" not in text
