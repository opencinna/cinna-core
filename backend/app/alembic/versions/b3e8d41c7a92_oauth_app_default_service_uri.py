"""oauth app default Service URI

Adds ``oauth_app.default_service_uri`` (unique, NOT NULL), derived for every
existing app from its issuer / api_base_url / match_uris (first usable host,
labels reversed: ``do.showheroes.com`` → ``com.showheroes.do``; none usable →
``local.<slug(name)>``; a clash gets ``-2``, ``-3``, …).

Then points every app-bound ``oauth2_app`` credential at its app's default
when its ``service_uri`` is empty or is a URL the app's ``match_uris`` cover,
and bumps ``server_config.addons_directory_version``. Running agents pick the
new slots up on their next env start, or at once through
``python -m app.scripts.resync_oauth_app_agents``.

The derivation helpers are inline copies of ``app.core.service_uri`` (a
migration must not import the app).

Downgrade drops the column; the credential ``service_uri`` rewrites are not
reverted.

Revision ID: b3e8d41c7a92
Revises: d59cc8122bec
Create Date: 2026-12-10 00:00:00.000000

"""
import ipaddress
import re
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'b3e8d41c7a92'
down_revision = 'd59cc8122bec'
branch_labels = None
depends_on = None

INDEX_NAME = 'uq_oauth_app_default_service_uri'
_DEFAULT_PORTS = frozenset({80, 443})
_HOST_LABEL_RE = re.compile(r"^[a-z0-9-]+$")
_NON_ROUTABLE_SUFFIXES = (".local", ".internal", ".localhost")
_SLUG_SEPARATOR_RE = re.compile(r"[^a-z0-9-]+")
_SLUG_MAX_LENGTH = 40


def _normalize_service_uri(value):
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
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port not in _DEFAULT_PORTS:
        host = f"{host}:{port}"
    return host + parsed.path.rstrip("/")


def _match_length(slot_n, uri_n):
    if slot_n == uri_n or slot_n.startswith(uri_n + "/"):
        return len(uri_n)
    return None


def _usable_host(uri):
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


def _slug(name):
    slug = _SLUG_SEPARATOR_RE.sub("-", name.lower()).strip("-")
    slug = slug[:_SLUG_MAX_LENGTH].strip("-")
    return slug or "app"


def _derive_default_service_uri(issuer, api_base_url, match_uris, name):
    for candidate in [issuer, api_base_url, *(match_uris or [])]:
        if not candidate:
            continue
        host = _usable_host(candidate)
        if host is not None:
            return ".".join(reversed(host.split(".")))
    return f"local.{_slug(name)}"


def _with_clash_suffix(base, taken):
    if base not in taken:
        return base
    counter = 2
    while f"{base}-{counter}" in taken:
        counter += 1
    return f"{base}-{counter}"


def _covered_by(service_uri, match_uris):
    slot_n = _normalize_service_uri(service_uri)
    if slot_n is None:
        return False
    for uri in match_uris or []:
        uri_n = _normalize_service_uri(uri)
        if uri_n is not None and _match_length(slot_n, uri_n) is not None:
            return True
    return False


def upgrade():
    op.add_column(
        'oauth_app', sa.Column('default_service_uri', sa.Text(), nullable=True)
    )
    conn = op.get_bind()

    apps = conn.execute(
        sa.text(
            "SELECT id, name, issuer, api_base_url, match_uris FROM oauth_app "
            "ORDER BY created_at, id"
        )
    ).fetchall()
    taken = set()
    app_info = {}
    for app_id, name, issuer, api_base_url, match_uris in apps:
        value = _with_clash_suffix(
            _derive_default_service_uri(issuer, api_base_url, match_uris, name),
            taken,
        )
        taken.add(value)
        app_info[app_id] = (value, match_uris or [])
        conn.execute(
            sa.text("UPDATE oauth_app SET default_service_uri = :v WHERE id = :id"),
            {"v": value, "id": app_id},
        )

    op.alter_column('oauth_app', 'default_service_uri', nullable=False)
    op.create_index(INDEX_NAME, 'oauth_app', ['default_service_uri'], unique=True)

    # The enum is stored by name (see 34f5d0a694f6).
    credentials = conn.execute(
        sa.text(
            "SELECT id, service_uri, oauth_app_id FROM credential "
            "WHERE type = 'OAUTH2_APP' AND oauth_app_id IS NOT NULL"
        )
    ).fetchall()
    for credential_id, service_uri, oauth_app_id in credentials:
        info = app_info.get(oauth_app_id)
        if info is None:
            continue
        default, match_uris = info
        if service_uri == default:
            continue
        if (service_uri or "").strip() and not _covered_by(service_uri, match_uris):
            continue
        conn.execute(
            sa.text("UPDATE credential SET service_uri = :v WHERE id = :id"),
            {"v": default, "id": credential_id},
        )

    op.execute(
        "UPDATE server_config "
        "SET addons_directory_version = addons_directory_version + 1"
    )


def downgrade():
    op.drop_index(INDEX_NAME, table_name='oauth_app')
    op.drop_column('oauth_app', 'default_service_uri')
