"""Marketplace connection check, ``POST /llm-plugins/marketplaces/check`` (T9).

Plan: docs/plans/plugin_credential_slots_plan.md §4. The single git seam is
``MarketplaceCheckService._probe(args, ssh_key_path) -> str``; it is replaced
by a scripted remote, so there is no network. A git failure is never an error
status: it is a coded problem in a 200 answer, some with a one-click ``fix``.

Scenarios:
  1. A healthy repository is ``ok`` and reports default branch and branches.
  2. One problem per code, with its fix where one exists.
  3. HTTPS with a key: SSH rewrite for github/gitlab/bitbucket only; both
     problems at once.
  4. ``no_marketplace_manifest`` per marketplace type.
  5. The ``id`` form: saved values fill the gaps, body fields win, nothing is
     saved.
  6. Validation and permissions: 422 without a URL, 403 for a normal user.
"""
from contextlib import contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import settings
from app.services.knowledge.git_operations import GitOperationError
from tests.utils.llm_plugin import create_marketplace, get_marketplace
from tests.utils.ssh_key import import_ssh_key

CHECK = f"{settings.API_V1_STR}/llm-plugins/marketplaces/check"
PROBE = "app.services.plugins.marketplace_check_service.MarketplaceCheckService._probe"

REPO = "https://example.com/team/plugins.git"
LISTING = (
    "ref: refs/heads/master\tHEAD\n"
    "aaa111\tHEAD\n"
    "aaa111\trefs/heads/master\n"
    "bbb222\trefs/heads/dev\n"
    "ccc333\trefs/tags/v1\n"
)
CLAUDE_TREE = ".claude-plugin/marketplace.json\nplugins/a/README.md\n"


class ScriptedRemote:
    """Fake ``_probe``: answers by git sub-command and records every call."""

    def __init__(self, *, listing=LISTING, tree=CLAUDE_TREE, fail=None):
        self.listing = listing
        self.tree = tree
        self.fail = fail or {}  # sub-command or "ls-remote:<url>" -> message
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args, ssh_key_path):
        self.calls.append((list(args), ssh_key_path))
        command = "ls-tree" if "ls-tree" in args else args[0]
        key = f"ls-remote:{args[-1]}" if command == "ls-remote" else command
        for candidate in (key, command):
            if candidate in self.fail:
                raise GitOperationError(self.fail[candidate])
        if command == "ls-remote":
            return self.listing
        if command == "ls-tree":
            return self.tree
        return ""

    def urls(self, command: str) -> list[str]:
        return [a[-1] for a, _ in self.calls if a[0] == command]


@contextmanager
def remote(**kwargs):
    scripted = ScriptedRemote(**kwargs)
    with patch(PROBE, side_effect=scripted):
        yield scripted


def check(client, headers, body, *, expected_status=200) -> dict:
    r = client.post(CHECK, headers=headers, json=body)
    assert r.status_code == expected_status, r.text
    return r.json()


def codes(result: dict) -> list[str]:
    return [p["code"] for p in result["problems"]]


def only_problem(result: dict) -> dict:
    assert len(result["problems"]) == 1, result["problems"]
    return result["problems"][0]


def test_healthy_repository_is_ok_and_lists_branches(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote():
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude"})

    assert result == {"ok": True, "problems": [], "default_branch": "master",
                      "branches": ["dev", "master"]}


def test_blank_branch_checks_the_default_branch(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote() as scripted:
        result = check(client, superuser_token_headers, {"url": REPO, "type": "claude"})

    assert result["ok"] is True
    clone = next(a for a, _ in scripted.calls if a[0] == "clone")
    assert clone[clone.index("--branch") + 1] == "master"


def test_missing_branch_offers_the_default_branch_as_fix(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote() as scripted:
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "main", "type": "claude"})

    assert result["ok"] is False
    problem = only_problem(result)
    assert problem["code"] == "branch_not_found"
    assert problem["message"] == "Branch 'main' does not exist in the repository."
    assert problem["fix"] == {"field": "git_branch", "value": "master",
                              "label": "Use 'master'"}
    assert result["default_branch"] == "master"
    assert result["branches"] == ["dev", "master"]
    assert "clone" not in [a[0] for a, _ in scripted.calls]  # manifest step skipped


def test_private_repository_without_key_over_https_is_auth_failed(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote(fail={"ls-remote": "fatal: could not read Username for 'https://x'"}):
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude"})

    problem = only_problem(result)
    assert problem["code"] == "auth_failed"
    assert problem["fix"] is None
    assert result["branches"] == []


def test_refused_key_is_named_in_auth_failed(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    key = import_ssh_key(client, superuser_token_headers, name="deploy-key-xyz")
    ssh_url = "git@example.com:team/plugins.git"
    with remote(fail={"ls-remote": "git@example.com: Permission denied (publickey)."}) as s:
        result = check(client, superuser_token_headers,
                       {"url": ssh_url, "git_branch": "master", "type": "claude",
                        "ssh_key_id": key["id"]})

    problem = only_problem(result)
    assert problem["code"] == "auth_failed"
    assert "deploy-key-xyz" in problem["message"]
    assert problem["fix"] is None
    assert s.calls[0][1] is not None  # the key file reached the probe


def test_public_repo_over_ssh_without_key_offers_https_form(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    ssh_url = "git@github.com:acme/plugins.git"
    with remote(fail={f"ls-remote:{ssh_url}": "git@github.com: Permission denied (publickey)."}):
        result = check(client, superuser_token_headers,
                       {"url": ssh_url, "git_branch": "master", "type": "claude"})

    problem = only_problem(result)
    assert problem["code"] == "public_repo_over_ssh"
    assert problem["fix"]["field"] == "url"
    assert problem["fix"]["value"] == "https://github.com/acme/plugins.git"
    assert result["branches"] == ["dev", "master"]


def test_private_repo_over_ssh_without_key_is_auth_failed(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    ssh_url = "git@github.com:acme/private.git"
    with remote(fail={"ls-remote": "Permission denied (publickey)."}):
        result = check(client, superuser_token_headers,
                       {"url": ssh_url, "git_branch": "master", "type": "claude"})

    problem = only_problem(result)
    assert problem["code"] == "auth_failed"
    assert "private" in problem["message"]


def test_unknown_repository_is_repo_not_found(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote(fail={"ls-remote": "ERROR: Repository not found."}):
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude"})

    assert codes(result) == ["repo_not_found"]
    assert result["ok"] is False


def test_slow_git_server_is_timeout(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote(fail={"ls-remote": "git ls-remote timed out after 20s"}):
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude"})

    assert codes(result) == ["timeout"]


def test_unrecognised_git_failure_is_unreachable(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote(fail={"ls-remote": "fatal: unable to access: Could not resolve host"}):
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude"})

    assert codes(result) == ["unreachable"]


def test_not_a_git_address_is_unreachable_without_probing(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote() as scripted:
        result = check(client, superuser_token_headers,
                       {"url": "not a url", "type": "claude"})

    assert codes(result) == ["unreachable"]
    assert scripted.calls == []


def test_unknown_ssh_key_is_ssh_key_not_found_without_probing(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote() as scripted:
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude",
                        "ssh_key_id": "00000000-0000-4000-8000-000000000000"})

    assert codes(result) == ["ssh_key_not_found"]
    assert scripted.calls == []


def test_another_users_ssh_key_is_ssh_key_not_found(
    client: TestClient,
    superuser_token_headers: dict[str, str],
    normal_user_token_headers: dict[str, str],
) -> None:
    key = import_ssh_key(client, normal_user_token_headers)
    with remote() as scripted:
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude",
                        "ssh_key_id": key["id"]})

    assert codes(result) == ["ssh_key_not_found"]
    assert scripted.calls == []


def test_https_address_with_key_offers_ssh_rewrite_for_known_hosts(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    key = import_ssh_key(client, superuser_token_headers)
    expected = {
        "https://github.com/acme/plugins.git": "git@github.com:acme/plugins.git",
        "https://gitlab.com/acme/plugins": "git@gitlab.com:acme/plugins.git",
        "https://bitbucket.org/acme/plugins.git": "git@bitbucket.org:acme/plugins.git",
    }
    for https_url, ssh_url in expected.items():
        with remote() as scripted:
            result = check(client, superuser_token_headers,
                           {"url": https_url, "git_branch": "master", "type": "claude",
                            "ssh_key_id": key["id"]})
        problem = only_problem(result)
        assert problem["code"] == "https_with_ssh_key", https_url
        assert problem["fix"] == {"field": "url", "value": ssh_url,
                                  "label": "Use the SSH address"}
        assert scripted.urls("ls-remote") == [ssh_url]  # probed the address sync uses


def test_https_address_with_key_on_other_host_has_no_rewrite_problem(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    key = import_ssh_key(client, superuser_token_headers)
    with remote():
        result = check(client, superuser_token_headers,
                       {"url": REPO, "git_branch": "master", "type": "claude",
                        "ssh_key_id": key["id"]})

    assert result["ok"] is True


def test_https_with_key_and_missing_branch_reports_both_problems(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    key = import_ssh_key(client, superuser_token_headers)
    result_url = "https://github.com/acme/plugins.git"
    with remote():
        result = check(client, superuser_token_headers,
                       {"url": result_url, "git_branch": "main", "type": "claude",
                        "ssh_key_id": key["id"]})

    assert result["ok"] is False
    assert codes(result) == ["https_with_ssh_key", "branch_not_found"]
    fixes = {p["code"]: p["fix"] for p in result["problems"]}
    assert fixes["https_with_ssh_key"]["value"] == "git@github.com:acme/plugins.git"
    assert fixes["branch_not_found"]["value"] == "master"


def test_missing_catalog_file_is_no_marketplace_manifest_per_type(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    cases = [
        # (type, tree that satisfies it, tree that does not)
        ("claude", ".claude-plugin/marketplace.json\n", ".agents/plugins/marketplace.json\n"),
        ("codex", ".agents/plugins/marketplace.json\n", ".claude-plugin/marketplace.json\n"),
        ("skills", "skills/pdf/SKILL.md\n", "docs/readme.md\n"),
        ("skills", "pdf/SKILL.md\n", "a/b/c/SKILL.md\n"),
    ]
    for marketplace_type, good, bad in cases:
        body = {"url": REPO, "git_branch": "master", "type": marketplace_type}
        with remote(tree=good):
            assert check(client, superuser_token_headers, body)["ok"] is True, marketplace_type
        with remote(tree=bad):
            result = check(client, superuser_token_headers, body)
        problem = only_problem(result)
        assert problem["code"] == "no_marketplace_manifest", marketplace_type
        assert "master" in problem["message"]
        assert problem["fix"] is None


def test_check_by_id_uses_saved_values_and_saves_nothing(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    saved = create_marketplace(client, superuser_token_headers, url=REPO)
    assert saved["git_branch"] == "main"

    with remote() as scripted:
        result = check(client, superuser_token_headers, {"id": saved["id"]})

    assert codes(result) == ["branch_not_found"]  # saved branch 'main' is not there
    assert scripted.urls("ls-remote") == [REPO]
    assert get_marketplace(client, superuser_token_headers, saved["id"])["git_branch"] == "main"


def test_check_by_id_body_fields_win_over_saved_values(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    saved = create_marketplace(client, superuser_token_headers, url=REPO)

    with remote():
        result = check(client, superuser_token_headers,
                       {"id": saved["id"], "git_branch": "dev"})

    assert result["ok"] is True
    row = get_marketplace(client, superuser_token_headers, saved["id"])
    assert row["git_branch"] == "main"  # the check never saves
    assert row["url"] == REPO


def test_check_by_id_null_ssh_key_counts_as_an_edit(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    key = import_ssh_key(client, superuser_token_headers)
    saved = create_marketplace(client, superuser_token_headers,
                               url="https://github.com/acme/plugins.git")
    r = client.put(f"{settings.API_V1_STR}/llm-plugins/marketplaces/{saved['id']}",
                   headers=superuser_token_headers, json={"ssh_key_id": key["id"]})
    assert r.status_code == 200, r.text

    with remote():
        with_saved_key = check(client, superuser_token_headers,
                               {"id": saved["id"], "git_branch": "master"})
        key_removed = check(client, superuser_token_headers,
                            {"id": saved["id"], "git_branch": "master", "ssh_key_id": None})

    assert codes(with_saved_key) == ["https_with_ssh_key"]
    assert key_removed["ok"] is True


def test_check_by_unknown_id_is_404(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    with remote():
        r = client.post(CHECK, headers=superuser_token_headers,
                        json={"id": "00000000-0000-4000-8000-000000000000"})

    assert r.status_code == 404, r.text


def test_check_by_id_empty_branch_checks_the_remote_default_and_null_the_saved(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    saved = create_marketplace(client, superuser_token_headers, url=REPO)
    assert saved["git_branch"] == "main"

    with remote():
        default = check(client, superuser_token_headers,
                        {"id": saved["id"], "git_branch": ""})
        saved_branch = check(client, superuser_token_headers,
                             {"id": saved["id"], "git_branch": None})

    assert default["ok"] is True
    assert "branch_not_found" not in codes(default)
    assert codes(saved_branch) == ["branch_not_found"]
    assert get_marketplace(client, superuser_token_headers, saved["id"])["git_branch"] == "main"


def test_check_without_url_is_422_url_required(
    client: TestClient, superuser_token_headers: dict[str, str]
) -> None:
    for body in ({}, {"url": "   "}, {"git_branch": "main"}):
        r = client.post(CHECK, headers=superuser_token_headers, json=body)
        assert r.status_code == 422, body
        assert r.json()["detail"] == {"code": "url_required"}


def test_check_is_superuser_only(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    with remote() as scripted:
        r = client.post(CHECK, headers=normal_user_token_headers, json={"url": REPO})

    assert r.status_code == 403
    assert scripted.calls == []


def test_check_requires_authentication(client: TestClient) -> None:
    r = client.post(CHECK, json={"url": REPO})

    assert r.status_code == 401
