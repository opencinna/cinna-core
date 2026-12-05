"""Marketplace connection check: can core read this repository, and what to fix.

Runs before a marketplace is stored (and on demand for a saved one). It lists
the remote (``ls-remote --symref``), checks the branch, then reads the branch's
file list from a blob-less clone to confirm the catalog file the marketplace
``type`` needs is there. Every finding is a coded problem; a problem with a
known remedy carries a ``fix`` the UI applies by setting one field and checking
again.

All git network traffic goes through :meth:`MarketplaceCheckService._probe`,
the single seam tests patch (no network in tests).
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field

from sqlmodel import Session

from app.models.plugins.llm_plugin import (
    MarketplaceCheckFix,
    MarketplaceCheckProblem,
    MarketplaceCheckResult,
)
from app.services.common.egress_guard import EgressBlockedError
from app.services.knowledge.git_operations import (
    GitOperationError,
    assert_git_url_allowed,
    convert_https_to_ssh_url,
    convert_ssh_to_https_url,
    create_ssh_key_file,
    run_git_probe,
)
from app.services.users.ssh_key_service import SSHKeyService

logger = logging.getLogger(__name__)

#: Hard wall-clock limit of one probe (``ls-remote`` or the blob-less clone).
PROBE_TIMEOUT_SECONDS = 20

#: Hosts whose HTTPS and SSH addresses map onto each other one to one, so an
#: HTTPS address with a key set can be rewritten safely.
_SSH_REWRITE_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org"})

_REMOTE_URL_RE = re.compile(r"^(https?://|git@|ssh://)")
_HTTPS_HOST_RE = re.compile(r"^https?://(?:[^@/]+@)?([^/:]+)")

#: Catalog file each format's parser reads (``skills`` has none, see below).
_CATALOG_FILES = {
    "claude": ".claude-plugin/marketplace.json",
    "codex": ".agents/plugins/marketplace.json",
}

_AUTH_MARKERS = (
    "permission denied",
    "publickey",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "authentication failed",
    "host key verification failed",
)
_NOT_FOUND_MARKERS = ("repository not found", "does not exist", "not found")


@dataclass
class _Listing:
    """What ``ls-remote --symref`` returned."""

    default_branch: str | None = None
    branches: list[str] = field(default_factory=list)


class _ProbeFailed(Exception):
    """A probe failed; ``kind`` is ``auth``, ``not_found``, ``timeout``,
    ``egress`` or ``other``, ``detail`` is git's own words."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


@dataclass
class _Key:
    name: str
    path: str


class MarketplaceCheckService:
    """Connection check for plugin marketplaces (see module docstring)."""

    @staticmethod
    def _probe(args: list[str], ssh_key_path: str | None) -> str:
        """Run ``git <args>`` against a remote. The only git network seam.

        Every remote URL in ``args`` passes the egress guard first
        (:class:`EgressBlockedError` propagates). Raises
        :class:`GitOperationError` with git's stderr on failure.
        """
        for arg in args:
            if _REMOTE_URL_RE.match(arg):
                assert_git_url_allowed(arg)
        return run_git_probe(
            args, ssh_key_path=ssh_key_path, timeout=PROBE_TIMEOUT_SECONDS
        )

    @staticmethod
    def check(
        session: Session,
        *,
        user_id: uuid.UUID,
        url: str,
        git_branch: str | None,
        ssh_key_id: uuid.UUID | None,
        type: str,
    ) -> MarketplaceCheckResult:
        """Check that core can read the marketplace these values describe.

        ``user_id`` owns the SSH key (the marketplace owner for a saved row,
        since sync uses the owner's keys). Never raises for a git failure:
        every failure is a problem in the result.
        """
        url = url.strip()
        branch = (git_branch or "").strip() or None
        with ExitStack() as stack:
            key: _Key | None = None
            if ssh_key_id is not None:
                key = MarketplaceCheckService._open_key(
                    session, stack, ssh_key_id, user_id
                )
                if key is None:
                    return MarketplaceCheckService._result(
                        [
                            MarketplaceCheckProblem(
                                code="ssh_key_not_found",
                                message=(
                                    "The selected SSH key does not exist or "
                                    "belongs to another user. Pick another key."
                                ),
                            )
                        ]
                    )
            return MarketplaceCheckService._check_with_key(url, branch, key, type)

    # -- steps ---------------------------------------------------------------

    @staticmethod
    def _check_with_key(
        url: str, branch: str | None, key: _Key | None, type: str
    ) -> MarketplaceCheckResult:
        problems: list[MarketplaceCheckProblem] = []
        if not _REMOTE_URL_RE.match(url):
            problems.append(
                MarketplaceCheckProblem(
                    code="unreachable",
                    message=(
                        "This is not a git address. Use an https:// address "
                        "or the SSH form git@host:owner/repo.git."
                    ),
                )
            )
            return MarketplaceCheckService._result(problems)

        probe_url = MarketplaceCheckService._probe_url(url, key, problems)
        listing, probe_url = MarketplaceCheckService._list_remote(
            url, probe_url, key, problems
        )
        if listing is None:
            return MarketplaceCheckService._result(problems)

        effective_branch = branch or listing.default_branch
        if effective_branch is None or effective_branch not in listing.branches:
            problems.append(
                MarketplaceCheckService._branch_problem(effective_branch, listing)
            )
            return MarketplaceCheckService._result(problems, listing)

        manifest_problem = MarketplaceCheckService._check_manifest(
            probe_url, effective_branch, key, type
        )
        if manifest_problem is not None:
            problems.append(manifest_problem)
        return MarketplaceCheckService._result(problems, listing)

    @staticmethod
    def _probe_url(
        url: str, key: _Key | None, problems: list[MarketplaceCheckProblem]
    ) -> str:
        """The address sync would actually use (a key turns HTTPS into SSH,
        no key turns SSH into HTTPS), adding ``https_with_ssh_key`` when the
        stored HTTPS address would be cloned keyless elsewhere."""
        if key is None:
            return convert_ssh_to_https_url(url.rstrip("/"))
        if not url.startswith(("https://", "http://")):
            return url
        ssh_url = convert_https_to_ssh_url(url.rstrip("/"))
        host_match = _HTTPS_HOST_RE.match(url)
        host = host_match.group(1).lower() if host_match else ""
        if host in _SSH_REWRITE_HOSTS and ssh_url != url:
            problems.append(
                MarketplaceCheckProblem(
                    code="https_with_ssh_key",
                    message=(
                        "An SSH key is selected, but the address is HTTPS, so "
                        "the key is not used everywhere the repository is "
                        "read. Use the SSH address instead."
                    ),
                    fix=MarketplaceCheckFix(
                        field="url", value=ssh_url, label="Use the SSH address"
                    ),
                )
            )
        return ssh_url

    @staticmethod
    def _list_remote(
        url: str,
        probe_url: str,
        key: _Key | None,
        problems: list[MarketplaceCheckProblem],
    ) -> tuple[_Listing | None, str]:
        """``ls-remote --symref`` the remote; on failure add the problem and
        return ``None``. Returns the listing and the address it worked with."""
        is_ssh_without_key = key is None and url.startswith(("git@", "ssh://"))
        try:
            out = MarketplaceCheckService._run(["ls-remote", "--symref", probe_url], key)
        except _ProbeFailed as failure:
            problems.append(
                MarketplaceCheckService._failure_problem(
                    failure, key, private_over_ssh=is_ssh_without_key
                )
            )
            return None, probe_url

        if is_ssh_without_key and probe_url != url:
            # Readable over HTTPS without a key: a public repository. Sync
            # already reads it that way; storing the HTTPS form keeps every
            # other reader (env installs) on the same address.
            problems.append(
                MarketplaceCheckProblem(
                    code="public_repo_over_ssh",
                    message=(
                        "The repository is public, but the address is SSH and "
                        "no key is selected. Use the HTTPS address."
                    ),
                    fix=MarketplaceCheckFix(
                        field="url", value=probe_url, label="Use the HTTPS address"
                    ),
                )
            )
        return MarketplaceCheckService._parse_listing(out), probe_url

    @staticmethod
    def _parse_listing(out: str) -> _Listing:
        listing = _Listing()
        branches: set[str] = set()
        for line in out.splitlines():
            left, _, ref = line.partition("\t")
            ref = ref.strip()
            if left.startswith("ref: ") and ref == "HEAD":
                target = left[len("ref: "):].strip()
                if target.startswith("refs/heads/"):
                    listing.default_branch = target[len("refs/heads/"):]
            elif ref.startswith("refs/heads/"):
                branches.add(ref[len("refs/heads/"):])
        listing.branches = sorted(branches)
        return listing

    @staticmethod
    def _branch_problem(
        branch: str | None, listing: _Listing
    ) -> MarketplaceCheckProblem:
        default = listing.default_branch
        if branch is None:
            message = "The repository has no branches yet."
        else:
            message = f"Branch '{branch}' does not exist in the repository."
        fix = None
        if default and default != branch:
            fix = MarketplaceCheckFix(
                field="git_branch", value=default, label=f"Use '{default}'"
            )
        return MarketplaceCheckProblem(code="branch_not_found", message=message, fix=fix)

    @staticmethod
    def _check_manifest(
        probe_url: str, branch: str, key: _Key | None, type: str
    ) -> MarketplaceCheckProblem | None:
        """Blob-less clone of ``branch`` and a file-list read; ``None`` when the
        catalog the ``type`` needs is there."""
        temp_dir = tempfile.mkdtemp(prefix="cinna_marketplace_check_")
        try:
            target = f"{temp_dir}/repo"
            try:
                MarketplaceCheckService._run(
                    [
                        "clone", "--quiet", "--depth", "1", "--filter=blob:none",
                        "--no-checkout", "--single-branch", "--branch", branch,
                        "--", probe_url, target,
                    ],
                    key,
                )
                listing = MarketplaceCheckService._run(
                    ["-C", target, "ls-tree", "-r", "--name-only", "HEAD"], key
                )
            except _ProbeFailed as failure:
                return MarketplaceCheckService._failure_problem(
                    failure, key, private_over_ssh=False
                )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        paths = {p.strip() for p in listing.splitlines() if p.strip()}
        return MarketplaceCheckService._manifest_problem(paths, branch, type)

    @staticmethod
    def _manifest_problem(
        paths: set[str], branch: str, type: str
    ) -> MarketplaceCheckProblem | None:
        if type == "skills":
            if any(_is_skill_path(p) for p in paths):
                return None
            message = (
                f"Branch '{branch}' has no skill folder (a SKILL.md at "
                "<name>/SKILL.md or skills/<name>/SKILL.md), which a "
                "skills-format marketplace needs."
            )
        elif type in _CATALOG_FILES:
            catalog = _CATALOG_FILES[type]
            if catalog in paths:
                return None
            message = (
                f"Branch '{branch}' has no {catalog}, which a "
                f"{type}-format marketplace needs. Check the branch and the format."
            )
        else:
            message = f"The marketplace format '{type}' is not supported."
        return MarketplaceCheckProblem(code="no_marketplace_manifest", message=message)

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _open_key(
        session: Session, stack: ExitStack, ssh_key_id: uuid.UUID, user_id: uuid.UUID
    ) -> _Key | None:
        record = SSHKeyService.get_key_by_id(session, ssh_key_id, user_id)
        material = (
            SSHKeyService.get_decrypted_private_key(session, ssh_key_id, user_id)
            if record is not None
            else None
        )
        if record is None or material is None:
            return None
        private_key, passphrase = material
        path = stack.enter_context(create_ssh_key_file(private_key, passphrase))
        return _Key(name=record.name, path=path)

    @staticmethod
    def _run(args: list[str], key: _Key | None) -> str:
        """Call :meth:`_probe` and classify any failure as :class:`_ProbeFailed`."""
        try:
            return MarketplaceCheckService._probe(args, key.path if key else None)
        except EgressBlockedError as e:
            raise _ProbeFailed("egress", str(e)) from e
        except GitOperationError as e:
            raise _ProbeFailed(_classify(str(e)), str(e)) from e

    @staticmethod
    def _failure_problem(
        failure: _ProbeFailed, key: _Key | None, *, private_over_ssh: bool
    ) -> MarketplaceCheckProblem:
        if failure.kind == "auth":
            if key is not None:
                message = (
                    f"The repository refused the SSH key '{key.name}'. The key "
                    "needs read access to the repository, as a deploy key on "
                    "the repository or a key of an account that can read it."
                )
            elif private_over_ssh:
                message = (
                    "The repository is not readable without a key: it is "
                    "private. Pick or add an SSH key with read access."
                )
            else:
                message = (
                    "The repository asks for credentials, so it is private or "
                    "does not exist. Pick or add an SSH key with read access."
                )
            return MarketplaceCheckProblem(code="auth_failed", message=message)
        if failure.kind == "not_found":
            return MarketplaceCheckProblem(
                code="repo_not_found",
                message=(
                    "The repository was not found. Check the address"
                    + (", and that the key can read it." if key else ".")
                ),
            )
        if failure.kind == "timeout":
            return MarketplaceCheckProblem(
                code="timeout",
                message=(
                    f"The git server did not answer within "
                    f"{PROBE_TIMEOUT_SECONDS} seconds. Try again later."
                ),
            )
        if failure.kind == "egress":
            return MarketplaceCheckProblem(
                code="egress_blocked",
                message="This server is not allowed to connect to that host.",
            )
        return MarketplaceCheckProblem(
            code="unreachable",
            message=f"The repository could not be reached: {_tail(failure.detail)}",
        )

    @staticmethod
    def _result(
        problems: list[MarketplaceCheckProblem], listing: _Listing | None = None
    ) -> MarketplaceCheckResult:
        return MarketplaceCheckResult(
            ok=not problems,
            problems=problems,
            default_branch=listing.default_branch if listing else None,
            branches=list(listing.branches) if listing else [],
        )


def _classify(detail: str) -> str:
    lowered = detail.lower()
    if "timed out" in lowered:
        return "timeout"
    if any(marker in lowered for marker in _AUTH_MARKERS):
        return "auth"
    if any(marker in lowered for marker in _NOT_FOUND_MARKERS):
        return "not_found"
    return "other"


def _is_skill_path(path: str) -> bool:
    parts = path.split("/")
    if parts[-1] != "SKILL.md":
        return False
    return len(parts) == 2 or (len(parts) == 3 and parts[0] == "skills")


def _tail(detail: str, limit: int = 300) -> str:
    detail = detail.strip()
    return detail if len(detail) <= limit else "…" + detail[-limit:]
