#!/usr/bin/env python3
"""Credential access for this agent — the same call locally and in the cloud.

Precedence: the injected CINNA_SLOTS_FILE array, credentials/credentials.json
(array or envelope), the legacy root object, environment, then credentials/.env.
When Cinna Desktop locks the agent's credentials it sets CINNA_SLOTS_BROKER_URL
instead: the array is then read from that loopback broker (no file is read, the
path is ignored), and a slot the answer covers is never filled from the
environment or .env. A locked or declined read raises :class:`CredentialLocked`,
a :class:`CredentialError`.
Attached entries replace a whole slot; placeholders never merge environment fields.
Each variable the host sets is read by its CINNA_SLOTS_* name, then by its older
CINNA_CREDENTIALS_* name (engines may scrub secret-looking environment names):
CINNA_SLOTS_FILE (CINNA_CREDENTIALS_PATH), CINNA_SLOTS_BROKER_URL
(CINNA_CREDENTIALS_URL), CINNA_SLOTS_BEARER (CINNA_CREDENTIALS_TOKEN),
CINNA_SLOTS_REFRESH_URL (CINNA_CREDENTIALS_TOKEN_URL) and CINNA_SLOTS_SCRATCH
(CINNA_CREDENTIALS_SCRATCH).
An attached entry the host could not deliver carries ``unavailable_reason`` (the
Core refusal reason, e.g. ``local_use_not_allowed``); it blocks the env fallback
like a placeholder, and the error names the reason.

Use one call either way::

    from cinna_credentials import get_credential

    password = get_credential("Odoo", "password")
    odoo = get_credential("Odoo")            # every field of the slot, as a dict

An ``api_token`` slot arrives derived, locally and in the cloud alike: a header
pair, or a query pair for the ``query`` scheme. Send it as it is, never build
the header from the raw token; extra parameters (an account email, a region)
come from ``credential_param``::

    from cinna_credentials import api_token_auth, api_token_headers, credential_param

    auth = api_token_auth("vendor-api")          # any scheme
    resp = requests.get(url, headers=auth["headers"], params=auth["query"])
    resp = requests.get(url, headers=api_token_headers("vendor-api"))  # header schemes
    region = credential_param("vendor-api", "region")

A library that needs a service-account key file gets a path::

    from cinna_credentials import service_account_file_path

    creds = Credentials.from_service_account_file(service_account_file_path("gcp"))

A ``file`` slot (a secret file such as a certificate or a keystore) is read by
slot name, credential id or the file's original name, in that order; never open
it by path::

    from cinna_credentials import credential_file_bytes, credential_file_path

    pem = credential_file_bytes("client-cert")          # the bytes, no file written
    ctx.load_cert_chain(credential_file_path("client-cert"))

An OAuth slot (Google, ``oauth2_app``) is used through a fresh access token,
asked for right before each batch, never held::

    from cinna_credentials import access_token, require_credential

    odoo = require_credential("odoo")              # identity, agent_params, api_base_url
    tok = access_token("odoo", min_ttl=300)        # slot name, service URI or credential id

Call another agent's REST API through an issued ``agent_api`` key::

    from cinna_credentials import agent_api_session

    api = agent_api_session("crm-agent-api")
    deals = api.get_json("/deals", params={"stage": "open"})

Never print, log or pass a returned value anywhere but the client that needs it.
"""

from __future__ import annotations

import atexit
import base64
import binascii
import http.client
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

AGENT_ROOT = Path(__file__).resolve().parents[1]
HELPER_VERSION = "1.39.0"
CLOUD_CREDENTIALS = AGENT_ROOT / "credentials" / "credentials.json"
LOCAL_ENV = AGENT_ROOT / "credentials" / ".env"
MANIFEST = AGENT_ROOT / "cinna-agent.json"


class CredentialError(RuntimeError):
    """A declared credential, or one of its fields, is not configured."""


class CredentialLocked(CredentialError):
    """Cinna Desktop did not release the credentials: the user declined, did not
    unlock in time, or Cinna is not running. Caught by ``except CredentialError``."""


def _read_json(path: Path) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _slots() -> list[dict]:
    manifest = _read_json(MANIFEST)
    if not isinstance(manifest, dict):
        return []
    slots = manifest.get("credentials")
    return [s for s in slots if isinstance(s, dict)] if isinstance(slots, list) else []


def _slot(name: str) -> dict:
    slots = _slots()
    for slot in slots:
        if slot.get("name") == name:
            return slot
    # A type or service_uri names a slot only when it is unambiguous; with two
    # slots of one type the first would silently resolve the wrong credential.
    matches = [s for s in slots if s.get("type") == name or s.get("service_uri") == name]
    if len(matches) > 1:
        names = ", ".join(repr(s.get("name")) for s in matches)
        raise CredentialError(
            f"credential {name!r} matches several declared slots ({names}). "
            f"Ask for it by slot name."
        )
    return matches[0] if matches else {}


# Why the host could not deliver an attached credential (Core refusal reasons).
_UNAVAILABLE_HINTS = {
    "local_use_not_allowed": "its owner has not allowed use on this computer",
    "no_access": "it is no longer shared with you",
    "not_found": "it no longer exists",
    "unsupported_type": "this credential type cannot be used on this computer",
    # Issued agent_api keys (cloud and Desktop alike); ``key_status`` is the detail.
    "key_revoked": "the key was revoked by its issuer or its producer is gone",
    "key_expired": "the key has expired",
    "key_paused": "the producer has paused API access",
    # OAuth types (contract 1.14.0): core holds the refresh token.
    "pending_authorization": "the account has not been connected yet",
    "reauthorization_required": "the provider needs the account reconnected",
    "token_unavailable": "the provider did not issue a token just now; try again",
    "oauth_app_disabled": "an administrator disabled this OAuth application",
}


def _unavailable_hint(entries: list[dict]) -> str | None:
    for entry in entries:
        reason = entry.get("unavailable_reason")
        if isinstance(reason, str) and reason:
            hint = _UNAVAILABLE_HINTS.get(reason, "it could not be delivered")
            status = entry.get("key_status")
            if isinstance(status, str) and status:
                return f"{hint} ({reason}, key_status {status})"
            return f"{hint} ({reason})"
    return None


def derive_env_prefix(name: str) -> str:
    """``Vendor Portal`` -> ``VENDOR_PORTAL_``. Used when a slot declares none."""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").upper()
    if not cleaned:
        raise CredentialError("credential name has no usable characters")
    if not cleaned[0].isalpha():
        cleaned = "C_" + cleaned
    return cleaned + "_"


def _env_prefix(name: str) -> str:
    declared = _slot(name).get("env_prefix")
    return declared if isinstance(declared, str) and declared else derive_env_prefix(name)


def _parse_env_file(path: Path) -> dict[str, str]:
    """Minimal .env reader: ``KEY=value``, optional ``export``, # comments,
    optional single or double quotes. No interpolation, by design."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


# --------------------------------------------------------------------------- #
# Credentials Lock: the desktop loopback broker (contract 1.29.0)               #
# --------------------------------------------------------------------------- #

# (name, older name) of each variable the host sets; read with _env. The names
# avoid words such as TOKEN or CREDENTIAL, which engines may scrub from the
# environment of the processes they start.
SLOTS_FILE_ENV = ("CINNA_SLOTS_FILE", "CINNA_CREDENTIALS_PATH")
BROKER_URL_ENV = ("CINNA_SLOTS_BROKER_URL", "CINNA_CREDENTIALS_URL")
BROKER_TOKEN_ENV = ("CINNA_SLOTS_BEARER", "CINNA_CREDENTIALS_TOKEN")
SCRATCH_ENV = ("CINNA_SLOTS_SCRATCH", "CINNA_CREDENTIALS_SCRATCH")
BROKER_TIMEOUT_SECONDS = 120
BROKER_CACHE_SECONDS = 5.0

# Never through http_proxy / https_proxy: the broker is on loopback.
_BROKER_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# (url, token) -> (monotonic expiry, entries). Only 200 answers are cached.
_broker_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
# scratch path -> pid that wrote it; a forked child never removes its parent's.
_scratch_files: dict[Path, int] = {}
# Per-credential directories (``<pid>/<id>/``) holding secret files; removed with
# their last file, and the ``<pid>/`` above them with it when that empties.
_scratch_id_dirs: set[Path] = set()
_scratch_cleanup_registered = False


def _env(new: str, old: str) -> str:
    """``$new``, else ``$old``, stripped; an empty value counts as unset."""
    return os.environ.get(new, "").strip() or os.environ.get(old, "").strip()


def _env_names(names: tuple[str, str]) -> str:
    """Both names of a variable, for an error message."""
    return f"{names[0]} (or {names[1]})"


def _broker_url() -> str | None:
    return _env(*BROKER_URL_ENV) or None


def _locked_message(label: str | None, why: str) -> str:
    subject = f"credential {label!r}" if label else "credentials"
    return f"{subject} locked: {why}."


def _broker_detail(body: bytes) -> str:
    """The refusal's ``detail.message`` (or ``detail.code``, or a plain-string
    ``detail``) for the error text; empty when the body says nothing usable.
    The status alone decides what is raised."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("code")
    return detail.strip() if isinstance(detail, str) else ""


def _broker_entries(url: str, label: str | None = None) -> list[dict]:
    """The broker's ``credentials`` array, cached per process for at most 5 s."""
    token = _env(*BROKER_TOKEN_ENV)
    if not token:
        raise CredentialError(
            f"{_env_names(BROKER_URL_ENV)} is set but {_env_names(BROKER_TOKEN_ENV)} is not."
        )
    if urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        raise CredentialError(f"{_env_names(BROKER_URL_ENV)} must be an http(s) URL.")
    key = (url, token)
    cached = _broker_cache.get(key)
    if cached is not None and cached[0] > time.monotonic():
        return list(cached[1])
    _broker_cache.pop(key, None)
    request = urllib.request.Request(
        url, data=b"{}", method="POST", headers={"Content-Type": "application/json"}
    )
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with _BROKER_OPENER.open(request, timeout=BROKER_TIMEOUT_SECONDS) as resp:
            body = resp.read()
    except urllib.error.HTTPError as err:
        try:
            said = _broker_detail(err.read() or b"")
        except (OSError, http.client.HTTPException):
            said = ""
        finally:
            err.close()
        suffix = f" ({said})" if said else ""
        if err.code == 423:
            raise CredentialLocked(_locked_message(
                label, "the user declined or did not unlock Cinna in time" + suffix)) from None
        if err.code in (401, 403):
            raise CredentialError(
                "this agent does not hold its folder in Cinna right now, so its "
                f"credentials are not served (HTTP {err.code}){suffix}."
            ) from None
        raise CredentialError(f"the credential broker answered HTTP {err.code}{suffix}.") from None
    except (urllib.error.URLError, OSError) as err:
        reason = getattr(err, "reason", err)
        if isinstance(reason, ConnectionRefusedError) or isinstance(err, ConnectionRefusedError):
            raise CredentialLocked(_locked_message(label, "Cinna is not running")) from None
        raise CredentialError(f"the credential broker could not be reached ({reason}).") from None
    except http.client.HTTPException as err:
        raise CredentialError(
            f"the credential broker's answer was cut off ({type(err).__name__})."
        ) from None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        data = None
    entries = data.get("credentials") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise CredentialError("the credential broker sent an answer without a credentials array.")
    entries = [e for e in entries if isinstance(e, dict)]
    _broker_cache[key] = (time.monotonic() + BROKER_CACHE_SECONDS, entries)
    return list(entries)


def _remove_scratch_files() -> None:
    me = os.getpid()
    for path, owner in list(_scratch_files.items()):
        if owner != me:
            continue  # written by the parent before a fork
        try:
            path.unlink()
        except OSError:
            pass
        _scratch_files.pop(path, None)
        parents = [path.parent]
        if path.parent in _scratch_id_dirs:
            parents.append(path.parent.parent)  # <pid>/<id>/<filename>
        for directory in parents:
            try:
                directory.rmdir()  # only when empty
            except OSError:
                break
            _scratch_id_dirs.discard(directory)


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# A secret file's name: a basename only (the platform enforces the same rule).
_SAFE_FILENAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _safe_filename(filename: object) -> bool:
    return isinstance(filename, str) and bool(_SAFE_FILENAME.fullmatch(filename)) \
        and filename not in (".", "..")


def _scratch_dir(label: str | None, entry_id: str, what: str) -> Path:
    """``$CINNA_SLOTS_SCRATCH/<pid>/`` (``0700``), made now; the older
    ``$CINNA_CREDENTIALS_SCRATCH`` is the fallback.

    The scratch directory itself is Desktop's: made at unlock, removed at lock.
    When it is gone the agent is locked, so this raises :class:`CredentialLocked`
    rather than make it again. ``what`` names the file for the error text."""
    root = _env(*SCRATCH_ENV)
    if not root:
        raise CredentialError(
            f"{_env_names(SCRATCH_ENV)} is not set, so no {what} can be written for a locked "
            f"agent. Update Cinna Desktop."
        )
    if not _SAFE_ID.match(entry_id) or ".." in entry_id:
        raise CredentialError("the credential broker sent an entry id that is not a safe file name.")
    relocked = _locked_message(label, f"Cinna locked them again before the {what} was written")
    if not Path(root).is_dir():
        raise CredentialLocked(relocked)
    directory = Path(root) / str(os.getpid())
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        # Removed between the check and the mkdir: locked meanwhile.
        raise CredentialLocked(relocked) from None
    os.chmod(directory, 0o700)
    return directory


def _write_scratch(directory: Path, target: Path, data: bytes) -> Path:
    """Write ``data`` to ``target`` (``0600``) atomically; removed again at exit."""
    global _scratch_cleanup_registered
    if not _scratch_cleanup_registered:
        atexit.register(_remove_scratch_files)
        _scratch_cleanup_registered = True
    _scratch_files[target] = os.getpid()
    # mkstemp creates the file 0600 with a unique name, so threads never collide.
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=f".{target.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    os.replace(temp, target)
    return target


def _write_scratch_file(label: str | None, entry_id: str, content: dict) -> Path:
    """Write ``content`` to ``$CINNA_SLOTS_SCRATCH/<pid>/<id>.json``
    (directory ``0700``, file ``0600``), removed again at exit."""
    directory = _scratch_dir(label, entry_id, "key file")
    return _write_scratch(directory, directory / f"{entry_id}.json",
                          json.dumps(content).encode("utf-8"))


def _write_scratch_bytes(label: str | None, entry_id: str, filename: str, data: bytes) -> Path:
    """Write a secret file to ``$CINNA_SLOTS_SCRATCH/<pid>/<id>/<filename>``
    (directories ``0700``, file ``0600``), removed again at exit with its
    directories. Same rules as :func:`_write_scratch_file`."""
    if not _safe_filename(filename):
        raise CredentialError("the credential broker sent a file name that is not a safe file name.")
    pid_dir = _scratch_dir(label, entry_id, "secret file")
    directory = pid_dir / entry_id
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        raise CredentialLocked(_locked_message(
            label, "Cinna locked them again before the secret file was written")) from None
    os.chmod(directory, 0o700)
    _scratch_id_dirs.add(directory)
    return _write_scratch(directory, directory / filename, data)


def _entries(label: str | None = None) -> list[dict]:
    url = _broker_url()
    if url:
        return _broker_entries(url, label)
    paths = []
    injected = _env(*SLOTS_FILE_ENV)
    if injected:
        paths.append(Path(injected))
    paths.append(CLOUD_CREDENTIALS)
    for path in paths:
        data = _read_json(path)
        if isinstance(data, dict):
            data = data.get("credentials")
        if isinstance(data, list):
            return [e for e in data if isinstance(e, dict)]
    return []


def _match(entries: list[dict]) -> dict | None:
    filled = [e for e in entries if not e.get("is_placeholder") and not e.get("unavailable_reason")]
    if not filled:
        return {} if entries else None
    data = filled[0].get("credential_data")
    return dict(data) if isinstance(data, dict) else None


def by_slot(slot: str, credential_type: str | None = None) -> dict | None:
    """Strict service_uri lookup; never falls back to names or types."""
    return _match([e for e in _entries(slot) if e.get("service_uri") == slot
                   and (credential_type is None or e.get("type") == credential_type)])


def require_slot(slot: str, credential_type: str | None = None) -> dict:
    result = by_slot(slot, credential_type)
    if not result:
        hint = _unavailable_hint([e for e in _entries(slot) if e.get("service_uri") == slot
                                  and (credential_type is None or e.get("type") == credential_type)])
        if hint:
            raise CredentialError(f"credential slot {slot!r} is unavailable: {hint}.")
        raise CredentialError(f"credential slot {slot!r} is not configured. Attach a filled credential to this agent.")
    return result


# --- OAuth access tokens (contract 1.35.0) -------------------------------------
#
# The local stand-in for the cloud SDK's ``credentials.access_token``: same
# signature, same min_ttl clamp, same error codes. Cinna Desktop serves the
# refresh at ``$CINNA_SLOTS_REFRESH_URL/{id}/access-token`` with the
# ``$CINNA_SLOTS_BEARER`` bearer (older names ``$CINNA_CREDENTIALS_TOKEN_URL`` and
# ``$CINNA_CREDENTIALS_TOKEN``), the body and answers of the platform's
# ``POST /api/v1/agent/credentials/{id}/access-token``.

TOKEN_URL_ENV = ("CINNA_SLOTS_REFRESH_URL", "CINNA_CREDENTIALS_TOKEN_URL")
TOKEN_REQUEST_TIMEOUT_SECONDS = 20
#: Mirrors the platform's ``OAUTH_ON_DEMAND_MAX_MIN_TTL_SECONDS`` default.
MAX_MIN_TTL_SECONDS = 1800
_IN_PROGRESS_RETRY_DELAY_SECONDS = 1.5

_REFRESH_ERROR_MESSAGES = {
    "credential_not_linked": (
        "credential '{cid}' is not attached to this agent. Fix: attach it in Cinna."
    ),
    "not_refreshable": (
        "credential '{cid}' is not an OAuth credential, so it has no access token to fetch."
    ),
    "pending_authorization": (
        "the account behind credential '{cid}' has not been connected yet. "
        "Fix: ask the user to authorize it in Cinna."
    ),
    "reauthorization_required": (
        "the OAuth provider no longer accepts the authorization for credential '{cid}'. "
        "Fix: ask the user to re-authorize it in Cinna."
    ),
    "provider_error": (
        "the OAuth provider could not issue a new access token for credential '{cid}' "
        "right now. Try again in a minute."
    ),
    "oauth_not_configured": (
        "OAuth is not configured on the platform, so the token for credential '{cid}' "
        "cannot be refreshed. Ask a platform administrator."
    ),
    "oauth_app_disabled": (
        "the OAuth application behind credential '{cid}' is disabled by an "
        "administrator, so no access token can be issued. Tell the user."
    ),
    "refresh_in_progress": (
        "another refresh of credential '{cid}' is in progress. Try again in a few seconds."
    ),
    "unauthorized": (
        "Cinna did not accept this agent's token request for credential '{cid}' "
        "(the agent is not held by a Cinna turn right now)."
    ),
    "unavailable": (
        "no fresh access token for credential '{cid}': Cinna could not be reached "
        "and the delivered token has expired. Run it from Cinna Desktop, or try again shortly."
    ),
}


class CredentialRefreshError(CredentialError):
    """An OAuth access token could not be obtained.

    ``code`` is one of the cloud SDK's codes (``credential_not_linked``,
    ``not_refreshable``, ``reauthorization_required``, ``provider_error``,
    ``refresh_in_progress``, ``oauth_not_configured``, ``oauth_app_disabled``,
    ``unauthorized``, ``unavailable``) or the entry's refusal reason (e.g.
    ``pending_authorization``). ``str(exc)`` is written for a person: relay it.
    A :class:`CredentialError`, so ``except CredentialError`` catches it.
    """

    def __init__(self, code: str, credential_id: str, message: str | None = None):
        super().__init__(code, credential_id)
        self.code = code
        self.credential_id = credential_id
        self._message = message

    def __str__(self) -> str:
        if self._message:
            return f"{self.code}: {self._message}"
        template = _REFRESH_ERROR_MESSAGES.get(
            self.code, "could not get an access token for credential '{cid}' ({code})."
        )
        return f"{self.code}: " + template.format(cid=self.credential_id, code=self.code)


class _TokenEndpointUnavailable(Exception):
    """The token endpoint could not answer; the caller may fall back."""


def _token_entry(credential_id: str) -> dict | None:
    """The entry ``credential_id`` names: its id, its display name (as the cloud
    SDK resolves it), then a declared slot name or service URI (local only)."""
    _broker_cache.clear()  # a token read always takes the broker's current answer
    entries = _entries(credential_id)
    for entry in entries:
        if str(entry.get("id")) == credential_id or entry.get("name") == credential_id:
            return entry
    for candidates in _candidate_groups(credential_id):
        if candidates:
            usable = [e for e in candidates if not e.get("is_placeholder")
                      and not e.get("unavailable_reason")]
            return (usable or candidates)[0]
    return None


def _fetch_access_token(credential_id: str, min_ttl: int, known_expires_at: int | None) -> str:
    """POST to Cinna Desktop's token endpoint (environment read now)."""
    base_url = _env(*TOKEN_URL_ENV)
    bearer = _env(*BROKER_TOKEN_ENV)
    if not (base_url and bearer):
        raise _TokenEndpointUnavailable("no token endpoint")
    if urllib.parse.urlsplit(base_url).scheme.lower() not in ("http", "https"):
        raise _TokenEndpointUnavailable(f"{_env_names(TOKEN_URL_ENV)} is not an http(s) URL")
    url = f"{base_url.rstrip('/')}/{urllib.parse.quote(credential_id, safe='')}/access-token"
    request = urllib.request.Request(
        url,
        data=json.dumps({"min_ttl": min_ttl, "known_expires_at": known_expires_at}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    request.add_unredirected_header("Authorization", f"Bearer {bearer}")
    try:
        with _BROKER_OPENER.open(request, timeout=TOKEN_REQUEST_TIMEOUT_SECONDS) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            raw = err.read() or b""
        except (OSError, http.client.HTTPException):
            raw = b""
        finally:
            err.close()
        if err.code == 423:
            raise CredentialLocked(_locked_message(
                credential_id, "the user declined or did not unlock Cinna in time")) from None
        if err.code in (401, 403):
            raise CredentialRefreshError("unauthorized", credential_id) from None
        try:
            detail = json.loads(raw.decode("utf-8")).get("detail")
        except (AttributeError, UnicodeDecodeError, ValueError):
            detail = None
        code = detail.get("code") if isinstance(detail, dict) else None
        if not isinstance(code, str) or not code:
            raise _TokenEndpointUnavailable(f"HTTP {err.code}") from None
        message = detail.get("message") if code == "provider_error" else None
        raise CredentialRefreshError(
            code, credential_id, message if isinstance(message, str) else None) from None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as err:
        raise _TokenEndpointUnavailable(type(err).__name__) from None
    token = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token:
        raise _TokenEndpointUnavailable("the answer had no access token")
    return token


def access_token(credential_id: str, *, min_ttl: int = 300) -> str:
    """Return an OAuth access token (Google or ``oauth2_app``) valid for at least
    ``min_ttl`` seconds (clamped to 0..1800), as the cloud SDK's
    ``credentials.access_token`` does.

    ``credential_id`` is the credential's id or display name, as in the cloud;
    locally a declared slot name or service URI works too. Uses the delivered
    token when it has more than ``min_ttl`` left (no network); otherwise asks
    Cinna Desktop (``CINNA_SLOTS_REFRESH_URL``, older
    ``CINNA_CREDENTIALS_TOKEN_URL``). When Cinna cannot be asked
    or reached, the delivered token is returned while it has not expired.
    Call it again right before a long batch instead of holding one token. Never
    logs the token. Raises :class:`CredentialRefreshError` (relay ``str(exc)``)
    and, with Credentials Lock on, :class:`CredentialLocked`.
    """
    cid = str(credential_id)
    min_ttl = max(0, min(int(min_ttl), MAX_MIN_TTL_SECONDS))
    entry = _token_entry(cid)
    if entry is None:
        raise CredentialRefreshError("credential_not_linked", cid)
    data = entry.get("credential_data")
    data = data if isinstance(data, dict) else {}
    local_token = data.get("access_token")
    expires_at = data.get("expires_at")
    remaining = expires_at - time.time() if isinstance(expires_at, (int, float)) else None
    if local_token and remaining is not None and remaining > min_ttl:
        return local_token

    real_id = str(entry.get("id") or cid)
    known_expires_at = int(expires_at) if isinstance(expires_at, (int, float)) else None
    try:
        try:
            token = _fetch_access_token(real_id, min_ttl, known_expires_at)
        except CredentialRefreshError as err:
            if err.code != "refresh_in_progress":
                raise
            time.sleep(_IN_PROGRESS_RETRY_DELAY_SECONDS)  # one short retry
            token = _fetch_access_token(real_id, min_ttl, known_expires_at)
        _broker_cache.clear()  # never shadow a renewed token with an older answer
        return token
    except _TokenEndpointUnavailable:
        if local_token and remaining is not None and remaining > 0:
            return local_token
        reason = entry.get("unavailable_reason")
        if isinstance(reason, str) and reason:
            raise CredentialRefreshError(reason, real_id) from None
        raise CredentialRefreshError("unavailable", real_id) from None


def _candidate_groups(name: str) -> tuple[list[dict], ...]:
    entries = _entries(name)
    slot = _slot(name)
    if slot:
        # A declared name identifies a service, not every token of its type.
        candidates = [e for e in entries if e.get("type") == slot.get("type")]
        explicit = slot.get("service_uri")
        return ([e for e in candidates if e.get("service_uri") == explicit],) if explicit else (
            [e for e in candidates if e.get("name") == slot.get("name")],
            [e for e in candidates if e.get("service_uri") == slot.get("name")],
        )
    # Keep explicit type lookups compatible for callers without manifest slots.
    return ([e for e in entries if e.get("name") == name],
            [e for e in entries if e.get("service_uri") == name],
            [e for e in entries if e.get("type") == name])


def unavailable_reason(name: str) -> str | None:
    """Why an attached credential for ``name`` was not delivered, or None."""
    for candidates in _candidate_groups(name):
        if candidates:
            return _unavailable_hint(candidates)
    return None


def _cloud_payload(name: str) -> dict[str, Any] | None:
    for candidates in _candidate_groups(name):
        result = _match(candidates)
        if result is not None:
            return result
    if _broker_url():
        return None  # a locked agent keeps no credential files
    data = _read_json(AGENT_ROOT / "credentials.json")
    if isinstance(data, dict) and isinstance(data.get(name), dict):
        return data[name]
    return None


def agent_root() -> Path:
    return AGENT_ROOT


def _coerce(field: str, raw: str) -> Any:
    if field.startswith("param_"):
        # Applies to every type (a ``param_port`` stays text too); harmless.
        return raw  # an api_token parameter (<P>PARAM_<KEY>) is always text
    if field == "port" or field.endswith("_port"):
        try:
            return int(raw.strip())
        except ValueError:
            return raw
    if field.startswith(("is_", "use_")):
        if raw.strip().lower() in ("true", "yes", "1", "on"):
            return True
        if raw.strip().lower() in ("false", "no", "0", "off"):
            return False
    return raw


def _local_payload(name: str) -> dict[str, Any] | None:
    prefix = _env_prefix(name)
    merged: dict[str, str] = {**_parse_env_file(LOCAL_ENV), **os.environ}
    payload = {
        key[len(prefix):].lower(): _coerce(key[len(prefix):].lower(), value)
        for key, value in merged.items()
        if key.startswith(prefix) and value != ""
    }
    return payload or None


# --------------------------------------------------------------------------- #
# api_token: one derived payload, whichever runtime delivered the slot          #
# --------------------------------------------------------------------------- #

_API_TOKEN_TYPE = "api_token"
_DEFAULT_TOKEN_TEMPLATE = "Authorization: Bearer {TOKEN}"
_TOKEN_SCHEMES = ("bearer", "custom", "basic", "query")
_PARAM_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
# One pass over both placeholder kinds, so a substituted value is never
# re-scanned for placeholders.
_PLACEHOLDER = re.compile(r"\{TOKEN\}|\{param\.([a-z][a-z0-9_]{0,39})\}")
# Keys only a delivered (already derived) payload carries.
_DELIVERED_KEYS = ("auth_scheme", "http_header_name", "http_query_name")


def _slot_type(name: str) -> str | None:
    """The declared slot's type, or ``name`` itself for a lookup by type."""
    slot = _slot(name)
    declared = slot.get("type") if slot else name
    return declared if isinstance(declared, str) else None


def _render(template: str, token: str, params: dict[str, str]) -> str:
    """Replace ``{TOKEN}`` and ``{param.<key>}``; an absent param renders as ``""``."""

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        return token if key is None else params.get(key, "")

    return _PLACEHOLDER.sub(substitute, template)


def _split_header(rendered: str) -> tuple[str, str]:
    """``"Name: value"`` split at the first colon; no colon is an Authorization value."""
    if ":" in rendered:
        header, value = rendered.split(":", 1)
        return header.strip(), value.strip()
    return "Authorization", rendered


def _derive_api_token(data: dict[str, Any]) -> dict[str, Any]:
    """The delivered payload for raw ``api_token`` data, exactly as the platform
    derives it (``derive`` in core's ``api_token_auth``).

    No ``api_token_type`` is ``bearer``; an unknown one, an empty one included,
    is ``custom``. ``custom`` renders ``api_token_template`` (default
    ``Authorization: Bearer {TOKEN}``) and splits it at the first colon;
    ``basic`` is ``Authorization: Basic base64(username:token)`` with
    ``basic_username`` rendered; ``query`` has no header, only the query pair.
    ``params`` is a list of ``{key, value, secret}``.
    """
    scheme = data.get("api_token_type", "bearer")
    scheme = scheme if scheme in _TOKEN_SCHEMES else "custom"
    token = "" if data.get("api_token") is None else str(data.get("api_token"))
    params: dict[str, str] = {}
    secret_keys: list[str] = []
    raw = data.get("params")
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        key = item["key"]
        params[key] = "" if item.get("value") is None else str(item.get("value"))
        if item.get("secret") is True and key not in secret_keys:
            secret_keys.append(key)

    header: str | None = None
    value: str | None = None
    query: str | None = None
    query_value: str | None = None
    if scheme == "bearer":
        header, value = "Authorization", f"Bearer {token}"
    elif scheme == "custom":
        template = data.get("api_token_template", _DEFAULT_TOKEN_TEMPLATE)
        template = _DEFAULT_TOKEN_TEMPLATE if template is None else str(template)
        header, value = _split_header(_render(template, token, params))
    elif scheme == "basic":
        username = _render(str(data.get("basic_username") or ""), token, params)
        encoded = base64.b64encode(f"{username}:{token}".encode()).decode("ascii")
        header, value = "Authorization", f"Basic {encoded}"
    else:
        query, query_value = data.get("query_param_name") or None, token
    return {
        "http_header_name": header,
        "http_header_value": value,
        "http_query_name": query,
        "http_query_value": query_value,
        "auth_scheme": scheme,
        "params": params,
        "secret_param_keys": secret_keys,
    }


def _declared_secret_keys(name: str) -> set[str]:
    """Keys the slot's ``declared_fields`` mark ``secret`` in cinna-agent.json."""
    declared = _slot(name).get("declared_fields")
    return {
        field["key"]
        for field in (declared if isinstance(declared, list) else [])
        if isinstance(field, dict) and isinstance(field.get("key"), str) and field.get("secret") is True
    }


def _with_api_token_auth(payload: dict[str, Any], secret_keys: set[str] | frozenset[str] = frozenset()) -> dict[str, Any]:
    """Derive a raw ``api_token`` payload (the ``.env`` shape) into the delivered one.

    A payload that carries ``auth_scheme``, ``http_header_name`` or
    ``http_query_name`` was delivered (cloud, attached) and is returned
    unchanged. Otherwise each ``param_<key>`` field (``<P>PARAM_<KEY>`` in
    ``.env``) moves into ``params``, secret when ``secret_keys`` names it, and
    the header or query pair is added when there is a token.
    """
    if any(key in payload for key in _DELIVERED_KEYS):
        return payload
    raw: dict[str, Any] = {}
    listed = payload.get("params")
    params = [dict(item) for item in listed if isinstance(item, dict)] if isinstance(listed, list) else []
    for key, value in payload.items():
        param_key = key[len("param_"):] if key.startswith("param_") else None
        if param_key and _PARAM_KEY.match(param_key):
            params.append({"key": param_key, "value": str(value), "secret": param_key in secret_keys})
        elif key != "params":
            raw[key] = value
    derived = _derive_api_token({**raw, "params": params})
    if raw.get("api_token") in (None, ""):
        for key in ("http_header_name", "http_header_value", "http_query_name", "http_query_value"):
            del derived[key]
    return {**raw, **derived}


def _uses_query_auth(cfg: dict[str, Any]) -> bool:
    scheme = cfg.get("auth_scheme")
    if scheme is not None:
        return scheme == "query"
    return bool(cfg.get("http_query_name")) and not cfg.get("http_header_name")


def _no_token_error(name: str, cfg: dict[str, Any]) -> CredentialError:
    declared = _slot_type(name)
    if _slot(name) and declared != _API_TOKEN_TYPE:
        return CredentialError(
            f"credential {name!r} is of type {declared!r}, not {_API_TOKEN_TYPE!r}."
        )
    if cfg.get("http_header_name") or cfg.get("http_query_name"):
        # A delivered pair (cloud or attached) with no value: .env is not
        # where this one is fixed.
        return CredentialError(
            f"credential {name!r} has no token value. Fill in the attached credential."
        )
    return CredentialError(
        f"credential {name!r} has no token. "
        f"Set {_env_prefix(name)}API_TOKEN in credentials/.env."
    )


def api_token_auth(name: str) -> dict[str, dict[str, str]]:
    """``{"headers": {name: value} | {}, "query": {name: value} | {}}`` for an
    ``api_token`` slot of any scheme, ready to send: bearer, custom and basic
    fill ``headers``, query fills ``query``.

    Raises :class:`CredentialError` when the slot is not configured or has no
    token. The message names the slot and never contains a value.
    """
    cfg = require_credential(name)
    header, value = cfg.get("http_header_name"), cfg.get("http_header_value")
    query, query_value = cfg.get("http_query_name"), cfg.get("http_query_value")
    if header and value:
        return {"headers": {str(header): str(value)}, "query": {}}
    if query and query_value:
        return {"headers": {}, "query": {str(query): str(query_value)}}
    raise _no_token_error(name, cfg)


def api_token_headers(name: str) -> dict[str, str]:
    """``{header name: header value}`` for an ``api_token`` slot, ready to send.

    Raises :class:`CredentialError` when the slot is not configured, has no
    token, or uses query auth (then use :func:`api_token_auth`); never returns
    an empty dict. The message names the slot and never contains a value.
    """
    cfg = require_credential(name)
    if _uses_query_auth(cfg):
        raise CredentialError(f"credential '{name}' uses query auth; use api_token_auth()")
    header = cfg.get("http_header_name")
    value = cfg.get("http_header_value")
    if not header or not value:
        raise _no_token_error(name, cfg)
    return {str(header): str(value)}


def credential_param(name: str, key: str, required: bool = True) -> str | None:
    """One extra parameter of a credential slot (``params[key]``), as a string.

    A missing or empty key raises :class:`CredentialError` when ``required``
    (the message names the slot and the key, never a value; from
    ``credentials/.env`` it also names the variable) and returns None otherwise.
    """
    payload, from_env = _resolve(name)
    if not payload:
        if required:
            raise _not_configured_error(name)
        return None
    params = payload.get("params")
    value = params.get(key) if isinstance(params, dict) else None
    if value is None or value == "":
        if not required:
            return None
        message = f"credential '{name}' has no parameter '{key}'. Add it under Advanced parameters."
        if from_env:
            message += f" In credentials/.env set {_env_prefix(name)}PARAM_{key.upper()}."
        raise CredentialError(message)
    return str(value)


def _resolve(name: str) -> tuple[dict[str, Any] | None, bool]:
    """``(payload, from_env)``: the slot's payload and whether credentials/.env
    or the environment supplied it (rather than a delivered entry)."""
    payload = _cloud_payload(name)
    from_env = payload is None
    if from_env:
        payload = _local_payload(name)
    if payload and _slot_type(name) == _API_TOKEN_TYPE:
        payload = _with_api_token_auth(payload, _declared_secret_keys(name))
    return payload, from_env


def _not_configured_error(name: str) -> CredentialError:
    hint = unavailable_reason(name)
    if hint:
        return CredentialError(f"credential {name!r} is unavailable: {hint}.")
    return CredentialError(
        f"credential {name!r} is not configured. "
        f"Set {_env_prefix(name)}<FIELD> in credentials/.env "
        f"(see credentials/README.md)."
    )


def get_credential(
    name: str,
    field: str | None = None,
    *,
    default: Any = None,
    required: bool = False,
) -> Any:
    """Return one field of a credential slot, or the whole slot as a dict.

    Raises :class:`CredentialError` when the slot (or the field) is missing and
    ``required`` is true; otherwise returns ``default``. When the credentials come
    from Cinna Desktop's broker (``CINNA_SLOTS_BROKER_URL``, older
    ``CINNA_CREDENTIALS_URL``), a locked read
    (:class:`CredentialLocked`) or a broker error raises even with
    ``required=False``: a default is never a stand-in for a declined credential.
    """
    payload, _ = _resolve(name)
    if not payload:
        if required:
            raise _not_configured_error(name)
        return default
    if field is None:
        return payload
    value = payload.get(field)
    if value in (None, ""):
        if required:
            raise CredentialError(
                f"credential {name!r} has no {field!r}. "
                f"Set {_env_prefix(name)}{field.upper()} in credentials/.env."
            )
        return default
    return value


def require_credential(name: str, field: str | None = None) -> Any:
    return get_credential(name, field, required=True)


def list_credential_slots() -> list[dict]:
    return _slots()


MissingCredentialError = CredentialError


def service_account_file_path(name: str) -> str:
    """A path to the service-account key file of slot ``name``.

    Unlocked, that is the file the host wrote under ``credentials/``. Locked
    (``CINNA_SLOTS_BROKER_URL`` set), the broker's inline key is written now to
    ``$CINNA_SLOTS_SCRATCH/<pid>/<id>.json`` and removed at exit; without
    ``CINNA_SLOTS_SCRATCH`` this raises rather than write anywhere else. The
    older ``CINNA_CREDENTIALS_URL`` / ``CINNA_CREDENTIALS_SCRATCH`` still work.
    Prefer a library call that takes the key as a dict when one exists.
    """
    entry = None
    for candidates in _candidate_groups(name):
        usable = [e for e in candidates
                  if not e.get("is_placeholder") and not e.get("unavailable_reason")]
        if usable:
            entry = usable[0]
            break
        if candidates:
            hint = _unavailable_hint(candidates)
            if hint:
                raise CredentialError(f"credential {name!r} is unavailable: {hint}.")
            break
    if entry is None:
        raise CredentialError(f"credential {name!r} is not configured. Attach a filled credential to this agent.")
    if _broker_url():
        content = entry.get("service_account_file")
        if not isinstance(content, dict):
            raise CredentialError(f"credential {name!r} has no service account key file.")
        return str(_write_scratch_file(name, str(entry.get("id") or ""), content))
    data = entry.get("credential_data")
    relative = data.get("file_path") if isinstance(data, dict) else None
    if not isinstance(relative, str) or not relative:
        raise CredentialError(f"credential {name!r} has no service account key file.")
    path = (AGENT_ROOT / relative).resolve()
    if not path.is_file():
        raise CredentialError(f"credential {name!r}: its key file {relative!r} is missing.")
    return str(path)


_FILE_TYPE = "file"


def _entry_filename(entry: dict) -> str | None:
    data = entry.get("credential_data")
    filename = data.get("filename") if isinstance(data, dict) else None
    if not isinstance(filename, str):
        inline = entry.get("secret_file")
        filename = inline.get("filename") if isinstance(inline, dict) else None
    return filename if isinstance(filename, str) and filename else None


def _file_candidate_groups(name: str) -> list[list[dict]]:
    """Slot, then credential id, then the file's original name; ``file`` entries only.

    Only the delivered entries (``credentials.json`` or the broker) are
    candidates: the agent's own loose files in ``credentials/`` are never read."""
    groups = [[e for e in group if e.get("type") == _FILE_TYPE] for group in _candidate_groups(name)]
    entries = [e for e in _entries(name) if e.get("type") == _FILE_TYPE]
    slot = _slot(name)
    slot_filename = slot.get("filename") if slot.get("type") == _FILE_TYPE else None
    if isinstance(slot_filename, str) and slot_filename:
        groups.append([e for e in entries if _entry_filename(e) == slot_filename])
    groups.append([e for e in entries if e.get("id") == name])
    groups.append([e for e in entries if _entry_filename(e) == name])
    return groups


def _file_entry(name: str) -> dict:
    """The one usable ``file`` entry ``name`` resolves to; raises otherwise."""
    for candidates in _file_candidate_groups(name):
        if not candidates:
            continue
        usable = [e for e in candidates
                  if not e.get("is_placeholder") and not e.get("unavailable_reason")]
        if len(usable) > 1:
            ids = ", ".join(repr(str(e.get("id") or "?")) for e in usable)
            raise CredentialError(
                f"credential {name!r} matches several secret files ({ids}). "
                f"Ask for it by credential id."
            )
        if usable:
            return usable[0]
        hint = _unavailable_hint(candidates)
        if hint:
            raise CredentialError(f"credential {name!r} is unavailable: {hint}.")
        break
    raise CredentialError(f"credential {name!r} is not configured. Attach a filled credential to this agent.")


def _inline_file(name: str, entry: dict) -> tuple[str, bytes]:
    """The broker's inline ``secret_file``: its name and decoded bytes."""
    inline = entry.get("secret_file")
    filename = inline.get("filename") if isinstance(inline, dict) else None
    content = inline.get("content_base64") if isinstance(inline, dict) else None
    if not isinstance(filename, str) or not isinstance(content, str):
        raise CredentialError(f"credential {name!r} has no secret file.")
    try:
        return filename, base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError):
        raise CredentialError(f"credential {name!r}: the credential broker sent a secret file that is not valid base64.") from None


def _disk_file(name: str, entry: dict) -> Path:
    """The delivered file, which must stay under ``credentials/``."""
    data = entry.get("credential_data")
    relative = data.get("file_path") if isinstance(data, dict) else None
    if not isinstance(relative, str) or not relative:
        raise CredentialError(f"credential {name!r} has no secret file.")
    path = (AGENT_ROOT / relative).resolve()
    if not path.is_relative_to((AGENT_ROOT / "credentials").resolve()):
        raise CredentialError(f"credential {name!r}: its file {relative!r} is outside credentials/.")
    if not path.is_file():
        raise CredentialError(f"credential {name!r}: its file {relative!r} is missing.")
    return path


def credential_file_path(name: str) -> str:
    """A path to the secret file of a ``file`` credential.

    ``name`` is a slot name, a credential id, or the file's original name, in
    that order of precedence; two matches at the same step raise rather than
    guess. Unlocked, the path is the file the host wrote under ``credentials/``.
    Locked (``CINNA_SLOTS_BROKER_URL`` set), the broker's inline file is written
    now to ``$CINNA_SLOTS_SCRATCH/<pid>/<id>/<filename>`` and removed at
    exit; without ``CINNA_SLOTS_SCRATCH`` this raises rather than write
    anywhere else. The older ``CINNA_CREDENTIALS_URL`` /
    ``CINNA_CREDENTIALS_SCRATCH`` still work. Prefer
    :func:`credential_file_bytes` when the library takes bytes.
    """
    entry = _file_entry(name)
    if _broker_url():
        filename, data = _inline_file(name, entry)
        return str(_write_scratch_bytes(name, str(entry.get("id") or ""), filename, data))
    return str(_disk_file(name, entry))


def credential_file_bytes(name: str) -> bytes:
    """The bytes of a ``file`` credential's secret file; never writes a file.

    Resolves ``name`` like :func:`credential_file_path`."""
    entry = _file_entry(name)
    if _broker_url():
        return _inline_file(name, entry)[1]
    path = _disk_file(name, entry)
    try:
        return path.read_bytes()
    except OSError:
        raise CredentialError(f"credential {name!r}: its file could not be read.") from None


def has_credential(name: str, field: str | None = None) -> bool:
    """True when the slot (or that field of it) has a value. Reads no value out.

    Like :func:`get_credential`, raises :class:`CredentialLocked` or another
    :class:`CredentialError` when Cinna Desktop's broker refuses or fails."""
    return get_credential(name, field, required=False) not in (None, "", {})


# --------------------------------------------------------------------------- #
# agent_api: call another agent's REST API with an issued key                  #
# --------------------------------------------------------------------------- #

_AGENT_API_TYPE = "agent_api"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int | None] | None:
    """``(scheme, host, effective port)``, lowercased; None when unparseable."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    scheme = parts.scheme.lower()
    return scheme, parts.hostname.lower(), port if port is not None else _DEFAULT_PORTS.get(scheme)


def _agent_api_entry(slot: str) -> dict:
    """The delivered ``agent_api`` entry for ``slot`` (resolved like
    :func:`get_credential`), or :class:`CredentialError`."""
    for candidates in _candidate_groups(slot):
        if not candidates:
            continue
        usable = [e for e in candidates
                  if not e.get("is_placeholder") and not e.get("unavailable_reason")]
        if not usable:
            hint = _unavailable_hint(candidates)
            if hint:
                raise CredentialError(f"credential slot {slot!r} is unavailable: {hint}.")
            break
        entry = usable[0]
        if entry.get("type") != _AGENT_API_TYPE:
            raise CredentialError(
                f"credential slot {slot!r} is of type {entry.get('type')!r}, "
                f"not {_AGENT_API_TYPE!r}."
            )
        data = entry.get("credential_data")
        if not isinstance(data, dict) or not data.get("base_url") or not data.get("token"):
            break
        return entry
    raise CredentialError(
        f"credential slot {slot!r} is not configured. Attach an issued agent API "
        f"key with this slot to the agent."
    )


class AgentApiResponse:
    """A small response: ``.status``, ``.headers``, ``.text``, ``.json()``,
    ``.ok``, ``raise_for_status()``."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes, url: str):
        self.status = status
        self.headers = headers
        self.url = url
        self._body = body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 400

    def json(self) -> Any:
        return json.loads(self._body.decode("utf-8")) if self._body else None

    def raise_for_status(self) -> None:
        if not self.ok:
            raise CredentialError(
                f"agent API call to {self.url} failed with HTTP {self.status}: "
                f"{self.text[:300]}"
            )


class _OriginPinnedRedirects(urllib.request.HTTPRedirectHandler):
    """Re-attach ``Authorization`` on a same-origin redirect hop, strip it on any
    other (a different scheme, host or port, so https->http too)."""

    def __init__(self, origin: tuple[str, str, int | None] | None, authorization: str):
        super().__init__()
        self._origin = origin
        self._authorization = authorization

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        for name in [n for n in new.headers if n.lower() == "authorization"]:
            del new.headers[name]
        if self._origin is not None and _origin(new.full_url) == self._origin:
            new.add_unredirected_header("Authorization", self._authorization)
        return new


class AgentApiClient:
    """Stdlib client for one ``agent_api`` slot.

    Relative paths join ``base_url``. The token is re-read from the credential
    files on every request, so a rotated key is picked up without a restart.
    ``Authorization`` is sent only to ``base_url``'s exact origin, on every
    redirect hop too.
    """

    def __init__(self, slot: str):
        self.slot = slot
        data = _agent_api_entry(slot)["credential_data"]
        self.base_url = str(data["base_url"]).rstrip("/")
        self.spec_url = data.get("spec_url") or f"{self.base_url}/openapi.json"
        self._origin = _origin(self.base_url)

    def _url(self, path: str, params: dict | None) -> str:
        if path.lower().startswith(("http://", "https://")):
            url = path
        else:
            url = f"{self.base_url}/{path.lstrip('/')}" if path else self.base_url
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        return url

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: Any = None,  # noqa: A002 - mirrors requests
        data: bytes | str | dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
    ) -> AgentApiResponse:
        cred = _agent_api_entry(self.slot)["credential_data"]
        if _origin(str(cred["base_url"])) != self._origin:
            # The slot now points at another producer origin: never send its
            # token to the origin this client was built for.
            raise CredentialError(
                f"credential slot {self.slot!r} now points at a different API "
                f"origin; create a new agent_api_session."
            )
        authorization = f"Bearer {cred['token']}"
        url = self._url(path, params)
        body: bytes | None = None
        send_headers = {k: v for k, v in (headers or {}).items()
                        if k.lower() != "authorization"}
        if json is not None:
            body = _json_dumps(json).encode("utf-8")
            send_headers.setdefault("Content-Type", "application/json")
        elif isinstance(data, dict):
            body = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
            send_headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        elif data is not None:
            body = data
        req = urllib.request.Request(url, data=body, method=method.upper(), headers=send_headers)
        if self._origin is not None and _origin(url) == self._origin:
            # Unredirected: urllib never copies it to a redirect hop by itself.
            req.add_unredirected_header("Authorization", authorization)
        opener = urllib.request.build_opener(_OriginPinnedRedirects(self._origin, authorization))
        try:
            with opener.open(req, timeout=timeout) as resp:
                return AgentApiResponse(resp.status, dict(resp.headers.items()), resp.read(), resp.geturl())
        except urllib.error.HTTPError as err:
            return AgentApiResponse(err.code, dict(err.headers.items()) if err.headers else {},
                                    err.read() or b"", err.geturl() or url)

    def get(self, path: str, **kwargs: Any) -> AgentApiResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> AgentApiResponse:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> AgentApiResponse:
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> AgentApiResponse:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> AgentApiResponse:
        return self.request("DELETE", path, **kwargs)

    def get_json(self, path: str, **kwargs: Any) -> Any:
        resp = self.get(path, **kwargs)
        resp.raise_for_status()
        return resp.json()

    def post_json(self, path: str, payload: Any = None, **kwargs: Any) -> Any:
        resp = self.post(path, json=payload, **kwargs)
        resp.raise_for_status()
        return resp.json()


_json_dumps = json.dumps


def _requests_session(slot: str) -> Any:
    """An origin-pinned ``requests.Session`` (token fixed at creation)."""
    try:
        import requests
    except ImportError:
        raise CredentialError(
            "agent_api_session(..., requests=True) needs the 'requests' package; "
            "install it or use the default client."
        ) from None
    entry = _agent_api_entry(slot)
    data = entry["credential_data"]
    base_url = str(data["base_url"]).rstrip("/")
    origin = _origin(base_url)
    authorization = f"Bearer {data['token']}"

    class _PinnedSession(requests.Session):
        def request(self, method, url, *args, **kwargs):  # type: ignore[override]
            target = str(url)
            if not target.lower().startswith(("http://", "https://")):
                target = f"{base_url}/{target.lstrip('/')}"
            headers = dict(kwargs.pop("headers", None) or {})
            headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
            headers["Authorization"] = authorization if _origin(target) == origin else None
            return super().request(method, target, *args, headers=headers, **kwargs)

        def rebuild_auth(self, prepared_request, response):  # type: ignore[override]
            prepared_request.headers.pop("Authorization", None)
            if origin is not None and _origin(str(prepared_request.url)) == origin:
                prepared_request.headers["Authorization"] = authorization

    session = _PinnedSession()
    session.base_url = base_url  # type: ignore[attr-defined]
    session.spec_url = data.get("spec_url") or f"{base_url}/openapi.json"  # type: ignore[attr-defined]
    return session


def agent_api_session(slot: str, *, requests: bool = False) -> Any:
    """A client for the ``agent_api`` credential in ``slot`` (an issued key).

    Default: a stdlib :class:`AgentApiClient`. ``requests=True``: an
    origin-pinned ``requests.Session`` (token fixed at creation). Raises
    :class:`CredentialError` when the slot is missing, of another type, or
    unavailable (``key_revoked`` / ``key_expired`` / ``key_paused``).
    """
    if requests:
        return _requests_session(slot)
    return AgentApiClient(slot)


def main() -> int:
    """Report which declared slots are configured. Prints names, never values."""
    slots = _slots()
    if not slots:
        print("No credential slots declared in cinna-agent.json.")
        return 0
    try:
        for slot in slots:
            name = str(slot.get("name", ""))
            configured = has_credential(name)
            hint = None if configured else unavailable_reason(name)
            state = "configured" if configured else (f"unavailable: {hint}" if hint else "missing")
            print(f"{name}: {state}")
    except CredentialError as err:
        # Locked or a broker failure. One answer covers every slot: asking again
        # per slot would prompt the user again.
        print(str(err))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
