"""Wire shapes for the skills catalog (no tables).

Everything a client needs to browse the catalog, read a revision, publish a
skill from an agent and install one into another agent. Kept separate from the
table modules so the API contract can grow projections (publisher display name,
install count, "which of my agents already have this") that no column backs.
"""
import uuid
from datetime import datetime
from typing import Literal

from pydantic import field_validator
from sqlmodel import Field, SQLModel

from app.models.catalog.catalog_access import CatalogGrantIn, CatalogPerson
from app.models.credentials.oauth_app import OAuthAppRef


def _single_line_version(value: str | None) -> str | None:
    """Refuse a version carrying a newline or any other control character."""
    if value is None:
        return None
    if any(ch == "\r" or ch == "\n" or ch < " " for ch in value):
        raise ValueError(
            "A version must be a single line with no control characters."
        )
    return value


class SlotAuth(SQLModel):
    """How an ``api_token`` slot authenticates (``.cinna-plugin/plugin.json``).

    Maps onto the credential's ``api_token_type`` / ``api_token_template`` /
    ``basic_username`` / ``query_param_name`` when a placeholder is prefilled.
    """

    #: ``bearer`` | ``custom`` | ``basic`` | ``query``
    scheme: str
    template: str | None = None
    username: str | None = None
    query_param: str | None = None


class SlotField(SQLModel):
    """One parameter an ``api_token`` slot declares (``.cinna-plugin/plugin.json``).

    ``label`` absent means "show the key". ``default`` only on non-secret fields.
    """

    key: str
    label: str | None = None
    description: str | None = None
    required: bool = True
    secret: bool = False
    default: str | None = None
    placeholder: str | None = None


class SkillCredentialRequirementPublic(SQLModel):
    """One credential slot a published revision requires.

    Projected from the revision's frozen ``required_credential_specs``. Ids
    only — never a template payload, never credential data.
    """

    #: The ``Credential.service_uri`` a script finds the credential by.
    slot: str
    type: str
    description: str | None = None
    #: How an installer receives the credential: the publisher shares theirs
    #: (``publisher``), a template the installer completes (``template``), or
    #: the installer brings their own (``user``).
    provided_by: Literal["user", "publisher", "template"] = "user"
    publisher_credential_id: uuid.UUID | None = None
    #: The producer agent an ``agent_api`` slot connects to, when known.
    producer_agent_id: uuid.UUID | None = None
    #: Its display name as frozen at publish, so a reader can say "backed by
    #: agent X". ``None`` on a revision published before the name was frozen,
    #: or when the agent was already gone.
    producer_agent_name: str | None = None
    #: Where a marketplace plugin declares the slot: ``"plugin"``
    #: (``.cinna-plugin/plugin.json``) or ``"skill:<name>"``. ``None`` on
    #: catalog revisions.
    source: str | None = None
    #: The OAuth app the match rule picks for an ``oauth2_app`` slot
    #: (marketplace rows only); ``None`` when none matches or for other types.
    oauth_app: OAuthAppRef | None = None
    #: An ``api_token`` slot's declared auth scheme and parameters
    #: (marketplace rows only); ``None`` when the plugin declares none.
    auth: SlotAuth | None = None
    fields: list[SlotField] | None = None


class SkillPublishCredentialCandidate(SQLModel):
    """A credential of the caller's that could provide a slot on a desktop
    publish (named in ``publisher_credentials``). Never carries data."""

    id: uuid.UUID
    name: str
    type: str
    #: Which ``provided_by`` this credential may be offered as.
    can_provide_as: list[Literal["publisher", "template"]] = []


class SkillPublisherCredentialIn(SQLModel):
    """One explicit choice of a desktop publish: ``slot`` is provided by the
    caller's own credential ``credential_id``."""

    slot: str = Field(max_length=255)
    credential_id: uuid.UUID


class SkillPublishCredentialPreview(SQLModel):
    """How publishing now would resolve one declared credential slot.

    ``credential_id`` / ``credential_name`` name the **publisher's own**
    matched credential, so the viewer is always its owner.
    """

    slot: str
    type: str
    description: str | None = None
    provided_by: Literal["user", "publisher", "template"] = "user"
    credential_id: uuid.UUID | None = None
    credential_name: str | None = None
    producer_agent_id: uuid.UUID | None = None
    producer_agent_name: str | None = None
    #: Why a slot resolved to ``user``: no credential with this slot is linked
    #: to the agent (``no_linked_credential``), the publisher's credential
    #: allows neither sharing nor template sharing (``not_shareable``), or the
    #: linked credential belongs to somebody else (``not_owned``). ``None`` for
    #: ``publisher`` and ``template``.
    reason: (
        Literal[
            "no_linked_credential",
            "not_shareable",
            "not_owned",
            "template_would_leak_secret",
        ]
        | None
    ) = None
    #: Desktop publish-preview only: the caller's credentials that may be
    #: named for this slot in ``publisher_credentials``. Empty elsewhere.
    candidates: list[SkillPublishCredentialCandidate] = []


#: What installing a skill does, or would do, for one credential slot (C4).
SkillSlotOutcome = Literal[
    "already_linked",
    "linked_publisher",
    "linked_existing",
    "template_materialised",
    "placeholder_created",
    "publisher_unavailable",
]


class SkillCredentialProvisionPublic(SQLModel):
    """How one credential slot is provisioned on the installing agent.

    ``credential_name`` is filled only for a credential the installer owns or
    already holds a share on — never for a publisher credential before its
    share exists.
    """

    slot: str
    type: str
    description: str | None = None
    provided_by: Literal["user", "publisher", "template"] = "user"
    outcome: SkillSlotOutcome
    #: Provisioning can reuse a placeholder: linked does not imply configured.
    needs_setup: bool = False
    credential_id: uuid.UUID | None = None
    credential_name: str | None = None
    #: Marketplace plugins only: where the plugin declares the slot
    #: (``"plugin"`` or ``"skill:<name>"``). ``None`` for catalog skills.
    source: str | None = None
    #: Marketplace plugins, ``oauth2_app`` slots only: the enabled OAuth app
    #: the match rule picks; ``None`` when no app on this server serves it.
    oauth_app: OAuthAppRef | None = None


class SkillInstallPreview(SQLModel):
    """Read-only preview of the credential provisioning an install would run."""

    package_id: uuid.UUID
    revision_number: int
    credentials: list[SkillCredentialProvisionPublic] = []


class SkillPackageRevisionPublic(SQLModel):
    """One published revision of a skill package.

    Carries every field the package-detail revision rows render: ``version``,
    ``published_at``, ``size_bytes``, ``release_notes`` and ``content_hash``.
    ``frontmatter`` rides along because the catalog card shows the skill's own
    description, which lives there and not on the package when a publisher has
    edited the package blurb.
    """

    id: uuid.UUID
    package_id: uuid.UUID
    revision_number: int
    version: str | None = None
    frontmatter: dict = {}
    content_hash: str = ""
    size_bytes: int = 0
    release_notes: str | None = None
    published_by_user_id: uuid.UUID | None = None
    #: Who shared this revision, with a display name; ``None`` when that
    #: person's account is gone. Filled by the package detail; listing rows
    #: leave it ``None``.
    published_by: CatalogPerson | None = None
    #: The revision the sharer's copy held when they shared this one (the
    #: lineage). ``None`` for a first revision, for a desktop share that sent
    #: no base, and for every revision before this was recorded.
    base_revision_number: int | None = None
    published_at: datetime
    #: The credential slots this revision requires, frozen at publish. Empty
    #: for a skill that declares none and for every revision published before
    #: skills could declare credentials.
    required_credentials: list[SkillCredentialRequirementPublic] = []


class SkillPackagePublic(SQLModel):
    """Identity of a catalog skill package."""

    id: uuid.UUID
    package_id: str
    name: str
    display_name: str
    description: str | None = None
    publisher_user_id: uuid.UUID | None = None
    publisher_name: str | None = None
    publisher_email: str | None = None
    publisher_email_confirmed: bool = False
    source_agent_id: uuid.UUID | None = None
    latest_revision_id: uuid.UUID | None = None
    latest_revision_number: int | None = None
    latest_version: str | None = None
    visibility: str
    is_listed: bool
    created_at: datetime
    updated_at: datetime


class SkillPackageEntry(SkillPackagePublic):
    """A catalog row, resolved for the calling user."""

    latest_revision: SkillPackageRevisionPublic | None = None
    #: How many **people other than the publisher** use this package — one per
    #: user, however many of their agents carry it, because the number answers
    #: "how many others adopted this" and one enthusiast with six agents is not
    #: six adopters. The publisher's own agents are excluded entirely, so
    #: dogfooding cannot inflate it. Surfaced as **Catalog installs**.
    install_count: int = 0
    #: The caller's own agents that already carry this package — viewer-scoped,
    #: never publisher-scoped, so it reads as "used in my agents" for anybody.
    #: Ids only: a grid of cards cannot afford a name lookup per card
    #: (§ UI spec gap 7).
    installed_in_agent_ids: list[uuid.UUID] = []
    #: Whether the caller may edit this package (rename, re-describe, change
    #: visibility). A capability reply, so the client never has to reproduce
    #: the publisher rule — delisting is a separate, admin-only verb.
    can_manage: bool = False
    #: Whether this row is visible to the caller *because someone granted it*
    #: — a ``users``-visibility package they were named on. False for the
    #: publisher's own row and for every public package, so the card can say
    #: "Shared with you" only where that is actually the reason it is there.
    is_granted: bool = False


class SkillPackagesPublic(SQLModel):
    """List response for the skills catalog."""

    data: list[SkillPackageEntry]
    count: int


class SkillPackageDetailPublic(SkillPackageEntry):
    """A package plus its full revision history, newest first."""

    revisions: list[SkillPackageRevisionPublic] = []


class SkillPackageUpdate(SQLModel):
    """Publisher-editable fields on a package."""

    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    visibility: str | None = None
    is_listed: bool | None = None


class SkillPublishRequest(SQLModel):
    """Body of ``POST /agents/{agent_id}/skills/{name}/publish``."""

    #: Free text, but **one line**: it is written into the skill's own
    #: ``SKILL.md`` frontmatter, where a newline would inject top-level keys
    #: into the author's header. Refused at the boundary as well as normalised
    #: in ``coerce_version``, so a client gets a 422 naming the field rather
    #: than a silently-dropped version.
    version: str | None = Field(default=None, max_length=64)
    release_notes: str | None = None
    #: ``private`` (default), ``users`` or ``public``. Only honoured on the
    #: first publish and on an explicit change — a re-publish that omits it
    #: leaves the package's current visibility alone.
    visibility: str | None = None
    #: Email addresses to grant catalog visibility to, in the same transaction
    #: as the publish. **Additive**: a re-publish adds the emails it names and
    #: never revokes the ones it omits — revoking is its own verb
    #: (``DELETE /skills/packages/{id}/grants/{user_id}``), so an out-of-date
    #: dialog cannot silently take access away. An unknown address fails the
    #: whole publish rather than half-sharing it.
    #:
    #: Only meaningful together with an effective visibility of ``users`` —
    #: grants are consulted under that visibility and no other. Naming an
    #: address **other than the publisher's own** while the package would stay
    #: ``private`` or ``public`` is refused (409
    #: ``grants_require_users_visibility``) rather than written as rows that do
    #: nothing until somebody changes the visibility. The publisher's own
    #: address resolves to no grant row at all, so it stays the no-op it is
    #: under every visibility.
    #:
    #: Bounded because each address costs one case-insensitive user lookup with
    #: no functional index behind it, and this list arrives from a request body:
    #: an unbounded one turns a publish into an arbitrary number of sequential
    #: scans. Fifty is well past the size of a dialog anybody fills in by hand,
    #: and a wider audience is what ``visibility="public"`` is for.
    grant_emails: list[str] = Field(default=[], max_length=50)
    #: Reverse-DNS id for the FIRST publish of a skill. On a re-publish it may
    #: only repeat the package's existing id — a mismatch is refused with
    #: ``package_id_immutable`` (409) rather than silently ignored, because
    #: every install and every container manifest references that id.
    package_id: str | None = Field(default=None, max_length=255)

    @field_validator("version")
    @classmethod
    def _version_is_one_line(cls, value: str | None) -> str | None:
        """Refuse a version carrying a newline or any other control character.

        The boundary check, paired with the normaliser in ``coerce_version``:
        this value is written verbatim into a ``SKILL.md`` frontmatter block as
        ``version: <value>``, so a newline injects top-level keys into the
        author's own header — and the published revision is immutable, so it
        ships. A 422 naming the field beats a version the server quietly
        dropped.
        """
        return _single_line_version(value)


class EditableCandidate(SQLModel):
    """A same-name package somebody else publishes that the caller may
    ``edit`` (``editable_package_exists``, the desktop preview)."""

    package_uuid: uuid.UUID
    package_id: str
    publisher: CatalogPerson | None = None
    access: str
    latest_revision_number: int | None = None
    latest_version: str | None = None


class SkillPublishPreview(SQLModel):
    """Response of ``GET /agents/{agent_id}/skills/{name}/publish-preview``.

    Everything the Share dialog needs to show the publisher what pressing the
    button will do, computed by the same code that will do it. Nothing here is
    a promise: the values are re-derived inside the publish lock, so a
    concurrent publish of the same skill can still move the revision number
    between this call and the next one.
    """

    #: The version this publish would use. Never null — a skill with no
    #: version anywhere starts at ``1.0.0``.
    version: str
    #: ``version:`` as it stands in ``SKILL.md`` right now, if the author (or
    #: an earlier publish) put one there.
    header_version: str | None = None
    #: The newest version this package has already released.
    latest_published_version: str | None = None
    #: The id this publish would use: the package's existing id on a
    #: re-publish, otherwise a derived and verified-free one.
    package_id: str
    #: True when the plain ``<host>.skill.<name>`` id was already taken on this
    #: instance and the publisher's own slug had to be appended. Surfaced so
    #: the dialog can say so rather than showing an id whose shape the
    #: publisher has no explanation for.
    package_id_disambiguated: bool = False
    #: Whether this skill already has a package behind it.
    is_republish: bool = False
    #: The uuid of that package. Set by the desktop preview only (a desktop
    #: sends it back as ``package_uuid`` on the publish).
    package_uuid: uuid.UUID | None = None
    next_revision_number: int = 1
    #: Packages of this name that somebody else publishes and the caller may
    #: ``edit``, offered as "a new version of theirs" instead of a separate
    #: skill. Filled only when the preview names no ``package_uuid``; a publish
    #: without ``package_uuid`` while any exist needs ``new_package``.
    editable_packages: list[EditableCandidate] = []
    #: With ``package_uuid`` and ``base_revision_number`` on the request:
    #: whether that base is no longer the package's latest revision (the
    #: publish would answer 409 ``stale_base``). ``None`` when not asked.
    stale: bool | None = None
    latest_revision_number: int | None = None
    latest_version: str | None = None
    latest_published_by: CatalogPerson | None = None
    #: How each credential slot the skill declares would be provided to
    #: installers if it were published now. Empty when the skill declares none
    #: or is invalid (publish refuses an invalid skill anyway).
    credentials: list[SkillPublishCredentialPreview] = []


class SkillDesktopPublishPreviewIn(SQLModel):
    """Body of ``POST /skills/packages/publish-preview`` (desktop publish).

    The desktop parsed the skill's ``SKILL.md`` itself; core needs only the
    name and the frontmatter to answer what a publish would produce.
    """

    name: str = Field(max_length=64)
    frontmatter: dict = {}
    #: The package to publish into (a republish, or a package somebody else
    #: maintains that the caller may ``edit``).
    package_uuid: uuid.UUID | None = None
    #: The revision the caller's copy holds; with ``package_uuid`` the
    #: preview answers whether it is stale.
    base_revision_number: int | None = Field(default=None, ge=1)
    #: Slots the caller provides from their own credentials (C5). Unlisted
    #: slots are filled by each installer.
    publisher_credentials: list[SkillPublisherCredentialIn] = Field(
        default=[], max_length=50
    )


class SkillUploadMeta(SQLModel):
    """The ``meta`` form field (JSON) of ``POST /skills/packages/publish``."""

    package_uuid: uuid.UUID | None = None
    #: The revision the caller's copy holds. When it is not the package's
    #: latest the publish answers 409 ``stale_base`` and writes nothing.
    #: ``None`` skips the check (older clients). Ignored on a first publish.
    base_revision_number: int | None = Field(default=None, ge=1)
    #: Without ``package_uuid``: create the caller's own package even though
    #: a same-name package they may ``edit`` exists (else 409
    #: ``editable_package_exists``).
    new_package: bool = False
    #: One line, like :attr:`SkillPublishRequest.version`.
    version: str | None = Field(default=None, max_length=64)
    release_notes: str | None = Field(default=None, max_length=10_000)
    #: ``private`` / ``users`` / ``public``; ``None`` leaves an existing
    #: package's visibility alone (a new one starts ``private``).
    visibility: str | None = None
    #: Additive: a principal not named keeps its grant, a named one is raised
    #: to the requested level and never lowered. ``use`` grants need an
    #: effective visibility of ``users``.
    grants: list[CatalogGrantIn] = Field(default=[], max_length=50)
    #: Slots the caller provides from their own credentials (C5): each named
    #: credential must be the caller's, carry the slot as ``service_uri`` and
    #: the declared type, and allow sharing (→ ``publisher``) or template
    #: sharing (→ ``template``); else 422 ``invalid_publisher_credential``.
    #: Unlisted slots are filled by each installer (``user``).
    publisher_credentials: list[SkillPublisherCredentialIn] = Field(
        default=[], max_length=50
    )

    @field_validator("version")
    @classmethod
    def _version_is_one_line(cls, value: str | None) -> str | None:
        return _single_line_version(value)


class SkillInstallRequest(SQLModel):
    """Body of ``POST /agents/{agent_id}/skills/install``."""

    package_id: uuid.UUID
    #: Defaults to the package's latest revision.
    revision_number: int | None = None
    conversation_mode: bool = True
    building_mode: bool = True


class SkillRevisionContentPublic(SQLModel):
    """The ``SKILL.md`` of one published revision — the catalog preview."""

    package_id: uuid.UUID
    revision_number: int
    name: str
    content: str
    truncated: bool = False


class SkillRevisionFilePublic(SQLModel):
    """One file inside a published revision's snapshot.

    ``path`` is relative to the skill folder and always POSIX-shaped
    (``SKILL.md``, ``scripts/run.sh``) — the same string the archive carries
    under ``skills/<name>/``, so what the catalog lists and what a download
    unpacks cannot describe different trees.
    """

    path: str
    size_bytes: int
    #: Whether the snapshot's copy is executable. The archive preserves the
    #: bit (``_build_archive_bytes``), so a reader deciding whether to trust a
    #: skill can see that it ships something meant to be run.
    is_executable: bool = False


class SkillRevisionFilesPublic(SQLModel):
    """Everything one published revision ships, newest-first-independent.

    A separate read from ``SkillRevisionContentPublic``: the ``SKILL.md``
    preview is up to 256 KB of prose, and the package card needs only the
    count — asking for the body to render "4 files" would make the left column
    wait on the right one's payload.
    """

    package_id: uuid.UUID
    revision_number: int
    name: str
    data: list[SkillRevisionFilePublic] = []
    #: Files in the snapshot, which is ``len(data)`` unless ``truncated``.
    count: int = 0
    total_size_bytes: int = 0
    #: True when the snapshot holds more files than the listing cap, so the
    #: client can say the list is partial rather than print a wrong count.
    truncated: bool = False


# =============================================================================
# Access grants (``visibility='users'``)
# =============================================================================


class SkillPackageAccessGrantPublic(SQLModel):
    """Response schema for one skill package access grant.

    ``user_email`` is resolved from the ``User`` row rather than stored: the
    grant is keyed on the user id, and an email the publisher typed months ago
    must not outlive a change of address.
    """

    id: uuid.UUID
    package_id: uuid.UUID
    user_id: uuid.UUID
    user_email: str | None = None
    access: str = "use"
    granted_by_user_id: uuid.UUID | None = None
    created_at: datetime


class SkillPackageAccessGrantsPublic(SQLModel):
    """List response for a package's grants."""

    data: list[SkillPackageAccessGrantPublic]
    count: int


class SkillPackageAccessGrantCreate(SQLModel):
    """Body of ``POST /skills/packages/{package_id}/grants``."""

    email: str


#: How one credential slot of a skill stands for a **local** (desktop) install.
#: ``shared`` — the publisher's credential was shared with the caller just now;
#: ``already_shared`` — the caller already holds it (a share, or it is theirs);
#: ``not_allowed_locally`` — shareable, but the owner has not consented to
#: desktop use (or the type does not work on a device); ``not_shareable`` — the
#: publisher no longer provides it; ``user_provides`` — the slot is filled by
#: the installer (``user`` and ``template`` specs).
SkillLocalSlotOutcome = Literal[
    "shared",
    "already_shared",
    "not_allowed_locally",
    "not_shareable",
    "user_provides",
]


class SkillLocalSlotPublic(SQLModel):
    """One slot of ``POST .../provision-local``. Never carries credential data;
    ``credential_id`` is set only when the caller may now copy it locally."""

    slot: str
    type: str
    provided_by: str
    outcome: SkillLocalSlotOutcome
    credential_id: uuid.UUID | None = None


class SkillLocalProvisionResult(SQLModel):
    """Response of ``POST /skills/packages/{uuid}/revisions/{n}/provision-local``."""

    slots: list[SkillLocalSlotPublic] = []
