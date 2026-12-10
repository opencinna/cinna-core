"""Service URI normalisation and match-URI validation (pure functions).

Lives in ``app.core`` so models can import it without touching the service
layer. The match rule itself stays in
``app.services.credentials.oauth_app_match``, which re-exports these names.
"""

import ipaddress
import re
from collections.abc import Iterable
from urllib.parse import urlsplit

MATCH_URIS_MAX_ENTRIES = 20
MATCH_URI_MAX_LENGTH = 2048
DEFAULT_PORTS = frozenset({80, 443})

# An OAuth application's default Service URI: a reverse-domain id such as
# ``com.showheroes.do``. Stored lowercase.
DEFAULT_SERVICE_URI_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
DEFAULT_SERVICE_URI_MAX_LENGTH = 255
_HOST_LABEL_RE = re.compile(r"^[a-z0-9-]+$")
_NON_ROUTABLE_SUFFIXES = (".local", ".internal", ".localhost")
_SLUG_SEPARATOR_RE = re.compile(r"[^a-z0-9-]+")
_SLUG_MAX_LENGTH = 40


def normalize_service_uri(value: str) -> str | None:
    """``host[:port]/path`` for a URI or bare host, or None when it has no host."""
    value = value.strip()
    if not value:
        return None
    if "://" not in value:
        value = f"//{value}"
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname
    if not host:
        return None
    if ":" in host:  # IPv6 literal; urlsplit strips the brackets.
        host = f"[{host}]"
    if port is not None and port not in DEFAULT_PORTS:
        host = f"{host}:{port}"
    return host + parsed.path.rstrip("/")


def dedupe_match_uris(values: Iterable[str | None]) -> list[str]:
    """Trimmed, non-empty values, deduplicated on their normalised form.

    The first spelling of each normalised URI is kept. Values that do not
    normalise are dropped.
    """
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        value = value.strip()
        normalized = normalize_service_uri(value) if value else None
        if normalized is None or normalized in seen:
            continue
        seen.add(normalized)
        result.append(value)
    return result


def validate_match_uris(values: list[str] | None) -> list[str] | None:
    """Model-level check: at most 20 entries, each ≤ 2048 chars and normalisable.

    Returns the trimmed originals, deduplicated on the normalised form.
    ``None`` passes through (meaning "not set").
    """
    if values is None:
        return None
    if len(values) > MATCH_URIS_MAX_ENTRIES:
        raise ValueError(f"at most {MATCH_URIS_MAX_ENTRIES} entries")
    for value in values:
        if len(value) > MATCH_URI_MAX_LENGTH:
            raise ValueError(
                f"each entry must be at most {MATCH_URI_MAX_LENGTH} characters"
            )
        if normalize_service_uri(value) is None:
            raise ValueError(f"'{value.strip()}' is not a URL or host")
    return dedupe_match_uris(values)


def validate_default_service_uri(value: str) -> str:
    """Strip and lowercase; require a reverse-domain id of at most 255 chars."""
    value = value.strip().lower()
    if len(value) > DEFAULT_SERVICE_URI_MAX_LENGTH or not DEFAULT_SERVICE_URI_RE.match(
        value
    ):
        raise ValueError("must be a reverse-domain id such as com.example.api")
    return value


def usable_host(uri: str) -> str | None:
    """The lowercased host of a URL or bare host, when it names a public service.

    None for an IP literal, a single-label host (``localhost``), a host ending
    in ``.local``, ``.internal`` or ``.localhost``, or one with a label outside
    ``[a-z0-9-]``.
    """
    value = uri.strip()
    if not value:
        return None
    if "://" not in value:
        value = f"//{value}"
    try:
        host = urlsplit(value).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower()
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    labels = host.split(".")
    if len(labels) < 2 or host.endswith(_NON_ROUTABLE_SUFFIXES):
        return None
    if not all(_HOST_LABEL_RE.match(label) for label in labels):
        return None
    return host


def _slug(name: str) -> str:
    slug = _SLUG_SEPARATOR_RE.sub("-", name.lower()).strip("-")
    slug = slug[:_SLUG_MAX_LENGTH].strip("-")
    return slug or "app"


def derive_default_service_uri(
    issuer: str | None,
    api_base_url: str | None,
    match_uris: Iterable[str] | None,
    name: str,
) -> str:
    """Reverse the first usable host of issuer, api_base_url, then match_uris.

    ``https://do.showheroes.com`` → ``com.showheroes.do``. With no usable host
    the result is ``local.<slug(name)>``.
    """
    candidates = [issuer, api_base_url, *(match_uris or [])]
    for candidate in candidates:
        if not candidate:
            continue
        host = usable_host(candidate)
        if host is not None:
            return ".".join(reversed(host.split(".")))
    return f"local.{_slug(name)}"


def with_clash_suffix(base: str, taken: set[str]) -> str:
    """``base`` when free, else ``base-2``, ``base-3``, … (first free one)."""
    if base not in taken:
        return base
    counter = 2
    while f"{base}-{counter}" in taken:
        counter += 1
    return f"{base}-{counter}"
