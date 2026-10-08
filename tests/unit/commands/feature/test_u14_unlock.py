"""feature:unlock exits 1 when a conversion fails, and ensure_git_main only
touches a directory that is a git repository of its own.

Git runs for real against local repositories under tmp_path (file:// URLs),
so no network is used. Pip, webpack and the forge are stubbed.
"""

import os
import subprocess
import tomllib

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_unlock as module
from splent_cli.utils.manifest import set_feature_state

NOTES = "splent_feature_notes"
NGINX = "splent_feature_nginx"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture(autouse=True)
def git_identity(monkeypatch, tmp_path):
    """Commits need an identity; no user config leaks in or out."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _upstream(root, ns="splent-io", name=NOTES):
    """A repository with two commits on main and a v1.0.0 tag on the first."""
    repo = root / "forge" / ns / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("1")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    _git(repo, "tag", "v1.0.0")
    (repo / "a.txt").write_text("2")
    _git(repo, "commit", "-q", "-am", "two")
    return repo


def _serve(monkeypatch, repo):
    from splent_cli.utils import git_url

    monkeypatch.setattr(
        git_url, "build_git_url", lambda *a, **k: (f"file://{repo}", "file")
    )


# ---------------------------------------------------------------------------
# ensure_git_main
# ---------------------------------------------------------------------------


class TestEnsureGitMain:
    def test_a_shallow_tag_checkout_ends_on_a_full_main(self, tmp_path, monkeypatch):
        upstream = _upstream(tmp_path)
        _serve(monkeypatch, upstream)
        work = tmp_path / "ws" / NOTES
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--depth",
                "1",
                "--branch",
                "v1.0.0",
                f"file://{upstream}",
                str(work),
            ],
            check=True,
            capture_output=True,
        )
        assert _git(work, "rev-parse", "--is-shallow-repository") == "true"

        module.ensure_git_main(str(work), "splent-io", NOTES)

        assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert _git(work, "rev-parse", "--is-shallow-repository") == "false"
        assert _git(work, "rev-parse", "HEAD") == _git(upstream, "rev-parse", "HEAD")
        assert (
            _git(work, "config", "remote.origin.fetch")
            == "+refs/heads/*:refs/remotes/origin/*"
        )

    def test_a_directory_inside_another_repo_is_refused(self, tmp_path, monkeypatch):
        """git -C on a directory without .git works on the enclosing repo."""
        upstream = _upstream(tmp_path)
        _serve(monkeypatch, upstream)
        outer = tmp_path / "outer"
        outer.mkdir()
        _git(outer, "init", "-q", "-b", "work")
        _git(outer, "remote", "add", "origin", "git@example.com:me/outer.git")
        inner = outer / NOTES
        inner.mkdir()

        with pytest.raises(click.ClickException) as exc:
            module.ensure_git_main(str(inner), "splent-io", NOTES)

        assert "not a git repository of its own" in exc.value.format_message()
        assert _git(outer, "remote", "get-url", "origin") == (
            "git@example.com:me/outer.git"
        )
        assert _git(outer, "symbolic-ref", "--short", "HEAD") == "work"
        assert _git(outer, "config", "--get-all", "remote.origin.fetch") == (
            "+refs/heads/*:refs/remotes/origin/*"
        )

    def test_a_directory_outside_any_repo_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        plain = tmp_path / NOTES
        plain.mkdir()

        with pytest.raises(click.ClickException):
            module.ensure_git_main(str(plain), "splent-io", NOTES)

    def test_an_origin_in_another_namespace_is_reported(
        self, tmp_path, monkeypatch, capsys
    ):
        upstream = _upstream(tmp_path)
        _serve(monkeypatch, upstream)
        work = tmp_path / "ws" / NOTES
        subprocess.run(
            ["git", "clone", "-q", f"file://{upstream}", str(work)],
            check=True,
            capture_output=True,
        )
        _git(work, "remote", "set-url", "origin", f"git@example.com:alice/{NOTES}.git")

        module.ensure_git_main(str(work), "splent-io", NOTES)

        out = capsys.readouterr().out
        assert f"alice/{NOTES}" in out
        assert _git(work, "remote", "get-url", "origin") == f"file://{upstream}"

    def test_a_token_in_the_old_origin_is_not_printed(
        self, tmp_path, monkeypatch, capsys
    ):
        """Older CLIs embedded the token in HTTPS origins."""
        upstream = _upstream(tmp_path)
        _serve(monkeypatch, upstream)
        work = tmp_path / "ws" / NOTES
        subprocess.run(
            ["git", "clone", "-q", f"file://{upstream}", str(work)],
            check=True,
            capture_output=True,
        )
        _git(
            work,
            "remote",
            "set-url",
            "origin",
            f"https://alice:s3cr3t-token@example.com/alice/{NOTES}.git",
        )

        module.ensure_git_main(str(work), "splent-io", NOTES)

        out = capsys.readouterr().out
        assert f"https://example.com/alice/{NOTES}.git" in out
        assert "s3cr3t-token" not in out
        assert "alice:" not in out

    def test_an_origin_in_the_same_namespace_is_not_reported(
        self, tmp_path, monkeypatch, capsys
    ):
        upstream = _upstream(tmp_path)
        _serve(monkeypatch, upstream)
        work = tmp_path / "ws" / NOTES
        subprocess.run(
            ["git", "clone", "-q", f"file://{upstream}", str(work)],
            check=True,
            capture_output=True,
        )
        _git(work, "remote", "set-url", "origin", f"git@old.host:splent_io/{NOTES}")

        module.ensure_git_main(str(work), "splent-io", NOTES)

        assert "origin" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Exit codes
# ---------------------------------------------------------------------------


def _pinned_product(workspace, features, snapshots):
    for name in snapshots:
        snap = workspace / ".splent_cache" / "features" / "splent_io" / f"{name}@v1.0.0"
        snap.mkdir(parents=True)
        (snap / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    (workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n[tool.splent]\n'
        "features = [" + ", ".join(f'"splent_io/{n}@v1.0.0"' for n in features) + "]\n"
    )
    for name in features:
        set_feature_state(
            str(workspace / "test_app"),
            "test_app",
            f"splent_io/{name}@v1.0.0",
            "installed",
            namespace="splent_io",
            name=name,
            version="v1.0.0",
            mode="pinned",
        )


def _features(workspace):
    text = (workspace / "test_app" / "pyproject.toml").read_text()
    return tomllib.loads(text)["tool"]["splent"]["features"]


@pytest.fixture
def stubbed(monkeypatch):
    monkeypatch.setattr(module, "_hot_reinstall", lambda *a, **k: None)
    monkeypatch.setattr(module, "_compile_assets", lambda *a, **k: None)
    monkeypatch.setattr(module, "_warn_no_push_access", lambda *a, **k: None)
    synced = []

    from splent_cli.commands.product import product_resolve, product_restart

    @click.command()
    @click.option("--force", is_flag=True)
    def fake_sync(force):
        synced.append("resolve")

    @click.command()
    @click.option("--env-dev", "env_dev", is_flag=True)
    @click.option("--env-prod", "env_prod", is_flag=True)
    @click.option("--full", is_flag=True)
    def fake_restart(env_dev, env_prod, full):
        synced.append("restart")

    monkeypatch.setattr(product_resolve, "product_sync", fake_sync)
    monkeypatch.setattr(product_restart, "product_restart", fake_restart)
    return synced


class TestExitCodes:
    def test_a_missing_snapshot_exits_1(self, runner, product_workspace, stubbed):
        _pinned_product(product_workspace, [NOTES], snapshots=[])

        result = runner.invoke(module.feature_edit, [NOTES])

        assert result.exit_code == 1
        assert "cached version not found" in result.output
        assert _features(product_workspace) == [f"splent_io/{NOTES}@v1.0.0"]

    def test_a_git_failure_exits_1_and_rolls_back(
        self, runner, product_workspace, stubbed, monkeypatch
    ):
        _pinned_product(product_workspace, [NOTES], snapshots=[NOTES])

        def broken(*a, **k):
            raise click.ClickException("fetch failed")

        monkeypatch.setattr(module, "ensure_git_main", broken)

        result = runner.invoke(module.feature_edit, [NOTES])

        assert result.exit_code == 1
        assert "git setup failed" in result.output
        assert not (product_workspace / NOTES).exists()
        assert _features(product_workspace) == [f"splent_io/{NOTES}@v1.0.0"]

    def test_an_existing_directory_that_is_not_a_repo_exits_1(
        self, runner, product_workspace, stubbed, monkeypatch
    ):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(product_workspace.parent))
        _pinned_product(product_workspace, [NOTES], snapshots=[NOTES])
        (product_workspace / NOTES).mkdir()
        (product_workspace / NOTES / "mine.txt").write_text("keep")

        result = runner.invoke(module.feature_edit, [NOTES])

        assert result.exit_code == 1
        assert "not a git repository of its own" in result.output
        # Not ours, so not rolled back either.
        assert (product_workspace / NOTES / "mine.txt").read_text() == "keep"
        assert _features(product_workspace) == [f"splent_io/{NOTES}@v1.0.0"]

    def test_all_syncs_what_converted_then_exits_1(
        self, runner, product_workspace, stubbed, monkeypatch
    ):
        monkeypatch.setattr(module, "ensure_git_main", lambda *a, **k: None)
        _pinned_product(product_workspace, [NOTES, NGINX], snapshots=[NOTES])

        result = runner.invoke(module.feature_edit, ["--all"])

        assert result.exit_code == 1
        assert "1/2 converted" in result.output
        assert stubbed == ["resolve", "restart"]
        assert _features(product_workspace) == [
            f"splent_io/{NOTES}",
            f"splent_io/{NGINX}@v1.0.0",
        ]

    def test_all_succeeding_exits_0(
        self, runner, product_workspace, stubbed, monkeypatch
    ):
        monkeypatch.setattr(module, "ensure_git_main", lambda *a, **k: None)
        _pinned_product(product_workspace, [NOTES], snapshots=[NOTES])

        result = runner.invoke(module.feature_edit, ["--all"])

        assert result.exit_code == 0, result.output
        assert stubbed == ["resolve", "restart"]
        assert os.path.isdir(product_workspace / NOTES)
