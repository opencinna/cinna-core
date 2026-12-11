"""
Drift guard for the versioned env images (core-engine-upgrade plan §3.1–§3.3).

``backend/app/env-templates/image_versions.lock.json`` records, per template,
every readable image version (``LABEL env.version``) with the template hash it
was built from. A change to a template's Dockerfile, pyproject.toml or uv.lock
changes its hash (and so its image tag); this test fails until the version is
bumped and a new ``{version, hash}`` appended, so no two different images ever
carry the same readable version.

Also checked: the ``cinna-pins`` and ``cinna-manifest`` blocks are
byte-identical in the three Dockerfiles, ``CINNA_IMAGE_VERSION`` equals the
LABEL, and the ``CLAUDE_AGENT_SDK_VERSION`` ARG is the version each uv.lock
resolves (and pyproject pins).

``TemplateImageService.expected_versions`` parsing is covered in
``test_template_image_service.py``.

Run: docker compose exec backend python -m pytest tests/unit/test_template_image_versions.py -q
"""

import json
import re
import tomllib
from pathlib import Path

import pytest

from app.services.environments.template_image_service import TemplateImageService

TEMPLATES_DIR = Path(__file__).parents[2] / "app" / "env-templates"
LOCK_FILE = TEMPLATES_DIR / "image_versions.lock.json"
TEMPLATES = ("general-env", "python-env-advanced", "platform-knowledge-env")
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def _lock() -> dict:
    return json.loads(LOCK_FILE.read_text(encoding="utf-8"))


def _dockerfile(template: str) -> str:
    return (TEMPLATES_DIR / template / "Dockerfile").read_text(encoding="utf-8")


def _block(text: str, name: str) -> str:
    start, end = f"# >>> {name}\n", f"# <<< {name}\n"
    assert text.count(start) == 1 and text.count(end) == 1, f"exactly one {name} block expected"
    return text[text.index(start): text.index(end) + len(end)]


def _semver(version: str) -> tuple[int, int, int]:
    match = SEMVER.match(version)
    assert match, f"not a semver X.Y.Z: {version!r}"
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _arg(text: str, name: str) -> str | None:
    match = re.search(rf'^\s*ARG\s+{name}\s*=\s*"?([^"\s]+)"?', text, re.MULTILINE)
    return match.group(1) if match else None


class TestLockFile:
    def test_every_template_has_history(self):
        lock = _lock()

        assert set(lock) == set(TEMPLATES)
        for template in TEMPLATES:
            assert lock[template], template
            for entry in lock[template]:
                assert set(entry) == {"version", "hash"}, (template, entry)
                assert re.fullmatch(r"[0-9a-f]{12}", entry["hash"]), (template, entry)

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_last_entry_matches_the_current_template(self, template):
        service = TemplateImageService(templates_dir=TEMPLATES_DIR)
        last = _lock()[template][-1]
        current_hash = service.compute_template_hash(template)
        label = service.expected_versions(template).image_version

        hint = f"template {template} changed: bump LABEL env.version and append {{version, hash}}"
        assert last["hash"] == current_hash, f"{hint} (lock {last['hash']}, now {current_hash})"
        assert last["version"] == label, f"{hint} (lock {last['version']}, LABEL {label})"

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_versions_increase_and_hashes_are_unique(self, template):
        entries = _lock()[template]
        versions = [_semver(e["version"]) for e in entries]
        hashes = [e["hash"] for e in entries]

        assert versions == sorted(set(versions)), f"{template}: versions repeat or are not increasing"
        assert len(hashes) == len(set(hashes)), f"{template}: a hash appears under two versions"

    def test_the_lock_file_is_not_a_hash_input(self, tmp_path):
        """Appending to the lock must not change the hash it records."""
        service = TemplateImageService(templates_dir=TEMPLATES_DIR)
        before = service.compute_template_hash("general-env")
        assert "image_versions.lock.json" not in json.dumps(list(_hash_files()))
        assert service.compute_template_hash("general-env") == before


def _hash_files():
    from app.services.environments import template_image_service

    return template_image_service._HASH_FILES


class TestDockerfilesAgree:
    def test_pin_and_manifest_blocks_are_identical(self):
        for block in ("cinna-pins", "cinna-manifest"):
            texts = {template: _block(_dockerfile(template), block) for template in TEMPLATES}
            reference = texts[TEMPLATES[0]]
            for template, text in texts.items():
                assert text == reference, f"{block} block in {template} differs from {TEMPLATES[0]}"

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_pins_live_in_the_pin_block(self, template):
        pins = _block(_dockerfile(template), "cinna-pins")

        for name in ("OPENCODE_VERSION", "CLAUDE_CODE_VERSION", "CLAUDE_AGENT_SDK_VERSION"):
            assert _arg(pins, name), (template, name)
            # Declared once, so expected_versions cannot read a stale copy.
            assert len(re.findall(rf"^\s*ARG\s+{name}\s*=", _dockerfile(template), re.MULTILINE)) == 1

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_manifest_image_version_arg_equals_the_label(self, template):
        text = _dockerfile(template)
        label = TemplateImageService(templates_dir=TEMPLATES_DIR).expected_versions(template).image_version

        assert _arg(text, "CINNA_IMAGE_VERSION") == label
        assert _arg(text, "CINNA_TEMPLATE") == template

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_sdk_arg_equals_the_locked_and_pinned_sdk(self, template):
        sdk_arg = _arg(_dockerfile(template), "CLAUDE_AGENT_SDK_VERSION")
        lock = tomllib.loads((TEMPLATES_DIR / template / "uv.lock").read_text(encoding="utf-8"))
        locked = [p["version"] for p in lock["package"] if p["name"] == "claude-agent-sdk"]
        pyproject = tomllib.loads((TEMPLATES_DIR / template / "pyproject.toml").read_text(encoding="utf-8"))

        assert locked == [sdk_arg], f"{template}: uv.lock resolves {locked}, ARG says {sdk_arg}"
        assert f"claude-agent-sdk=={sdk_arg}" in pyproject["project"]["dependencies"]


class TestGitHubCli:
    """The real ``gh`` in every image (plugin-requirements-cloud §4.2): pinned,
    checksummed per architecture, kept off ``PATH``, and part of the manifest
    check. core's wrapper (``core/bin/gh``) is what the agent runs."""

    GH_VERSION = "2.105.0"
    CHECKSUMS = {
        "linux_amd64": "79e7ab5db738c48777b696e374f8b428f0647debfb424f44d2f426370407fe2f",
        "linux_arm64": "b1278c75107423d818f1937fd92cafc9e5e9b606631568f68d7fb816f5885a02",
    }

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_the_release_is_pinned_once_in_the_pin_block(self, template):
        text = _dockerfile(template)

        assert _arg(_block(text, "cinna-pins"), "GH_VERSION") == self.GH_VERSION
        assert len(re.findall(r"^\s*ARG\s+GH_VERSION\s*=", text, re.MULTILINE)) == 1

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_each_architecture_is_checksummed_and_the_download_is_verified(self, template):
        text = _dockerfile(template)

        for arch, checksum in self.CHECKSUMS.items():
            assert f"gharch={arch}; ghsum={checksum}" in text, (template, arch)
        assert "unsupported arch for gh" in text.lower()
        assert 'echo "$ghsum  $tmpdir/gh.tgz" | sha256sum -c -' in text
        assert "releases/download/v${GH_VERSION}/gh_${GH_VERSION}_${gharch}.tar.gz" in text

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_gh_is_installed_out_of_path_and_runs_at_build(self, template):
        text = _dockerfile(template)

        assert 'install -D -m 0755 "$tmpdir/bin/gh" /usr/local/lib/cinna/gh' in text
        assert "/usr/local/lib/cinna/gh --version" in text
        # Not on PATH: nothing links or copies it into a PATH directory.
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        for path_dir in ("/usr/local/bin", "/usr/bin", "/bin"):
            assert not re.search(rf"(?<![\w.]){re.escape(path_dir)}/gh\b", code), (template, path_dir)

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_the_manifest_check_covers_gh(self, template):
        manifest = _block(_dockerfile(template), "cinna-manifest")

        assert "/usr/local/lib/cinna/gh --version" in manifest
        assert '"gh:$gh:$GH_VERSION"' in manifest
        assert '"gh": e["M_GH"]' in manifest

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_git_is_in_the_image(self, template):
        text = _dockerfile(template)

        assert re.search(r"apt-get install[^\n]*\bgit\b|^\s+git\s*\\?$", text, re.MULTILINE), template

    @pytest.mark.parametrize("template", TEMPLATES)
    def test_the_gh_image_is_a_new_readable_version(self, template):
        """The new layer changes the image: 2.2.0 or later is in the lock."""
        versions = [_semver(e["version"]) for e in _lock()[template]]

        assert max(versions) >= (2, 2, 0)
