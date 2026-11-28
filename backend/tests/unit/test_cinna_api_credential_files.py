"""Unit tests: the container SDK's secret-file accessor (``file`` credentials).

``credentials.credential_file_path(name)`` / ``credential_file_bytes(name)`` in
``core/cinna_api/credentials.py`` resolve ``name`` against ``file`` entries only:
slot (``service_uri``), then credential ``id``, then ``credential_data.filename``.
Same import trap as tests/unit/test_cinna_api_credentials_slots.py: the real module
is reached through ``sys.modules`` after ``core.cinna_api`` is imported.

The API-observable payload is covered in
tests/api/credentials/test_file_credential_env_sync.py.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import core.cinna_api  # noqa: F401 (loads the shadowed credentials submodule)

credentials_module = sys.modules["core.cinna_api.credentials"]
CredentialMissing = credentials_module.CredentialMissing

ID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
ID_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch) -> Path:
    cred_dir = tmp_path / "credentials"
    cred_dir.mkdir()
    monkeypatch.setattr(credentials_module, "_CREDENTIALS_PATH", cred_dir / "credentials.json")
    return tmp_path


def _entry(cid: str, filename: str, *, service_uri=None, placeholder=False, on_disk=b"data",
           file_path: str | None = "auto") -> dict:
    data: dict = {"filename": filename}
    if file_path == "auto":
        file_path = f"credentials/files/{cid}/{filename}"
    if file_path is not None:
        data["file_path"] = file_path
    return {
        "id": cid, "name": f"cred-{cid[:4]}", "type": "file", "service_uri": service_uri,
        "is_placeholder": placeholder, "credential_data": {} if placeholder else data,
        "_on_disk": on_disk,
    }


def _install(workspace: Path, entries: list[dict]) -> None:
    out = []
    for e in entries:
        e = dict(e)
        content = e.pop("_on_disk")
        fp = (e["credential_data"] or {}).get("file_path")
        if content is not None and fp and fp.startswith("credentials/files/"):
            target = workspace / fp
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        out.append(e)
    (workspace / "credentials" / "credentials.json").write_text(json.dumps(out))


def _missing(name: str) -> CredentialMissing:
    with pytest.raises(CredentialMissing) as exc:
        credentials_module.credentials.credential_file_path(name)
    return exc.value


def test_resolves_by_slot_then_id_then_filename(workspace) -> None:
    _install(workspace, [
        _entry(ID_A, "a.txt", service_uri="my-slot", on_disk=b"A"),
        _entry(ID_B, "b.txt", on_disk=b"B"),
        _entry(ID_C, "c.txt", on_disk=b"C"),
    ])
    creds = credentials_module.credentials

    assert creds.credential_file_bytes("my-slot") == b"A"          # slot
    assert creds.credential_file_bytes(ID_B) == b"B"               # id
    assert creds.credential_file_bytes("c.txt") == b"C"            # filename
    path = Path(creds.credential_file_path("my-slot"))
    assert path == (workspace / "credentials" / "files" / ID_A / "a.txt").resolve()
    assert path.read_bytes() == b"A"


def test_slot_beats_id_beats_filename(workspace) -> None:
    # Entry A has slot == "x"; entry B has id == "x"; entry C has filename "x".
    _install(workspace, [
        _entry("x", "other.txt", on_disk=b"by-id"),
        _entry(ID_A, "x.txt", service_uri="x", on_disk=b"by-slot"),
        _entry(ID_C, "x", on_disk=b"by-filename"),
    ])
    creds = credentials_module.credentials
    assert creds.credential_file_bytes("x") == b"by-slot"

    _install(workspace, [
        _entry("x", "other.txt", on_disk=b"by-id"),
        _entry(ID_C, "x", on_disk=b"by-filename"),
    ])
    assert creds.credential_file_bytes("x") == b"by-id"


def test_ambiguous_match_names_the_candidate_ids(workspace) -> None:
    _install(workspace, [
        _entry(ID_A, "dup.txt", on_disk=b"A"),
        _entry(ID_B, "dup.txt", on_disk=b"B"),
    ])
    err = _missing("dup.txt")
    assert err.reason == "file_missing"
    assert set(err.candidate_ids) == {ID_A, ID_B}
    assert ID_A in str(err) and ID_B in str(err)
    assert "more than one secret file" in str(err)


def test_only_file_entries_are_candidates(workspace) -> None:
    entries = [_entry(ID_A, "a.txt", service_uri="slot", on_disk=b"A")]
    entries.append({
        "id": ID_B, "name": "tok", "type": "api_token", "service_uri": "other",
        "is_placeholder": False, "credential_data": {"filename": "a.txt"}, "_on_disk": None,
    })
    _install(workspace, entries)
    assert _missing("other").reason == "not_linked"
    assert _missing(ID_B).reason == "not_linked"
    assert credentials_module.credentials.credential_file_bytes("a.txt") == b"A"


def test_not_linked_and_not_configured(workspace) -> None:
    _install(workspace, [_entry(ID_A, "a.txt", service_uri="slot", placeholder=True, on_disk=None)])
    assert _missing("nothing-here").reason == "not_linked"
    err = _missing("slot")
    assert err.reason == "not_configured"
    assert "not filled in" in str(err)


def test_file_missing_when_the_file_is_not_on_disk(workspace) -> None:
    _install(workspace, [_entry(ID_A, "a.txt", service_uri="slot", on_disk=None)])
    err = _missing("slot")
    assert err.reason == "file_missing"
    assert err.candidate_ids == ()
    assert "not in the workspace" in str(err)
    with pytest.raises(CredentialMissing) as exc:
        credentials_module.credentials.credential_file_bytes("slot")
    assert exc.value.reason == "file_missing"


def test_file_path_outside_files_tree_is_file_missing(workspace) -> None:
    secret = workspace / "outside.txt"
    secret.write_bytes(b"outside")
    (workspace / "credentials" / "credentials.json").write_text(json.dumps([
        _entry(ID_A, "a.txt", service_uri="esc1", file_path="outside.txt") | {"_on_disk": None},
        _entry(ID_B, "b.txt", service_uri="esc2", file_path="credentials/files/../credentials.json") | {"_on_disk": None},
        _entry(ID_C, "c.txt", service_uri="esc3", file_path=None) | {"_on_disk": None},
    ]))
    for slot in ("esc1", "esc2", "esc3"):
        err = _missing(slot)
        assert err.reason == "file_missing", slot
        assert err.candidate_ids == ()
    with pytest.raises(CredentialMissing):
        credentials_module.credentials.credential_file_bytes("esc1")
