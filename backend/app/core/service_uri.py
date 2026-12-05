"""Service URI normalisation and match-URI validation (pure functions).

Lives in ``app.core`` so models can import it without touching the service
layer. The match rule itself stays in
``app.services.credentials.oauth_app_match``, which re-exports these names.
"""

from collections.abc import Iterable
from urllib.parse import urlsplit

MATCH_URIS_MAX_ENTRIES = 20
MATCH_URI_MAX_LENGTH = 2048
DEFAULT_PORTS = frozenset({80, 443})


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
