"""The workspace:sync command: what it runs, in which order, and what it says.

The service is stubbed: tests/unit/services/test_workspace_sync.py covers
what git and the forge answer.
"""

import pytest

from splent_cli.commands.workspace.workspace_sync import workspace_sync
from splent_cli.services import workspace_sync as ws


@pytest.fixture
def sync(workspace, monkeypatch):
    """A workspace with a framework, a feature and the CLI checked out."""
    for name in ("splent_cli", "splent_framework", "splent_feature_auth"):
        (workspace / name / ".git").mkdir(parents=True)
    # What each checkout is comes from its content.
    for name in ("splent_cli", "splent_framework"):
        (workspace / name / "pyproject.toml").write_text(
            f'[project]\nname = "{name}"\n'
        )
    (workspace / "splent_feature_auth" / "pyproject.toml").write_text(
        "[tool.splent.contract]\n"
    )
    (
        workspace / "splent_feature_auth" / "src" / "splent_io" / "splent_feature_auth"
    ).mkdir(parents=True)
    calls = {"update": [], "clone": [], "orgs": []}

    def update_repo(path, kind, *, dry_run=False):
        calls["update"].append(path.name)
        outcome = ws.WOULD_UPDATE if dry_run else ws.UPDATED
        return ws.Result(path.name, kind, outcome, old="a", new="b", commits=2)

    def clone_repo(root, item, *, dry_run=False):
        calls["clone"].append(item.name)
        return ws.Result(item.name, item.kind, ws.WOULD_CLONE if dry_run else ws.CLONED)

    def org_repos(org, index, *, jobs=8, problems):
        calls["orgs"].append(org)
        return [ws.Missing("diversolab_app", ws.KIND_PRODUCT, f"{org}/diversolab_app")]

    index = {
        "schema": 1,
        "features": [
            {"repo": "splent_feature_auth", "ref": "splent-io/splent_feature_auth"},
            {"repo": "splent_feature_notes", "ref": "splent-io/splent_feature_notes"},
        ],
        "spls": [],
    }
    monkeypatch.setattr(ws, "update_repo", update_repo)
    monkeypatch.setattr(ws, "clone_repo", clone_repo)
    monkeypatch.setattr(ws, "org_repos", org_repos)
    monkeypatch.setattr(ws, "load_index", lambda root: (index, "url"))
    monkeypatch.delenv("SPLENT_DEFAULT_ORG", raising=False)
    return calls


def test_updates_everything_with_the_cli_last_and_clones_what_is_missing(runner, sync):
    result = runner.invoke(workspace_sync, [])

    assert result.exit_code == 0, result.output
    assert sync["update"][-1] == "splent_cli"
    assert sorted(sync["update"]) == [
        "splent_cli",
        "splent_feature_auth",
        "splent_framework",
    ]
    assert sync["clone"] == ["splent_feature_notes", "diversolab_app"]
    assert sync["orgs"] == ["splent-io"]
    assert "3 updated, 2 cloned" in result.output


def test_a_dry_run_reports_without_changing(runner, sync):
    result = runner.invoke(workspace_sync, ["--dry-run"])

    assert result.exit_code == 0, result.output
    assert "3 behind, 2 missing" in result.output


def test_no_clone_only_updates(runner, sync):
    result = runner.invoke(workspace_sync, ["--no-clone"])

    assert result.exit_code == 0, result.output
    assert sync["clone"] == [] and sync["orgs"] == []


def test_no_pull_only_clones(runner, sync):
    result = runner.invoke(workspace_sync, ["--no-pull"])

    assert result.exit_code == 0, result.output
    assert sync["update"] == []
    assert sync["clone"] == ["splent_feature_notes", "diversolab_app"]


def test_both_opt_outs_together_are_refused(runner, sync):
    result = runner.invoke(workspace_sync, ["--no-clone", "--no-pull"])

    assert result.exit_code == 2


def test_only_limits_both_halves_to_a_kind(runner, sync):
    result = runner.invoke(workspace_sync, ["--only", "feature"])

    assert result.exit_code == 0, result.output
    assert sync["update"] == ["splent_feature_auth"]
    assert sync["clone"] == ["splent_feature_notes"]
    assert sync["orgs"] == []


def test_org_replaces_the_default_organisation(runner, sync):
    runner.invoke(workspace_sync, ["--org", "acme", "--org", "splent-io"])

    assert sync["orgs"] == ["acme", "splent-io"]


def test_a_failure_makes_the_command_fail(runner, sync, monkeypatch):
    monkeypatch.setattr(
        ws,
        "update_repo",
        lambda path, kind, dry_run=False: ws.Result(
            path.name, kind, ws.FAILED, "fetch failed: unreachable"
        ),
    )

    result = runner.invoke(workspace_sync, ["--no-clone"])

    assert result.exit_code == 1
    assert "fetch failed: unreachable" in result.output


def test_a_skipped_checkout_is_reported_but_not_a_failure(runner, sync, monkeypatch):
    monkeypatch.setattr(
        ws,
        "update_repo",
        lambda path, kind, dry_run=False: ws.Result(
            path.name, kind, ws.DIRTY, "uncommitted changes"
        ),
    )

    result = runner.invoke(workspace_sync, ["--no-clone"])

    assert result.exit_code == 0
    assert "3 skipped" in result.output


def test_a_gone_checkout_says_what_to_do_and_is_not_a_failure(
    runner, sync, monkeypatch
):
    def update_repo(path, kind, *, dry_run=False):
        if path.name == "splent_feature_auth":
            return ws.Result(path.name, kind, ws.GONE, "the forge has no it")
        return ws.Result(path.name, kind, ws.CURRENT)

    monkeypatch.setattr(ws, "update_repo", update_repo)

    result = runner.invoke(workspace_sync, ["--no-clone"])

    assert result.exit_code == 0, result.output
    assert "gone" in result.output and "the forge has no it" in result.output
    assert "1 gone, 0 failed" in result.output
    assert "1 checkout(s) point at a repository the forge no longer has" in (
        result.output
    )
    assert "    splent_feature_auth" in result.output
    assert "move it out of the workspace root" in result.output


def test_without_gone_checkouts_nothing_is_said_about_them(runner, sync):
    result = runner.invoke(workspace_sync, ["--no-clone"])

    assert "forge no longer has" not in result.output
    assert " gone, " not in result.output


def test_without_an_index_the_clone_half_says_what_it_skipped(
    runner, sync, monkeypatch
):
    monkeypatch.setattr(ws, "load_index", lambda root: (None, ""))

    result = runner.invoke(workspace_sync, ["--no-pull"])

    assert result.exit_code == 0, result.output
    assert sync["clone"] == ["diversolab_app"]
    assert "no marketplace index" in result.output


def test_a_toolchain_dependency_change_prints_how_to_reinstall(
    runner, sync, monkeypatch
):
    def update_repo(path, kind, *, dry_run=False):
        return ws.Result(
            path.name, kind, ws.UPDATED, commits=1, changed=("pyproject.toml",)
        )

    monkeypatch.setattr(ws, "update_repo", update_repo)

    result = runner.invoke(workspace_sync, ["--no-clone"])

    assert "splent_framework and splent_cli changed dependencies" in result.output
    assert "uv pip install" in result.output
