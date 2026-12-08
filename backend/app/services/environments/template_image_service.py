"""
TemplateImageService — shared per-template Docker image management.

Instead of building a new Docker image for every environment instance, this
service maintains ONE image per template, tagged by the content hash of the
build inputs (Dockerfile + pyproject.toml + uv.lock).

Tag format:  cinna-agent-<env_name>:<sha256[:12]>
Build context: backend/app/env-templates/<env_name>/

Concurrency: one asyncio.Lock per template name prevents duplicate parallel builds.
"""

import asyncio
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import NamedTuple

import docker
import docker.errors

from app.core.config import settings
from app.services.environments.adapters.docker_adapter import DockerEnvironmentAdapter

logger = logging.getLogger(__name__)

# A cold build downloads the base image and packages, so it gets far longer than
# a compose call. Starts and wakes wait for it under the bring-up lock.
BUILD_TIMEOUT_SECONDS = 30 * 60

# Files (in fixed order) whose contents define the image build inputs.
# Changing any of these produces a new hash → new tag → rebuild triggered.
_HASH_FILES = ("Dockerfile", "pyproject.toml", "uv.lock")

# Dockerfile lines that declare a template's expected versions (E7):
# ``LABEL env.version="2.0.0"`` is the readable image version; the engine pins
# are ``ARG <NAME>=<version>`` lines in the ``cinna-pins`` block.
_LABEL_ENV_VERSION_RE = re.compile(r'^\s*LABEL\s+env\.version\s*=\s*"?([^"\s]+)"?', re.MULTILINE)


def _arg_re(name: str) -> re.Pattern[str]:
    return re.compile(rf'^\s*ARG\s+{name}\s*=\s*"?([^"\s]+)"?', re.MULTILINE)


_ARG_OPENCODE_RE = _arg_re("OPENCODE_VERSION")
_ARG_CLAUDE_CODE_RE = _arg_re("CLAUDE_CODE_VERSION")
_ARG_CLAUDE_AGENT_SDK_RE = _arg_re("CLAUDE_AGENT_SDK_VERSION")


class TemplateVersions(NamedTuple):
    """Versions a template's Dockerfile declares. ``None`` = not declared."""
    image_version: str | None
    opencode: str | None
    claude_code_cli: str | None
    claude_agent_sdk: str | None


_NO_VERSIONS = TemplateVersions(None, None, None, None)

# Image LABELs that carry the versions an image was built with (the template
# Dockerfile sets them from the same values it writes into
# ``/etc/cinna/image-manifest.json``).
_LABEL_IMAGE_VERSION = "env.version"
_LABEL_OPENCODE_VERSION = "cinna.opencode.version"
_LABEL_CLAUDE_CODE_VERSION = "cinna.claude_code.version"
_LABEL_CLAUDE_AGENT_SDK_VERSION = "cinna.claude_agent_sdk.version"


def _first_match(pattern: re.Pattern[str], text: str) -> str | None:
    match = pattern.search(text)
    return match.group(1) if match else None


# ── Env-core content hash (plan D17) ─────────────────────────────────────────
_CORE_HASH_EXCLUDED_DIRS = frozenset({"__pycache__", "node_modules"})
_CORE_HASH_EXCLUDED_FILES = frozenset({".DS_Store"})
_CORE_HASH_EXCLUDED_SUFFIXES = (".pyc", ".pyo")
_core_hash_cache: dict[tuple[str, tuple[tuple[str, int, int], ...]], str] = {}


def _core_hash_files(core_dir: Path) -> list[tuple[str, Path]]:
    """Files of the template core that feed the hash, sorted by POSIX relpath.

    Prunes ``__pycache__``, ``node_modules`` and dot-directories; skips
    ``*.pyc``/``*.pyo``, ``.DS_Store`` and the top-level ``VERSION`` (the
    version is tracked separately). Dot-files are included.
    """
    collected: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(core_dir):
        dirs[:] = [
            d for d in dirs if d not in _CORE_HASH_EXCLUDED_DIRS and not d.startswith(".")
        ]
        root_path = Path(root)
        for name in files:
            if name in _CORE_HASH_EXCLUDED_FILES or name.endswith(_CORE_HASH_EXCLUDED_SUFFIXES):
                continue
            path = root_path / name
            rel = path.relative_to(core_dir).as_posix()
            if rel == "VERSION":
                continue
            collected.append((rel, path))
    collected.sort(key=lambda item: item[0])
    return collected


def compute_core_hash(core_dir: Path) -> str:
    """12-hex SHA-256 over the backend's **template** env-core source.

    Never pass an instance core: per-env files are generated into it after
    the copy, so its hash differs per env. Memoised per process keyed by
    ``(core_dir, sorted (relpath, size, mtime_ns) of the hashed files)``, so an
    unchanged tree is never rehashed while a rename or delete changes the key.
    """
    files = _core_hash_files(core_dir)
    signature = []
    for rel, path in files:
        st = path.stat()
        signature.append((rel, st.st_size, st.st_mtime_ns))
    key = (str(core_dir), tuple(signature))
    cached = _core_hash_cache.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    for rel, path in files:
        h.update(rel.encode() + b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
    digest = h.hexdigest()[:12]
    _core_hash_cache[key] = digest
    return digest


class TemplateImageService:
    """Manages shared Docker images for environment templates."""

    def __init__(self, templates_dir: Path) -> None:
        self.templates_dir = templates_dir
        self._locks: dict[str, asyncio.Lock] = {}
        self._docker_client: docker.DockerClient | None = None

    def _get_docker_client(self) -> docker.DockerClient:
        """Return (lazily initialised) Docker client."""
        if self._docker_client is None:
            self._docker_client = docker.from_env()
        return self._docker_client

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def _get_lock(self, env_name: str) -> asyncio.Lock:
        """Return (creating if needed) the per-template asyncio lock."""
        if env_name not in self._locks:
            self._locks[env_name] = asyncio.Lock()
        return self._locks[env_name]

    def is_build_in_flight(self, env_name: str) -> bool:
        """True if THIS process is currently inside ``ensure_template_image``.

        Read-only liveness probe for the status-repair reconciler. ``docker
        build`` is the one step of a create/rebuild that can run for a long time
        while writing nothing to the environment row, so the row's own progress
        heartbeat goes quiet for exactly the step where a stall is most
        plausible. This closes that window.

        Deliberately a **veto-only** signal, and safe to be process-local for
        that reason: a hit can only stop a repair, never authorise one.

        A build running in another worker is invisible here, and there is **no
        cross-process fallback to catch it** — that absence is the whole reason
        this veto exists. ``ensure_template_image`` writes no heartbeat of any
        kind while it runs: ``AgentEnvironment.status_changed_at`` was last
        stamped by the progress write *before* the build began, so a cold build
        in a sibling worker looks to the reconciler exactly like a dead
        operation and is reapable through the ordinary GONE path once it crosses
        the threshold. Safe today only because ``docker-compose.yml`` pins
        ``--workers 1`` (``backend/Dockerfile`` defaults to 4): with one worker,
        the builder and the reconciler are the same process and this check sees
        the lock.

        Does not create the lock if none exists — asking whether a build is
        running must not itself allocate per-template state.
        """
        lock = self._locks.get(env_name)
        return lock is not None and lock.locked()

    def compute_template_hash(self, env_name: str) -> str:
        """
        Compute a 12-character SHA-256 hex digest over the build-input files.

        Files hashed (in fixed order): Dockerfile, pyproject.toml, uv.lock.
        Missing files contribute an empty-bytes slot so the hash remains stable
        across all templates even if uv.lock is absent.

        Args:
            env_name: Template name (e.g. "python-env-advanced").

        Returns:
            First 12 hex characters of the SHA-256 digest.
        """
        template_dir = self.templates_dir / env_name
        h = hashlib.sha256()
        for filename in _HASH_FILES:
            filepath = template_dir / filename
            try:
                h.update(filepath.read_bytes())
            except FileNotFoundError:
                h.update(b"")  # absent file → empty sentinel, keeps hash stable
        return h.hexdigest()[:12]

    def expected_versions(self, env_name: str) -> TemplateVersions:
        """
        Parse the versions the template's Dockerfile declares.

        ``image_version`` is ``LABEL env.version``; the engine versions are the
        ``OPENCODE_VERSION`` / ``CLAUDE_CODE_VERSION`` /
        ``CLAUDE_AGENT_SDK_VERSION`` ARG defaults. A missing Dockerfile, LABEL
        or ARG yields ``None`` for that field (never raises). Callers that read
        it per row cache it per request, like the expected image tag.
        """
        dockerfile = self.templates_dir / env_name / "Dockerfile"
        try:
            text = dockerfile.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            return _NO_VERSIONS
        except OSError as exc:
            logger.warning(f"Could not read {dockerfile} for expected versions: {exc}")
            return _NO_VERSIONS
        return TemplateVersions(
            image_version=_first_match(_LABEL_ENV_VERSION_RE, text),
            opencode=_first_match(_ARG_OPENCODE_RE, text),
            claude_code_cli=_first_match(_ARG_CLAUDE_CODE_RE, text),
            claude_agent_sdk=_first_match(_ARG_CLAUDE_AGENT_SDK_RE, text),
        )

    async def read_image_versions(self, image_tag: str) -> TemplateVersions | None:
        """
        Read the versions baked into a built image from its LABELs.

        Uses the Docker image inspect API only — no container is started.
        Returns ``None`` when the image is missing, Docker is unreachable, or
        the image carries none of the version LABELs (an image built before
        versioning); callers then leave their stored values alone. A LABEL
        that is absent or empty yields ``None`` for that field.
        """
        try:
            client = await asyncio.to_thread(self._get_docker_client)
            image = await asyncio.to_thread(client.images.get, image_tag)
            labels = image.labels or {}
        except Exception as exc:
            logger.info(f"Could not read version labels of image {image_tag}: {exc}")
            return None

        def _label(name: str) -> str | None:
            value = labels.get(name)
            return value.strip() if isinstance(value, str) and value.strip() else None

        versions = TemplateVersions(
            image_version=_label(_LABEL_IMAGE_VERSION),
            opencode=_label(_LABEL_OPENCODE_VERSION),
            claude_code_cli=_label(_LABEL_CLAUDE_CODE_VERSION),
            claude_agent_sdk=_label(_LABEL_CLAUDE_AGENT_SDK_VERSION),
        )
        return None if versions == _NO_VERSIONS else versions

    def get_image_tag(self, env_name: str) -> str:
        """
        Return the image tag for the current state of the template.

        Does NOT build the image — call ensure_template_image() for that.

        Args:
            env_name: Template name.

        Returns:
            Tag string, e.g. "cinna-agent-python-env-advanced:a1b2c3d4e5f6".
        """
        hash12 = self.compute_template_hash(env_name)
        return f"cinna-agent-{env_name}:{hash12}"

    async def ensure_template_image(self, env_name: str) -> str:
        """
        Return the Docker image tag for the given template, building it if necessary.

        Flow:
        1. Verify the template directory exists.
        2. Acquire the per-template lock (serialises concurrent callers for the same template).
        3. Compute the content-hash tag.
        4. If the image already exists locally → return immediately (cache hit).
        5. Otherwise run ``docker build`` from the template directory.

        Args:
            env_name: Template name (e.g. "python-env-advanced").

        Returns:
            Image tag string.

        Raises:
            FileNotFoundError: Template directory not found.
            RuntimeError: docker build failed or timed out.
        """
        template_dir = self.templates_dir / env_name
        if not template_dir.exists():
            raise FileNotFoundError(
                f"Template directory not found for env_name={env_name!r}: {template_dir}"
            )

        async with self._get_lock(env_name):
            tag = self.get_image_tag(env_name)

            # --- cache check (blocking Docker SDK call offloaded to a thread) ---
            try:
                client = await asyncio.to_thread(self._get_docker_client)
                await asyncio.to_thread(client.images.get, tag)
                logger.info(f"Template image cache hit — reusing {tag}")
                return tag
            except docker.errors.ImageNotFound:
                pass  # fall through to build
            except Exception as exc:
                # Docker daemon unreachable or other SDK error — surface it.
                raise RuntimeError(f"Docker image inspection failed for {tag}: {exc}") from exc

            # --- build ---
            logger.info(f"Building template image {tag} from {template_dir}")
            await self._build_image(env_name, tag)
            logger.info(f"Template image built successfully: {tag}")
            return tag

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _build_image(self, env_name: str, tag: str) -> None:
        """
        Run ``docker build --tag <tag> <template_dir>`` as a subprocess.

        Uses asyncio.create_subprocess_exec (same pattern as
        DockerEnvironmentAdapter._run_compose_command) so it does not block
        the event loop during the potentially lengthy build.

        Args:
            env_name: Template name (used to resolve the build context path).
            tag: Fully-qualified image tag to apply.

        Raises:
            RuntimeError: Build process exited with nonzero status, or gave no
                result within ``BUILD_TIMEOUT_SECONDS``.

        The process is stopped on timeout and when the caller is cancelled.
        """
        template_dir = self.templates_dir / env_name
        cmd = ["docker", "build", "--tag", tag, str(template_dir)]

        logger.debug(f"docker build command: {' '.join(cmd)}")

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), BUILD_TIMEOUT_SECONDS
            )
        except TimeoutError as e:
            logger.error(f"docker build timed out for {env_name}")
            await DockerEnvironmentAdapter._terminate_process(process)
            raise RuntimeError(
                f"docker build for template {env_name!r} did not finish within "
                f"{BUILD_TIMEOUT_SECONDS} s"
            ) from e
        except asyncio.CancelledError:
            await DockerEnvironmentAdapter._terminate_process(process)
            raise

        if stdout:
            logger.info(f"docker build stdout for {env_name}:\n{stdout.decode()}")
        if stderr:
            # stderr carries Docker's build progress output even on success
            logger.info(f"docker build stderr for {env_name}:\n{stderr.decode()}")

        if process.returncode != 0:
            stderr_text = stderr.decode()
            logger.error(
                f"docker build FAILED for {env_name} "
                f"(exit code {process.returncode}): {stderr_text}"
            )
            raise RuntimeError(
                f"docker build failed for template {env_name!r} "
                f"(exit {process.returncode}): {stderr_text}"
            )


# ---------------------------------------------------------------------------
# Module-level singleton — import this in lifecycle manager.
# ---------------------------------------------------------------------------
template_image_service = TemplateImageService(Path(settings.ENV_TEMPLATES_DIR))
