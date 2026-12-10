"""The OAuth app match rule: which OAuth application serves a Service URI.

An ``oauth2_app`` credential slot names a Service URI (e.g. the app's default
Service URI ``com.example.do``, or the API root of a provider). Each
:class:`~app.models.credentials.oauth_app.OAuthApp` has one unique
``default_service_uri`` and lists the URIs it serves in ``match_uris``. This
module is the single implementation of the rule that ties the two together;
every reader (the ``/oauth-apps/match`` route, the addons directory,
placeholder provisioning) goes through it.

First tier: an app whose ``default_service_uri`` equals the stripped slot
(exact, case-sensitive) ranks above every URL match. Second tier, for every
other app, the URL match below.

Both sides are normalised to ``host[:port]/path``: the scheme, userinfo,
query and fragment are dropped, the host is lowercased, the default ports
80/443 are dropped and a trailing ``/`` is stripped. A slot matches a URI when
it equals it or starts with it plus ``/``; the longer URI wins.

Pure functions only (no database access), so the model validators can import
them without a cycle.
"""

import sys
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from app.core.service_uri import (  # noqa: F401  (re-exported)
    DEFAULT_PORTS,
    MATCH_URI_MAX_LENGTH,
    MATCH_URIS_MAX_ENTRIES,
    dedupe_match_uris,
    normalize_service_uri,
    validate_match_uris,
)

if TYPE_CHECKING:
    from app.models.credentials.oauth_app import OAuthApp

# Score of the exact default-Service-URI tier: above any URL match length.
EXACT_DEFAULT_SCORE = sys.maxsize


def match_length(slot_n: str, uri_n: str) -> int | None:
    """Length of ``uri_n`` when the normalised slot falls under it, else None."""
    if slot_n == uri_n or slot_n.startswith(uri_n + "/"):
        return len(uri_n)
    return None


def app_match_score(match_uris: Iterable[str], slot_n: str) -> int | None:
    """Best :func:`match_length` of a normalised slot over an app's URIs."""
    best: int | None = None
    for uri in match_uris:
        uri_n = normalize_service_uri(uri)
        if uri_n is None:
            continue
        length = match_length(slot_n, uri_n)
        if length is not None and (best is None or length > best):
            best = length
    return best


def rank_apps(apps: Sequence["OAuthApp"], service_uri: str) -> list["OAuthApp"]:
    """Enabled apps that serve ``service_uri``.

    The app whose ``default_service_uri`` equals the stripped value comes
    first; the rest are the apps whose ``match_uris`` cover it, ordered by the
    longest matching URI, then by name. A URI that does not normalise matches
    only through the exact tier.
    """
    exact = service_uri.strip()
    slot_n = normalize_service_uri(service_uri)
    scored: list[tuple[int, str, OAuthApp]] = []
    for app in apps:
        if not app.enabled:
            continue
        score: int | None
        if exact and getattr(app, "default_service_uri", None) == exact:
            score = EXACT_DEFAULT_SCORE
        elif slot_n is None:
            continue
        else:
            score = app_match_score(app.match_uris or [], slot_n)
        if score is not None:
            scored.append((score, app.name, app))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [app for _, _, app in scored]


def default_match_uris(issuer: str | None, api_base_url: str | None) -> list[str]:
    """``[issuer, api_base_url]`` without empty or duplicate entries."""
    return dedupe_match_uris([issuer, api_base_url])


