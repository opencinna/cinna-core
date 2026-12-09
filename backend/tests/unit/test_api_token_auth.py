"""Pure unit tests for ``app.services.credentials.api_token_auth``.

API-observable behaviour (create/update 422s, env sync) lives in
``tests/api/credentials/test_api_token_credential_fields.py`` and
``tests/api/credentials/test_api_token_fields_env_sync.py``.
"""
import pytest

from app.services.credentials import api_token_auth as ata
from app.services.credentials.api_token_auth import ApiTokenDataError


def _err(data: dict) -> str:
    with pytest.raises(ApiTokenDataError) as exc:
        ata.validate_api_token_data(data)
    return exc.value.message


# ── derive ────────────────────────────────────────────────────────────────


def test_derive_basic_uses_rendered_username_and_token():
    out = ata.derive(
        {"api_token_type": "basic", "basic_username": "me@org.com", "api_token": "tok"}
    )
    assert out["http_header_name"] == "Authorization"
    assert out["http_header_value"] == "Basic bWVAb3JnLmNvbTp0b2s="
    assert out["http_query_name"] is None and out["http_query_value"] is None
    assert out["auth_scheme"] == "basic"
    assert "service_uri" not in out
    assert set(out) == {
        "http_header_name", "http_header_value", "http_query_name",
        "http_query_value", "auth_scheme", "params", "secret_param_keys",
    }


def test_derive_basic_username_may_use_a_param_placeholder():
    out = ata.derive(
        {
            "api_token_type": "basic",
            "basic_username": "{param.email}",
            "api_token": "tok",
            "params": [{"key": "email", "value": "me@org.com", "secret": False}],
        }
    )
    assert out["http_header_value"] == "Basic bWVAb3JnLmNvbTp0b2s="


def test_derive_query_has_no_header_and_sets_query_pair():
    out = ata.derive(
        {"api_token_type": "query", "query_param_name": "api_key", "api_token": "tok"}
    )
    assert out["http_header_name"] is None and out["http_header_value"] is None
    assert out["http_query_name"] == "api_key"
    assert out["http_query_value"] == "tok"
    assert out["auth_scheme"] == "query"


def test_derive_custom_template_renders_token_and_params_in_list_order():
    out = ata.derive(
        {
            "api_token_type": "custom",
            "api_token_template": "X-Api-Key: {TOKEN}:{param.region}",
            "api_token": "tok",
            "params": [
                {"key": "region", "value": "eu", "secret": False},
                {"key": "acct", "value": "a-1", "secret": True},
            ],
        }
    )
    assert out["http_header_name"] == "X-Api-Key"
    assert out["http_header_value"] == "tok:eu"
    assert out["params"] == {"region": "eu", "acct": "a-1"}
    assert list(out["params"]) == ["region", "acct"]
    assert out["secret_param_keys"] == ["acct"]


def test_derive_custom_template_without_colon_is_an_authorization_value():
    out = ata.derive(
        {"api_token_type": "custom", "api_token_template": "Token {TOKEN}", "api_token": "t"}
    )
    assert out["http_header_name"] == "Authorization"
    assert out["http_header_value"] == "Token t"


def test_derive_unknown_placeholder_renders_empty():
    out = ata.derive(
        {
            "api_token_type": "custom",
            "api_token_template": "X-A: {param.nope}-{TOKEN}",
            "api_token": "t",
        }
    )
    assert out["http_header_value"] == "-t"


def test_derive_old_shape_rows_keep_todays_header_pair():
    bearer = ata.derive({"api_token_type": "bearer", "api_token": "abc"})
    assert (bearer["http_header_name"], bearer["http_header_value"]) == (
        "Authorization", "Bearer abc")
    assert bearer["auth_scheme"] == "bearer"
    assert bearer["http_query_name"] is None and bearer["http_query_value"] is None
    assert bearer["params"] == {} and bearer["secret_param_keys"] == []

    missing = ata.derive({"api_token": "abc"})
    assert missing["auth_scheme"] == "bearer"
    assert missing["http_header_value"] == "Bearer abc"

    custom = ata.derive(
        {"api_token_type": "custom", "api_token_template": "X-Key: {TOKEN}", "api_token": "abc"}
    )
    assert (custom["http_header_name"], custom["http_header_value"]) == ("X-Key", "abc")

    # Unknown (legacy) type behaves as custom with the default template.
    legacy = ata.derive({"api_token_type": "weird", "api_token": "abc"})
    assert legacy["auth_scheme"] == "custom"
    assert legacy["http_header_value"] == "Bearer abc"
    none_type = ata.derive({"api_token_type": None, "api_token": "abc"})
    assert none_type["auth_scheme"] == "custom"


def test_effective_scheme():
    assert ata.effective_scheme({}) == "bearer"
    assert ata.effective_scheme({"api_token_type": "query"}) == "query"
    assert ata.effective_scheme({"api_token_type": "x"}) == "custom"
    assert ata.effective_scheme({"api_token_type": None}) == "custom"


def test_render_does_not_rescan_substituted_values():
    assert ata.render("{TOKEN}", "{param.a}", {"a": "X"}) == "{param.a}"
    assert ata.render("{param.a}{TOKEN}", "t", {"a": "{TOKEN}"}) == "{TOKEN}t"


# ── validate_api_token_data: every message verbatim ──────────────────────


def test_validate_messages_verbatim_and_value_free():
    assert _err({"api_token_type": "oauth"}) == "invalid api_token_type 'oauth'"
    assert _err({"params": "nope"}) == "params must be a list of {key, value, secret}"
    assert _err({"params": ["x"]}) == "params must be a list of {key, value, secret}"
    assert _err({"params": [{"key": "a", "value": 5}]}) == (
        "params must be a list of {key, value, secret}")
    too_many = [{"key": f"k{i}", "value": "", "secret": False} for i in range(21)]
    assert _err({"params": too_many}) == "too many params (max 20)"
    assert _err({"params": [{"key": "Bad-Key", "value": "v"}]}) == "invalid param key 'Bad-Key'"
    assert _err({"params": [{"key": "a", "value": "1"}, {"key": "a", "value": "2"}]}) == (
        "duplicate param key 'a'")
    long_msg = _err({"params": [{"key": "a", "value": "x" * 4097, "secret": True}]})
    assert long_msg == "param 'a' value is too long (max 4096)"
    assert "xxx" not in long_msg
    assert _err({"api_token_type": "basic"}) == (
        "basic_username is required for api_token_type 'basic'")
    assert _err({"api_token_type": "query"}) == (
        "query_param_name is required for api_token_type 'query'")
    assert _err({"api_token_type": "query", "query_param_name": "bad name!"}) == (
        "invalid query_param_name 'bad name!'")
    assert _err({"api_token_type": "custom", "api_token_template": "X: {param.zz}"}) == (
        "api_token_template references unknown param 'zz'")
    assert _err({"api_token_type": "basic", "basic_username": "{param.zz}"}) == (
        "basic_username references unknown param 'zz'")


def test_validate_order_type_before_params_before_scheme_inputs():
    # type error wins over a bad param
    assert _err({"api_token_type": "x", "params": "bad"}).startswith("invalid api_token_type")
    # params error wins over a missing basic_username
    assert _err({"api_token_type": "basic", "params": "bad"}).startswith("params must be")
    # missing scheme input wins over an unknown placeholder
    assert _err({"api_token_type": "basic", "basic_username": ""}).startswith("basic_username is required")


def test_validate_passes_and_normalises():
    assert ata.validate_api_token_data({}) == {}
    out = ata.validate_api_token_data(
        {
            "api_token": "t",
            "api_token_type": "basic",
            "basic_username": "{param.email}",
            "params": [{"key": "email", "value": None}, {"key": "z", "value": "1", "secret": True}],
        }
    )
    assert out["params"] == [
        {"key": "email", "value": "", "secret": False},
        {"key": "z", "value": "1", "secret": True},
    ]
    # Placeholder may name a declared field even if no param exists yet.
    ata.validate_api_token_data(
        {
            "api_token_type": "basic",
            "basic_username": "{param.email}",
            "declared_fields": [{"key": "email", "required": True}],
        }
    )
    # Inputs of another scheme are kept, not validated.
    kept = ata.validate_api_token_data(
        {"api_token_type": "bearer", "query_param_name": "bad name!", "basic_username": "u"}
    )
    assert kept["query_param_name"] == "bad name!"
    # input is not mutated
    src = {"params": [{"key": "a", "value": None}]}
    ata.validate_api_token_data(src)
    assert src["params"][0]["value"] is None


def test_api_token_data_error_is_not_a_value_error():
    assert not issubclass(ApiTokenDataError, ValueError)


# ── missing_declared / missing_fields ────────────────────────────────────


def test_missing_declared_lists_required_empty_fields_in_order():
    data = {
        "declared_fields": [
            {"key": "a", "required": True},
            {"key": "b", "required": False},
            {"key": "c", "required": True},
            {"key": "d", "required": True},
        ],
        "params": [
            {"key": "a", "value": "", "secret": False},
            {"key": "c", "value": "x", "secret": False},
        ],
    }
    assert ata.missing_declared(data) == ["a", "d"]
    assert ata.missing_declared({}) == []
    assert ata.missing_declared({"declared_fields": "junk"}) == []


def test_missing_fields_combines_token_scheme_input_and_declared():
    assert ata.missing_fields({}) == ["api_token"]
    assert ata.missing_fields({"api_token": "t"}) == []
    assert ata.missing_fields({"api_token": "t", "api_token_type": "custom"}) == [
        "api_token_template"]
    assert ata.missing_fields({"api_token": "t", "api_token_type": "basic"}) == [
        "basic_username"]
    assert ata.missing_fields({"api_token_type": "query"}) == [
        "api_token", "query_param_name"]
    assert ata.missing_fields(
        {
            "api_token": "t",
            "declared_fields": [{"key": "a", "required": True}],
        }
    ) == ["a"]


# ── prefill_from_slot ─────────────────────────────────────────────────────


def test_prefill_from_slot_maps_auth_and_fields():
    out = ata.prefill_from_slot(
        {"scheme": "basic", "username": "{param.email}"},
        [
            {"key": "email", "label": "Email", "required": True, "secret": False,
             "default": "me@org.com", "placeholder": "you@x.com", "description": "Login"},
            {"key": "acct", "secret": True},
        ],
    )
    assert out["api_token_type"] == "basic"
    assert out["basic_username"] == "{param.email}"
    assert "api_token_template" not in out and "query_param_name" not in out
    assert out["params"] == [
        {"key": "email", "value": "me@org.com", "secret": False},
        {"key": "acct", "value": "", "secret": True},
    ]
    assert out["declared_fields"][0] == {
        "key": "email", "label": "Email", "required": True, "secret": False,
        "description": "Login", "placeholder": "you@x.com",
    }
    assert out["declared_fields"][1]["key"] == "acct"
    assert out["declared_fields"][1]["secret"] is True


def test_prefill_from_slot_query_custom_and_empty():
    q = ata.prefill_from_slot({"scheme": "query", "query_param": "api_key"}, None)
    assert q == {"api_token_type": "query", "query_param_name": "api_key"}
    c = ata.prefill_from_slot({"scheme": "custom", "template": "X: {TOKEN}"}, [])
    assert c == {"api_token_type": "custom", "api_token_template": "X: {TOKEN}"}
    assert ata.prefill_from_slot(None, None) == {}
    assert ata.prefill_from_slot({}, []) == {}


def test_validate_never_downgrades_a_declared_secret_param():
    stored = ata.prefill_from_slot(
        {"scheme": "bearer"},
        [{"key": "client_secret", "required": True, "secret": True}],
    )
    payload = {
        "api_token": "tok",
        "declared_fields": stored["declared_fields"],
        "params": [{"key": "client_secret", "value": "s3cr3t-value-123", "secret": False}],
    }
    out = ata.validate_api_token_data(payload)
    assert out["params"][0]["secret"] is True
    assert ata.derive(out)["secret_param_keys"] == ["client_secret"]


def test_validate_null_type_is_checked_as_custom_but_derive_unchanged():
    data = {"api_token": "t", "api_token_type": None, "api_token_template": "X: {param.nope}"}
    with pytest.raises(ApiTokenDataError) as exc:
        ata.validate_api_token_data(data)
    assert exc.value.message == "api_token_template references unknown param 'nope'"
    assert ata.derive({"api_token": "t", "api_token_type": None})["auth_scheme"] == "custom"


def test_prefill_custom_scheme_without_template_uses_the_default_template():
    out = ata.prefill_from_slot({"scheme": "custom"}, None)
    assert out == {"api_token_type": "custom", "api_token_template": ata.DEFAULT_TEMPLATE}
    assert "api_token_template" not in ata.missing_fields({**out, "api_token": "t"})
