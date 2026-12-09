"""Pure helpers for ``api_token`` credential data (no DB, no I/O).

One module owns the stored ``credential_data`` rules for ``api_token``
credentials, so every write path, the env-sync derivation, slot prefill and
the completeness check agree:

- ``validate_api_token_data``: write-time validation and normalisation.
- ``render`` / ``derive``: the delivered payload (header pair, query pair,
  ``auth_scheme``, ``params``, ``secret_param_keys``).
- ``prefill_from_slot``: the stored data a slot-prefilled placeholder starts
  with, including the server-owned ``declared_fields``.
- ``missing_declared`` / ``missing_fields``: completeness.

Stored shape (all keys optional; ``{}`` is a valid draft)::

    {
        "api_token": "<secret>",
        "api_token_type": "bearer" | "custom" | "basic" | "query",
        "api_token_template": "X-Api-Key: {TOKEN}",      # custom
        "basic_username": "{param.email}",               # basic
        "query_param_name": "api_key",                   # query
        "params": [{"key": "email", "value": "...", "secret": false}],
        "declared_fields": [{"key", "label", "description"?, "required",
                             "secret", "placeholder"?}],  # server-owned
    }

Error messages name keys, types and parameter names only, never a value.
"""

from __future__ import annotations

import base64
import re
from typing import Any

SCHEMES = ("bearer", "custom", "basic", "query")
DEFAULT_SCHEME = "bearer"
DEFAULT_TEMPLATE = "Authorization: Bearer {TOKEN}"
DEFAULT_HEADER_NAME = "Authorization"

PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
QUERY_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
PLACEHOLDER_RE = re.compile(r"\{param\.([a-z][a-z0-9_]{0,39})\}")
# One pass over both placeholder kinds, so a substituted value is never
# re-scanned for placeholders.
_RENDER_RE = re.compile(r"\{TOKEN\}|\{param\.([a-z][a-z0-9_]{0,39})\}")

MAX_PARAMS = 20
MAX_VALUE = 4096

# Stored keys that only the server writes (slot prefill). A generic update
# keeps the stored copy; a posted copy is dropped.
SERVER_OWNED_KEYS = ("declared_fields",)

_PARAMS_SHAPE_MESSAGE = "params must be a list of {key, value, secret}"


class ApiTokenDataError(Exception):
    """Invalid ``api_token`` credential data.

    Deliberately not a ``ValueError``: credential update routes map
    ``ValueError`` to 400/404, while this maps to 422. ``message`` names keys
    only, never values.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# ── validation ───────────────────────────────────────────────────────────


def _normalise_params(raw: Any) -> list[dict]:
    """Return ``params`` as ``[{key, value: str, secret: bool}]`` or raise."""
    if not isinstance(raw, list):
        raise ApiTokenDataError(_PARAMS_SHAPE_MESSAGE)
    entries: list[dict] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            raise ApiTokenDataError(_PARAMS_SHAPE_MESSAGE)
        value = item.get("value")
        secret = item.get("secret", False)
        if value is not None and not isinstance(value, str):
            raise ApiTokenDataError(_PARAMS_SHAPE_MESSAGE)
        if secret is not None and not isinstance(secret, bool):
            raise ApiTokenDataError(_PARAMS_SHAPE_MESSAGE)
        entries.append(
            {"key": item["key"], "value": value or "", "secret": bool(secret)}
        )
    if len(entries) > MAX_PARAMS:
        raise ApiTokenDataError(f"too many params (max {MAX_PARAMS})")
    seen: set[str] = set()
    for entry in entries:
        key = entry["key"]
        if not PARAM_KEY_RE.match(key):
            raise ApiTokenDataError(f"invalid param key '{key}'")
        if key in seen:
            raise ApiTokenDataError(f"duplicate param key '{key}'")
        seen.add(key)
        if len(entry["value"]) > MAX_VALUE:
            raise ApiTokenDataError(
                f"param '{key}' value is too long (max {MAX_VALUE})"
            )
    return entries


def _declared_keys(data: dict) -> list[str]:
    """Keys of the well-formed ``declared_fields`` entries, in order."""
    declared = data.get("declared_fields")
    if not isinstance(declared, list):
        return []
    return [
        field["key"]
        for field in declared
        if isinstance(field, dict) and isinstance(field.get("key"), str)
    ]


def _declared_secret_keys(data: dict) -> list[str]:
    """Keys of the well-formed ``declared_fields`` entries marked ``secret``."""
    declared = data.get("declared_fields")
    if not isinstance(declared, list):
        return []
    return [
        field["key"]
        for field in declared
        if isinstance(field, dict)
        and isinstance(field.get("key"), str)
        and field.get("secret") is True
    ]


def _check_placeholders(field_name: str, template: Any, known: set[str]) -> None:
    if not isinstance(template, str):
        return
    for key in PLACEHOLDER_RE.findall(template):
        if key not in known:
            raise ApiTokenDataError(f"{field_name} references unknown param '{key}'")


def _is_blank(value: Any) -> bool:
    return value is None or value == ""


def validate_api_token_data(data: dict) -> dict:
    """Validate ``api_token`` stored data and return a normalised copy.

    Checks run in this order and the first failure raises
    ``ApiTokenDataError``: ``api_token_type``; ``params`` shape, count, key,
    duplicate and value length; the current scheme's required input
    (``basic_username`` / ``query_param_name``); unknown placeholders in
    ``api_token_template`` (custom) then ``basic_username`` (basic).

    Inputs belonging to another scheme are kept unvalidated, so switching the
    scheme back loses nothing. Unknown keys are kept as given. ``{}`` passes.
    """
    normalised = dict(data)
    if not normalised:
        return normalised

    raw_scheme = normalised.get("api_token_type", DEFAULT_SCHEME)
    if raw_scheme is not None and raw_scheme not in SCHEMES:
        raise ApiTokenDataError(f"invalid api_token_type '{raw_scheme}'")
    # Same semantics as ``derive`` (a null type is the legacy custom rule).
    scheme = effective_scheme(normalised)

    if "params" in normalised and normalised["params"] is not None:
        normalised["params"] = _normalise_params(normalised["params"])
    elif "params" in normalised:
        normalised["params"] = []
    params = normalised.get("params") or []

    # A declared secret field is never downgraded by a client payload.
    secret_keys = set(_declared_secret_keys(normalised))
    for entry in params:
        if entry["key"] in secret_keys:
            entry["secret"] = True

    if scheme == "basic" and _is_blank(normalised.get("basic_username")):
        raise ApiTokenDataError("basic_username is required for api_token_type 'basic'")
    if scheme == "query":
        name = normalised.get("query_param_name")
        if _is_blank(name):
            raise ApiTokenDataError(
                "query_param_name is required for api_token_type 'query'"
            )
        if not isinstance(name, str) or not QUERY_NAME_RE.match(name):
            raise ApiTokenDataError(f"invalid query_param_name '{name}'")

    known = {entry["key"] for entry in params} | set(_declared_keys(normalised))
    if scheme == "custom":
        _check_placeholders(
            "api_token_template", normalised.get("api_token_template"), known
        )
    if scheme == "basic":
        _check_placeholders("basic_username", normalised.get("basic_username"), known)
    return normalised


# ── derivation ───────────────────────────────────────────────────────────


def render(template: str, token: str, params: dict[str, str]) -> str:
    """Replace ``{TOKEN}`` and ``{param.<key>}`` in ``template``.

    An unknown or absent param renders as ``""``. Nothing else is syntax:
    no escaping, no expressions.
    """

    def _substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        if key is None:
            return token
        return params.get(key, "")

    return _RENDER_RE.sub(_substitute, template)


def _params_dict(data: dict) -> tuple[dict[str, str], list[str]]:
    """Stored ``params`` list as ``({key: value}, secret_keys)`` in list order."""
    params: dict[str, str] = {}
    secret_keys: list[str] = []
    raw = data.get("params")
    if not isinstance(raw, list):
        return params, secret_keys
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        key = item["key"]
        value = item.get("value")
        params[key] = "" if value is None else str(value)
        if item.get("secret") is True and key not in secret_keys:
            secret_keys.append(key)
    return params, secret_keys


def _split_header(header_string: str) -> tuple[str, str]:
    """``"Name: value"`` split at the first colon; no colon → Authorization."""
    if ":" in header_string:
        name, value = header_string.split(":", 1)
        return name.strip(), value.strip()
    return DEFAULT_HEADER_NAME, header_string


def effective_scheme(data: dict) -> str:
    """The scheme ``derive`` uses: missing → bearer, unknown (legacy) → custom."""
    scheme = data.get("api_token_type", DEFAULT_SCHEME)
    return scheme if scheme in SCHEMES else "custom"


def derive(data: dict) -> dict:
    """The delivered payload for stored ``api_token`` data (without ``service_uri``).

    Keys: ``http_header_name``, ``http_header_value``, ``http_query_name``,
    ``http_query_value``, ``auth_scheme``, ``params`` (``{key: value}``,
    secrets included) and ``secret_param_keys``. Bearer and custom header
    pairs are byte-identical to the pre-params derivation.
    """
    scheme = effective_scheme(data)
    token = data.get("api_token", "")
    token = "" if token is None else str(token)
    params, secret_keys = _params_dict(data)

    header_name: str | None = None
    header_value: str | None = None
    query_name: str | None = None
    query_value: str | None = None

    if scheme == "bearer":
        header_name, header_value = DEFAULT_HEADER_NAME, f"Bearer {token}"
    elif scheme == "custom":
        template = data.get("api_token_template", DEFAULT_TEMPLATE)
        if template is None:
            template = DEFAULT_TEMPLATE
        header_name, header_value = _split_header(render(str(template), token, params))
    elif scheme == "basic":
        username = render(str(data.get("basic_username") or ""), token, params)
        encoded = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
        header_name, header_value = DEFAULT_HEADER_NAME, f"Basic {encoded}"
    else:  # query
        query_name = data.get("query_param_name") or None
        query_value = token

    return {
        "http_header_name": header_name,
        "http_header_value": header_value,
        "http_query_name": query_name,
        "http_query_value": query_value,
        "auth_scheme": scheme,
        "params": params,
        "secret_param_keys": secret_keys,
    }


# ── slot prefill and completeness ────────────────────────────────────────


def prefill_from_slot(auth: dict | None, fields: list | None) -> dict:
    """Stored data for a placeholder prefilled from a slot's ``auth``/``fields``.

    ``auth`` is the slot's ``{scheme, template?, username?, query_param?}``;
    ``fields`` its ``[{key, label?, description?, required, secret, default?,
    placeholder?}]``. Returns ``{}`` when neither is declared. Not validated:
    slot declarations are validated when the manifest is parsed.
    """
    data: dict = {}
    if isinstance(auth, dict) and auth:
        if auth.get("scheme"):
            data["api_token_type"] = auth["scheme"]
        if auth.get("template"):
            data["api_token_template"] = auth["template"]
        elif auth.get("scheme") == "custom":
            data["api_token_template"] = DEFAULT_TEMPLATE
        if auth.get("username"):
            data["basic_username"] = auth["username"]
        if auth.get("query_param"):
            data["query_param_name"] = auth["query_param"]

    declared: list[dict] = []
    params: list[dict] = []
    for field in fields or []:
        if not isinstance(field, dict) or not isinstance(field.get("key"), str):
            continue
        key = field["key"]
        secret = bool(field.get("secret", False))
        entry: dict = {
            "key": key,
            "label": field.get("label") or key,
            "required": bool(field.get("required", False)),
            "secret": secret,
        }
        if field.get("description"):
            entry["description"] = field["description"]
        if field.get("placeholder"):
            entry["placeholder"] = field["placeholder"]
        declared.append(entry)
        default = field.get("default")
        params.append(
            {
                "key": key,
                "value": "" if default is None else str(default),
                "secret": secret,
            }
        )
    if declared:
        data["params"] = params
        data["declared_fields"] = declared
    return data


def missing_declared(data: dict) -> list[str]:
    """Required ``declared_fields`` keys whose ``params`` value is empty, in order."""
    declared = data.get("declared_fields")
    if not isinstance(declared, list):
        return []
    values, _ = _params_dict(data)
    return [
        field["key"]
        for field in declared
        if isinstance(field, dict)
        and isinstance(field.get("key"), str)
        and field.get("required") is True
        and _is_blank(values.get(field["key"]))
    ]


def missing_fields(data: dict) -> list[str]:
    """Every input an ``api_token`` credential still needs to be complete.

    ``api_token``; the scheme's input (``api_token_template`` for custom,
    ``basic_username`` for basic, ``query_param_name`` for query); then the
    required declared fields from ``missing_declared``. A missing
    ``api_token_type`` means bearer.
    """
    missing: list[str] = []
    if _is_blank(data.get("api_token")):
        missing.append("api_token")
    scheme = data.get("api_token_type", DEFAULT_SCHEME)
    scheme_input = (
        {
            "custom": "api_token_template",
            "basic": "basic_username",
            "query": "query_param_name",
        }.get(scheme)
        if isinstance(scheme, str)
        else None
    )
    if scheme_input and _is_blank(data.get(scheme_input)):
        missing.append(scheme_input)
    missing.extend(missing_declared(data))
    return missing
