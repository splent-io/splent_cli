"""Tests for the check:features command."""

import os
import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_features import check_features, _pkg_installed


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _add_feature_to_pyproject(product_workspace, feature_spec):
    p = product_workspace / "test_app" / "pyproject.toml"
    p.write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f'[project.optional-dependencies]\nfeatures = ["{feature_spec}"]\n'
    )


def _make_feature_cache(workspace, org_safe, name, version):
    """Create a minimal cache entry with proper src/ structure."""
    d = (
        workspace
        / ".splent_cache"
        / "features"
        / org_safe
        / f"{name}@{version}"
        / "src"
        / org_safe
        / name
    )
    d.mkdir(parents=True)
    return d


def _make_feature_symlink(product_workspace, org_safe, name, version, target):
    link_dir = product_workspace / "test_app" / "features" / org_safe
    link_dir.mkdir(parents=True, exist_ok=True)
    link = link_dir / f"{name}@{version}"
    link.symlink_to(
        os.path.relpath(str(target.parent.parent.parent.parent), str(link_dir))
    )
    return link


# ---------------------------------------------------------------------------
# _pkg_installed helper
# ---------------------------------------------------------------------------


class TestPkgInstalled:
    def test_installed_package_returns_true(self):
        assert _pkg_installed("click") is True

    def test_missing_package_returns_false(self):
        assert _pkg_installed("definitely_not_installed_zxq") is False


# ---------------------------------------------------------------------------
# Command: no SPLENT_APP
# ---------------------------------------------------------------------------


class TestCheckFeaturesNoApp:
    def test_exits_when_no_splent_app(self, runner, workspace):
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "SPLENT_APP" in result.output

    def test_exits_when_pyproject_missing(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").unlink()
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "pyproject.toml" in result.output


# ---------------------------------------------------------------------------
# No features declared
# ---------------------------------------------------------------------------


class TestCheckFeaturesNoFeatures:
    def test_warns_and_exits_ok_when_no_features(self, runner, product_workspace):
        result = runner.invoke(check_features)
        assert result.exit_code == 0
        assert "No features" in result.output


# ---------------------------------------------------------------------------
# Feature cache/dir checks
# ---------------------------------------------------------------------------


class TestCheckFeaturesWithFeature:
    def test_fails_when_cache_entry_missing(self, runner, product_workspace):
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "Not found" in result.output

    def test_fails_when_src_structure_missing(self, runner, product_workspace):
        # Create cache dir but without src/ substructure
        cache_dir = (
            product_workspace
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "auth@v1.0.0"
        )
        cache_dir.mkdir(parents=True)
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "missing src" in result.output

    def test_ok_when_cache_and_src_exist(self, runner, product_workspace):
        _make_feature_cache(product_workspace, "splent_io", "auth", "v1.0.0")
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert "Found in cache" in result.output

    def test_fails_when_no_symlink(self, runner, product_workspace):
        _make_feature_cache(product_workspace, "splent_io", "auth", "v1.0.0")
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "No symlink" in result.output

    def test_feature_label_shown_in_output(self, runner, product_workspace):
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert "splent_io/auth" in result.output

    def test_all_ok_message_shown_on_success(self, runner, product_workspace):
        _make_feature_cache(product_workspace, "splent_io", "auth", "v1.0.0")
        # Create symlink
        link_dir = product_workspace / "test_app" / "features" / "splent_io"
        link_dir.mkdir(parents=True)
        link = link_dir / "auth@v1.0.0"
        cache_entry = (
            product_workspace
            / ".splent_cache"
            / "features"
            / "splent_io"
            / "auth@v1.0.0"
        )
        link.symlink_to(os.path.relpath(str(cache_entry), str(link_dir)))
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert "All features OK" in result.output

    def test_editable_feature_checks_workspace_root(self, runner, product_workspace):
        # Editable feature (no version) → workspace root
        _add_feature_to_pyproject(product_workspace, "splent_io/auth")
        result = runner.invoke(check_features)
        assert "workspace root" in result.output


# ---------------------------------------------------------------------------
# Install state
# ---------------------------------------------------------------------------


class TestCheckFeaturesInstallState:
    """Features are pip-installed in the product's web container. The CLI
    container never has them, so check:features (and doctor) used to warn
    "Not pip-installed" for every feature of a running product."""

    def test_installed_per_the_manifest_is_ok(self, runner, product_workspace):
        from splent_cli.utils.manifest import set_feature_state

        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        set_feature_state(
            str(product_workspace / "test_app"),
            "test_app",
            "splent_io/auth@v1.0.0",
            "active",
            namespace="splent_io",
            name="auth",
            version="v1.0.0",
        )
        result = runner.invoke(check_features)
        assert "Installed in the product container (active)" in result.output
        assert "Not installed" not in result.output

    def test_declared_only_warns(self, runner, product_workspace):
        _add_feature_to_pyproject(product_workspace, "splent_io/auth@v1.0.0")
        result = runner.invoke(check_features)
        assert "Not installed yet (product:derive installs it)" in result.output


# ---------------------------------------------------------------------------
# Current [tool.splent] layout and the environment default
# ---------------------------------------------------------------------------
# The helpers above write the legacy [project.optional-dependencies] location,
# which the reader still accepts. product:create writes [tool.splent], so the
# tests below use that layout.


def _write_tool_splent(product_workspace, features=(), dev=(), prod=()):
    def lst(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = {lst(features)}\n"
        f"features_dev = {lst(dev)}\nfeatures_prod = {lst(prod)}\n"
    )


class TestCheckFeaturesToolSplentLayout:
    def test_base_feature_is_checked(self, runner, product_workspace):
        _write_tool_splent(product_workspace, features=["splent_io/auth@v1.0.0"])
        result = runner.invoke(check_features)
        assert "splent_io/auth@v1.0.0" in result.output

    def test_features_dev_entry_is_checked_in_dev(self, runner, product_workspace):
        _write_tool_splent(product_workspace, dev=["splent_io/mailhog@v1.0.0"])
        result = runner.invoke(check_features)
        assert "splent_io/mailhog@v1.0.0" in result.output

    def test_features_prod_entry_is_ignored_in_dev(self, runner, product_workspace):
        _write_tool_splent(
            product_workspace,
            features=["splent_io/auth@v1.0.0"],
            prod=["splent_io/sentry@v1.0.0"],
        )
        result = runner.invoke(check_features)
        assert "sentry" not in result.output

    def test_features_prod_entry_is_checked_in_prod(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _write_tool_splent(product_workspace, prod=["splent_io/sentry@v1.0.0"])
        result = runner.invoke(check_features)
        assert "splent_io/sentry@v1.0.0" in result.output

    def test_dev_only_feature_is_checked_when_env_is_unset(
        self, runner, product_workspace, monkeypatch
    ):
        """An unset SPLENT_ENV means dev (check:env, context.resolve_env).
        check:features used to read only the base list and said 'No features
        declared'."""
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        _write_tool_splent(product_workspace, dev=["splent_io/mailhog@v1.0.0"])
        result = runner.invoke(check_features)
        assert "No features declared" not in result.output
        assert "splent_io/mailhog@v1.0.0" in result.output


# ---------------------------------------------------------------------------
# Symlink branches
# ---------------------------------------------------------------------------


class TestCheckFeaturesSymlinks:
    def _pinned(self, product_workspace):
        _make_feature_cache(product_workspace, "splent_io", "auth", "v1.0.0")
        _write_tool_splent(product_workspace, features=["splent_io/auth@v1.0.0"])
        link_dir = product_workspace / "test_app" / "features" / "splent_io"
        link_dir.mkdir(parents=True)
        cache_entry = (
            product_workspace / ".splent_cache" / "features" / "splent_io"
        ) / "auth@v1.0.0"
        return link_dir / "auth@v1.0.0", cache_entry

    def test_relative_symlink_is_ok(self, runner, product_workspace):
        link, target = self._pinned(product_workspace)
        link.symlink_to(os.path.relpath(str(target), str(link.parent)))
        result = runner.invoke(check_features)
        assert "Symlink OK (relative)" in result.output

    def test_broken_symlink_fails(self, runner, product_workspace):
        link, _ = self._pinned(product_workspace)
        link.symlink_to("../../../.splent_cache/features/splent_io/gone@v9")
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "Broken symlink" in result.output

    def test_absolute_symlink_warns(self, runner, product_workspace):
        link, target = self._pinned(product_workspace)
        link.symlink_to(str(target))
        result = runner.invoke(check_features)
        assert "Symlink uses absolute path (should be relative)" in result.output
        assert result.exit_code == 0

    def test_directory_instead_of_symlink_warns(self, runner, product_workspace):
        link, _ = self._pinned(product_workspace)
        link.mkdir()
        result = runner.invoke(check_features)
        assert "Expected symlink but found directory/file" in result.output


# ---------------------------------------------------------------------------
# Git state of editable features
# ---------------------------------------------------------------------------


class TestCheckFeaturesGitState:
    @pytest.fixture
    def editable(self, product_workspace, monkeypatch):
        # Keep git from finding a repository above the temporary workspace.
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(product_workspace.parent))
        feat = product_workspace / "notes"
        (feat / "src" / "splent_io" / "notes").mkdir(parents=True)
        _write_tool_splent(product_workspace, features=["splent_io/notes"])
        return feat

    def _git_init(self, path):
        import subprocess

        subprocess.run(
            ["git", "init", "-q", str(path)], check=True, capture_output=True
        )

    def test_not_a_git_repo_warns(self, runner, editable):
        result = runner.invoke(check_features)
        assert "Not a git repo" in result.output

    def test_clean_repo_is_ok(self, runner, editable):
        self._git_init(editable)
        # Only an empty directory tree: git status has nothing to say.
        result = runner.invoke(check_features)
        assert "Git clean" in result.output

    def test_uncommitted_changes_warn(self, runner, editable):
        self._git_init(editable)
        (editable / "README.md").write_text("draft\n")
        result = runner.invoke(check_features)
        assert "Uncommitted changes" in result.output

    def test_pinned_feature_skips_git_state(self, runner, product_workspace):
        _make_feature_cache(product_workspace, "splent_io", "auth", "v1.0.0")
        _write_tool_splent(product_workspace, features=["splent_io/auth@v1.0.0"])
        result = runner.invoke(check_features)
        assert "Git clean" not in result.output
        assert "Not a git repo" not in result.output


# ---------------------------------------------------------------------------
# Where features come from
# ---------------------------------------------------------------------------


def _write_splent(product_workspace, body):
    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n[tool.splent]\n' + body
    )


class TestCheckFeaturesSources:
    def test_a_feature_from_another_host_is_found_in_the_cache(
        self, runner, product_workspace
    ):
        target = _make_feature_cache(product_workspace, "acme", "notes", "v1.0.0")
        _make_feature_symlink(product_workspace, "acme", "notes", "v1.0.0", target)
        _write_splent(
            product_workspace, 'features = ["github.com/acme/notes@v1.0.0"]\n'
        )
        result = runner.invoke(check_features)
        assert "github.com/acme/notes@v1.0.0" in result.output
        assert "Found in cache" in result.output
        assert "Symlink OK" in result.output
        assert "github_com" not in result.output

    def test_one_repository_from_two_hosts_fails(self, runner, product_workspace):
        _write_splent(
            product_workspace,
            'features = ["github.com/acme/notes@v1.0.0"]\n'
            'features_dev = ["gitlab.com/acme/notes@v1.0.0"]\n',
        )
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "declared from two hosts" in result.output

    def test_the_same_host_twice_is_fine(self, runner, product_workspace):
        _write_splent(
            product_workspace,
            'features = ["github.com/acme/notes@v1.0.0"]\n'
            'features_prod = ["github.com/acme/notes@v1.1.0"]\n',
        )
        result = runner.invoke(check_features)
        assert "two hosts" not in result.output

    def test_an_unusable_forges_entry_fails(self, runner, product_workspace):
        _write_splent(
            product_workspace,
            'features = ["auth@v1.0.0"]\n'
            '[tool.splent.forges."git.acme.org"]\nkind = "gitea"\ncolour = "red"\n',
        )
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "git.acme.org" in result.output
        assert "unknown keys" in result.output

    def test_an_unreadable_reference_fails(self, runner, product_workspace):
        _write_splent(product_workspace, 'features = ["acme/notes/extra@v1.0.0"]\n')
        result = runner.invoke(check_features)
        assert result.exit_code == 1
        assert "is not a feature reference" in result.output
