"""feature:install fetches exactly the version it pins, and an editable
install leaves a normal working copy on main.

A missing tag used to be cloned as the default branch under the tag's name,
then pinned. Git, docker and the forge are stubbed.
"""

from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_clone as clone_module
from splent_cli.commands.feature import feature_install as module
from splent_cli.commands.feature import feature_unlock
from splent_cli.commands.feature.feature_install import feature_install
from splent_cli.utils import git_url

NAME = "splent_feature_nginx"


def _ok(stdout="", stderr=""):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def env(product_workspace, monkeypatch):
    monkeypatch.setattr(clone_module, "require_tool", lambda *a, **k: None)
    monkeypatch.setattr(clone_module, "make_feature_readonly", lambda *a, **k: None)
    return product_workspace


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_run(cmd, *a, **k):
        seen.append(list(cmd))
        return _ok()

    monkeypatch.setattr(module, "run", fake_run)
    return seen


def _cache_dir(workspace, version):
    return workspace / ".splent_cache" / "features" / "splent_io" / f"{NAME}@{version}"


class TestPinnedFetch:
    def test_a_missing_tag_is_refused_and_nothing_is_cached(
        self, runner, env, calls, monkeypatch
    ):
        asked = []

        def fake_clone(namespace, repo, dest, ref=None, **k):
            asked.append(ref)
            return git_url.CLONE_REF_NOT_FOUND, None, ""

        monkeypatch.setattr(clone_module, "git_clone", fake_clone)
        pyproject = env / "test_app" / "pyproject.toml"
        before = pyproject.read_text()

        result = runner.invoke(
            feature_install, [f"splent-io/{NAME}", "--pinned", "--version", "v9.9.9"]
        )

        assert result.exit_code == 1
        assert "has no version v9.9.9" in result.output
        # Never fell back to the default branch.
        assert asked == ["v9.9.9"]
        assert not _cache_dir(env, "v9.9.9").exists()
        assert not any("feature:attach" in c for c in calls)
        assert pyproject.read_text() == before

    def test_a_clone_failure_shows_why(self, runner, env, calls, monkeypatch):
        monkeypatch.setattr(
            clone_module,
            "git_clone",
            lambda *a, **k: (git_url.CLONE_FAILED, None, "Permission denied"),
        )

        result = runner.invoke(
            feature_install, [f"splent-io/{NAME}", "--pinned", "--version", "v1.0.0"]
        )

        assert result.exit_code == 1
        out = result.output + (result.stderr or "")
        assert "not found or not accessible" in out
        assert "Permission denied" in out
        assert not any("feature:attach" in c for c in calls)

    def test_the_exact_version_is_fetched_then_attached(
        self, runner, env, calls, monkeypatch
    ):
        def fake_clone(namespace, repo, dest, ref=None, **k):
            import os

            os.makedirs(dest)
            return git_url.CLONE_SUCCESS, "ssh", ""

        monkeypatch.setattr(clone_module, "git_clone", fake_clone)

        result = runner.invoke(
            feature_install, [f"splent-io/{NAME}", "--pinned", "--version", "v1.0.0"]
        )

        assert result.exit_code == 0, result.output
        assert _cache_dir(env, "v1.0.0").is_dir()
        assert ["splent", "feature:attach", f"splent-io/{NAME}", "v1.0.0"] in calls
        assert not any("feature:clone" in c for c in calls)


class TestEditableClone:
    def _clone_creates(self, monkeypatch):
        def fake_clone(namespace, repo, dest, ref=None, **k):
            import os

            os.makedirs(dest)
            return git_url.CLONE_SUCCESS, "ssh", ""

        monkeypatch.setattr(git_url, "clone", fake_clone)
        monkeypatch.setattr(
            module.registry, "latest_semver_tag", lambda *a, **k: "v1.0.0"
        )

    def test_a_fresh_clone_is_put_on_main(self, runner, env, calls, monkeypatch):
        self._clone_creates(monkeypatch)
        switched = []
        monkeypatch.setattr(
            feature_unlock, "ensure_git_main", lambda *a: switched.append(a)
        )

        result = runner.invoke(feature_install, [f"splent-io/{NAME}", "--editable"])

        assert result.exit_code == 0, result.output
        assert switched == [(str(env / NAME), "splent-io", NAME)]

    def test_a_failed_switch_is_reported_and_install_goes_on(
        self, runner, env, calls, monkeypatch
    ):
        self._clone_creates(monkeypatch)

        def broken(*a):
            raise click.ClickException("no main branch")

        monkeypatch.setattr(feature_unlock, "ensure_git_main", broken)

        result = runner.invoke(feature_install, [f"splent-io/{NAME}", "--editable"])

        assert result.exit_code == 0, result.output
        assert "no main branch" in result.output
        assert "installed." in result.output

    def test_an_existing_copy_is_left_alone(self, runner, env, calls, monkeypatch):
        (env / NAME).mkdir()
        switched = []
        monkeypatch.setattr(
            feature_unlock, "ensure_git_main", lambda *a: switched.append(a)
        )

        result = runner.invoke(feature_install, [f"splent-io/{NAME}", "--editable"])

        assert result.exit_code == 0, result.output
        assert switched == []
