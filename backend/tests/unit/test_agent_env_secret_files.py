"""Unit tests: ``AgentEnvService.update_secret_files`` / ``update_credentials`` (file credentials).

Files land under ``credentials/files/<id>/<filename>`` (dirs 0700, file 0600) and
the directory is reconciled on every sync. HOME is isolated per test by the autouse
``isolated_home`` fixture in tests/unit/conftest.py, because ``update_credentials``
also runs ``update_ssh_keys`` (writes under ``$HOME/.ssh``). The API-observable
payload is covered in tests/api/credentials/test_file_credential_env_sync.py.
"""
from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path

import pytest

from core.server.agent_env_service import AgentEnvService

ID1 = "11111111-1111-1111-1111-111111111111"
ID2 = "22222222-2222-2222-2222-222222222222"
ID3 = "33333333-3333-3333-3333-333333333333"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _entry(cid: str, filename: str, data: bytes = b"secret") -> dict:
    return {"credential_id": cid, "filename": filename, "content_base64": _b64(data)}


@pytest.fixture
def service(tmp_path: Path) -> AgentEnvService:
    return AgentEnvService(str(tmp_path / "workspace"))


def _files(service: AgentEnvService) -> Path:
    return service.credentials_dir / "files"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_writes_files_with_private_modes_and_exact_bytes(service) -> None:
    data = bytes(range(256))
    updated = service.update_secret_files([_entry(ID1, "key.bin", data)])

    target = _files(service) / ID1 / "key.bin"
    assert target.read_bytes() == data
    assert _mode(target) == 0o600
    assert _mode(_files(service) / ID1) == 0o700
    assert _mode(_files(service)) == 0o700
    assert f"files/{ID1}/key.bin" in updated


def test_stale_id_dir_and_renamed_file_are_removed(service) -> None:
    service.update_secret_files([_entry(ID1, "a.txt"), _entry(ID2, "b.txt")])
    assert (_files(service) / ID2 / "b.txt").exists()

    # ID2 unlinked, ID1 renamed
    updated = service.update_secret_files([_entry(ID1, "renamed.txt", b"new")])

    assert not (_files(service) / ID2).exists()
    assert not (_files(service) / ID1 / "a.txt").exists()
    assert (_files(service) / ID1 / "renamed.txt").read_bytes() == b"new"
    assert any(p.startswith(f"files/{ID2}") for p in updated)

    # Empty list reconciles everything away
    service.update_secret_files([])
    assert list(_files(service).iterdir()) == []


def test_foreign_files_inside_a_written_id_dir_are_swept(service) -> None:
    service.update_secret_files([_entry(ID1, "a.txt")])
    stray = _files(service) / ID1 / "stray.txt"
    stray.write_text("x")
    (_files(service) / "not-an-id.txt").write_text("x")

    service.update_secret_files([_entry(ID1, "a.txt")])

    assert not stray.exists()
    assert not (_files(service) / "not-an-id.txt").exists()
    assert (_files(service) / ID1 / "a.txt").exists()


def test_service_account_sweep_removes_orphan_json_but_leaves_files_tree(service) -> None:
    sa_orphan = service.credentials_dir / f"{ID3}.json"
    service.credentials_dir.mkdir(parents=True, exist_ok=True)
    sa_orphan.write_text("{}")

    service.update_credentials(
        [], "readme", secret_files=[_entry(ID1, "config.json", b"{}")]
    )

    assert not sa_orphan.exists()
    assert (_files(service) / ID1 / "config.json").read_bytes() == b"{}"
    assert (service.credentials_dir / "credentials.json").exists()


def test_invalid_entries_are_skipped_and_valid_ones_still_written(service) -> None:
    bad = [
        _entry("../escape", "a.txt"),
        _entry("ABCDEF00-1111-1111-1111-111111111111", "a.txt"),  # not lowercase
        _entry(ID2, "../evil"),
        _entry(ID2, "a/b"),
        _entry(ID2, "."),
        _entry(ID2, ".."),
        _entry(ID2, ""),
        {"credential_id": ID2, "filename": "ok.txt", "content_base64": "!!!notbase64"},
        {"credential_id": ID2, "filename": "ok.txt"},
        "not a dict",
    ]
    good = _entry(ID3, "good.txt", b"good")

    service.update_secret_files([*bad, good])

    assert [p.name for p in _files(service).iterdir()] == [ID3]
    assert (_files(service) / ID3 / "good.txt").read_bytes() == b"good"
    assert not (service.credentials_dir.parent / "evil").exists()


def test_files_as_symlink_writes_and_removes_nothing_outside(service, tmp_path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    keep = outside / "keep.txt"
    keep.write_text("keep")
    service.credentials_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, _files(service))

    updated = service.update_secret_files([_entry(ID1, "a.txt")])

    assert updated == []
    assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]
    assert keep.read_text() == "keep"
    assert _files(service).is_symlink()


def test_files_as_regular_file_is_refused_and_left_alone(service) -> None:
    service.credentials_dir.mkdir(parents=True, exist_ok=True)
    _files(service).write_text("i am a file")

    assert service.update_secret_files([_entry(ID1, "a.txt")]) == []
    assert _files(service).read_text() == "i am a file"


def test_symlink_inside_files_is_unlinked_not_followed(service, tmp_path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    service.update_secret_files([])
    os.symlink(outside, _files(service) / ID2)

    service.update_secret_files([])

    assert not (_files(service) / ID2).exists() and not (_files(service) / ID2).is_symlink()
    assert (outside / "keep.txt").read_text() == "keep"


def test_rename_keeps_both_files_at_the_credentials_json_replace_then_sweeps_old(
    service, monkeypatch
) -> None:
    """Observed on disk at the moment credentials.json is replaced."""
    old = _files(service) / ID1 / "old.pem"
    new = _files(service) / ID1 / "new.pem"
    entry = {"id": ID1, "type": "file"}
    service.update_credentials(
        [{**entry, "credential_data": {"file_path": f"credentials/files/{ID1}/old.pem"}}],
        "readme",
        secret_files=[_entry(ID1, "old.pem", b"old")],
    )
    assert old.exists() and not new.exists()

    seen: dict = {}
    real_replace = os.replace

    def spy_replace(src, dst, *a, **kw):
        if Path(dst).name == "credentials.json":
            seen["old"] = old.exists()
            seen["new"] = new.exists()
            seen["json_before"] = json.loads(Path(dst).read_text())
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", spy_replace)

    service.update_credentials(
        [{**entry, "credential_data": {"file_path": f"credentials/files/{ID1}/new.pem"}}],
        "readme",
        secret_files=[_entry(ID1, "new.pem", b"new")],
    )

    assert seen["old"] is True and seen["new"] is True
    assert seen["json_before"][0]["credential_data"]["file_path"].endswith("old.pem")
    assert not old.exists()
    assert new.read_bytes() == b"new"
    written = json.loads((service.credentials_dir / "credentials.json").read_text())
    assert written[0]["credential_data"]["file_path"].endswith("new.pem")


def test_first_sync_writes_the_secret_file_before_credentials_json_exists(
    service, monkeypatch
) -> None:
    seen: dict = {}
    real_replace = os.replace

    def spy_replace(src, dst, *a, **kw):
        if Path(dst).name == "credentials.json":
            seen["file"] = (_files(service) / ID1 / "a.txt").exists()
            seen["json_exists"] = Path(dst).exists()
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", spy_replace)
    service.update_credentials(
        [{"id": ID1, "type": "file", "credential_data": {"file_path": f"credentials/files/{ID1}/a.txt"}}],
        "readme",
        secret_files=[_entry(ID1, "a.txt")],
    )
    assert seen == {"file": True, "json_exists": False}
    written = json.loads((service.credentials_dir / "credentials.json").read_text())
    assert written[0]["id"] == ID1
