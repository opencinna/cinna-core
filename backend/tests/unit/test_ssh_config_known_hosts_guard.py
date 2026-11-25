"""Unit tests: update_ssh_keys never clobbers a user's ~/.ssh/config or known_hosts.

HOME points at a per-test temp dir (autouse ``isolated_home`` in tests/unit/conftest.py).
"""
from __future__ import annotations

import os
from pathlib import Path

from core.server.agent_env_service import (
    _CINNA_MANAGED_HEADER,
    _KNOWN_HOSTS_SEED,
    AgentEnvService,
)

CID = "22222222-2222-2222-2222-222222222222"
KEY = {
    "credential_id": CID,
    "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----",
    "public_key": "ssh-ed25519 AAAA test",
    "host_aliases": ["*"],
}


def _sync(tmp_path: Path) -> list[str]:
    return AgentEnvService(str(tmp_path / "workspace")).update_ssh_keys([KEY])


def test_home_is_isolated(isolated_home):
    assert Path(os.path.expanduser("~")) == isolated_home


def test_user_authored_config_survives_sync(tmp_path, isolated_home):
    ssh = isolated_home / ".ssh"
    ssh.mkdir()
    user_config = "Host myserver\n    HostName 10.0.0.1\n    User me\n"
    (ssh / "config").write_text(user_config)

    updated = _sync(tmp_path)

    assert (ssh / "config").read_text() == user_config
    assert ".ssh/config" not in updated
    # Keys are still materialized.
    assert (ssh / f"id_{CID}").exists()
    assert (ssh / f"id_{CID}.pub").exists()


def test_cinna_managed_config_is_regenerated(tmp_path, isolated_home):
    ssh = isolated_home / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text(f"{_CINNA_MANAGED_HEADER}\nHost stale\n")

    updated = _sync(tmp_path)

    content = (ssh / "config").read_text()
    assert content.startswith(_CINNA_MANAGED_HEADER + "\n")
    assert "Host stale" not in content
    assert f"IdentityFile ~/.ssh/id_{CID}" in content
    assert ".ssh/config" in updated


def test_absent_config_is_created(tmp_path, isolated_home):
    updated = _sync(tmp_path)

    config = isolated_home / ".ssh" / "config"
    assert config.read_text().startswith(_CINNA_MANAGED_HEADER + "\n")
    assert f"IdentityFile ~/.ssh/id_{CID}" in config.read_text()
    assert ".ssh/config" in updated


def test_orphans_are_reconciled_even_when_config_is_user_authored(tmp_path, isolated_home):
    ssh = isolated_home / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text("Host mine\n")
    orphan = ssh / "id_33333333-3333-3333-3333-333333333333"
    orphan.write_text("old")

    _sync(tmp_path)

    assert not orphan.exists()
    assert (ssh / "config").read_text() == "Host mine\n"


def test_existing_known_hosts_without_github_keeps_lines_and_gains_seed(tmp_path, isolated_home):
    ssh = isolated_home / ".ssh"
    ssh.mkdir()
    user_line = "example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIUserKey"
    (ssh / "known_hosts").write_text(user_line)  # no trailing newline

    updated = _sync(tmp_path)

    lines = (ssh / "known_hosts").read_text().splitlines()
    assert lines[0] == user_line
    seed_entries = [ln for ln in _KNOWN_HOSTS_SEED.splitlines() if ln and not ln.startswith("#")]
    for entry in seed_entries:
        assert entry in lines
    assert ".ssh/known_hosts" in updated


def test_known_hosts_with_full_seed_is_not_touched(tmp_path, isolated_home):
    ssh = isolated_home / ".ssh"
    ssh.mkdir()
    content = _KNOWN_HOSTS_SEED + "example.com ssh-ed25519 AAAAuser\n"
    (ssh / "known_hosts").write_text(content)

    updated = _sync(tmp_path)

    assert (ssh / "known_hosts").read_text() == content
    assert ".ssh/known_hosts" not in updated


def test_absent_known_hosts_is_created_from_seed(tmp_path, isolated_home):
    _sync(tmp_path)
    assert (isolated_home / ".ssh" / "known_hosts").read_text() == _KNOWN_HOSTS_SEED
