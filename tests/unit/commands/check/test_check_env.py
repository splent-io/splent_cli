"""Tests for the check:env command."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_env import check_env, _pkg_version


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


# ---------------------------------------------------------------------------
# _pkg_version helper
# ---------------------------------------------------------------------------


class TestPkgVersion:
    def test_installed_package_returns_version(self):
        # click is always installed in the test environment
        result = _pkg_version("click")
        assert result is not None
        assert "." in result

    def test_missing_package_returns_none(self):
        assert _pkg_version("definitely_not_installed_xyz_123") is None

    def test_empty_name_returns_none(self):
        # importlib.metadata.version("") raises; we should get None
        result = _pkg_version("")
        assert result is None


# ---------------------------------------------------------------------------
# check:env command
# ---------------------------------------------------------------------------


@pytest.fixture
def same_major(monkeypatch):
    """CLI and framework on one major version, so the version line passes and
    a run's exit code depends only on what each test sets up."""
    from splent_cli.commands.check import check_env as mod

    versions = {"splent_cli": "1.4.0", "splent_framework": "1.9.2"}
    monkeypatch.setattr(mod, "_pkg_version", lambda name: versions.get(name))
    return versions


class TestCheckEnvCommand:
    def test_reports_python_version(self, runner, workspace):
        result = runner.invoke(check_env)
        assert "[✔] Python " in result.output

    def test_working_dir_set_shows_ok(self, runner, workspace):
        result = runner.invoke(check_env)
        assert f"[✔] WORKING_DIR = {workspace}" in result.output
        assert "WORKING_DIR not set" not in result.output

    def test_working_dir_not_set_shows_warning(self, runner, monkeypatch, tmp_path):
        monkeypatch.delenv("WORKING_DIR", raising=False)
        monkeypatch.delenv("SPLENT_APP", raising=False)
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(check_env)
        assert "[⚠] WORKING_DIR not set (defaulting to cwd)" in result.output

    def test_env_file_found_reports_ok(self, runner, workspace):
        (workspace / ".env").write_text("SPLENT_APP=test_app\n")
        result = runner.invoke(check_env)
        assert "[✔] .env file found" in result.output

    def test_env_file_missing_warns(self, runner, workspace):
        result = runner.invoke(check_env)
        assert "[⚠] .env file not found in workspace" in result.output

    def test_splent_app_not_set_fails(self, runner, workspace):
        result = runner.invoke(check_env)
        assert result.exit_code == 1
        assert "[✖] SPLENT_APP not set" in result.output

    def test_splent_app_dir_missing_fails(self, runner, workspace, monkeypatch):
        monkeypatch.setenv("SPLENT_APP", "nonexistent_app")
        result = runner.invoke(check_env)
        assert result.exit_code == 1
        assert "[✖] SPLENT_APP = nonexistent_app (directory not found)" in (
            result.output
        )

    def test_splent_app_dir_exists_passes(self, runner, product_workspace, same_major):
        result = runner.invoke(check_env)
        assert "[✔] SPLENT_APP = test_app" in result.output
        assert result.exit_code == 0

    def test_splent_env_not_set_shows_warning(self, runner, workspace, monkeypatch):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        result = runner.invoke(check_env)
        assert "[⚠] SPLENT_ENV not set (defaults to dev)" in result.output

    def test_splent_env_set_shows_ok(self, runner, product_workspace):
        result = runner.invoke(check_env)
        assert "[✔] SPLENT_ENV = dev" in result.output
        assert "SPLENT_ENV not set" not in result.output

    def test_github_token_set_shows_ok(self, runner, product_workspace, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_test")
        result = runner.invoke(check_env)
        assert "[✔] GITHUB_TOKEN set (github.com)" in result.output

    def test_github_token_not_set_shows_warning(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        result = runner.invoke(check_env)
        assert "[⚠] GITHUB_TOKEN not set (github.com)" in result.output

    def test_default_forge_names_splent_forge_token(
        self, runner, product_workspace, monkeypatch
    ):
        """Without SPLENT_FORGE_HOST the forge is git.splent.io, and the
        variable to set is SPLENT_FORGE_TOKEN, not GITHUB_TOKEN."""
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        monkeypatch.delenv("SPLENT_FORGE_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        result = runner.invoke(check_env)
        assert "[⚠] SPLENT_FORGE_TOKEN not set (git.splent.io)" in result.output
        assert "GITHUB_TOKEN" not in result.output

    def test_default_forge_token_set_shows_ok(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "tok")
        result = runner.invoke(check_env)
        assert "[✔] SPLENT_FORGE_TOKEN set (git.splent.io)" in result.output

    def test_warnings_only_exit_zero(
        self, runner, product_workspace, monkeypatch, same_major
    ):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("TWINE_PASSWORD", raising=False)
        monkeypatch.delenv("PYPI_PASSWORD", raising=False)
        result = runner.invoke(check_env)
        assert "[⚠] SPLENT_ENV not set (defaults to dev)" in result.output
        assert "[✖]" not in result.output
        assert "check(s) failed" not in result.output
        assert result.exit_code == 0

    def test_major_version_mismatch_fails(self, runner, product_workspace, monkeypatch):
        from splent_cli.commands.check import check_env as mod

        versions = {"splent_cli": "2.0.0", "splent_framework": "1.9.2"}
        monkeypatch.setattr(mod, "_pkg_version", lambda name: versions.get(name))
        result = runner.invoke(check_env)
        assert result.exit_code == 1
        assert "[✖] CLI 2.0.0 / Framework 1.9.2" in result.output
        assert "major version mismatch" in result.output
        assert "1 check(s) failed." in result.output

    def test_missing_framework_fails(self, runner, product_workspace, monkeypatch):
        from splent_cli.commands.check import check_env as mod

        monkeypatch.setattr(
            mod, "_pkg_version", lambda name: "1.0.0" if name == "splent_cli" else None
        )
        result = runner.invoke(check_env)
        assert result.exit_code == 1
        assert "[✖] CLI=1.0.0 / Framework=?" in result.output

    def test_pypi_token_set_shows_ok(self, runner, product_workspace, monkeypatch):
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-token")
        result = runner.invoke(check_env)
        assert "PyPI token set" in result.output

    def test_pypi_password_alias_counts_as_set(
        self, runner, product_workspace, monkeypatch
    ):
        """check:pypi accepts PYPI_PASSWORD too, so check:env must agree."""
        monkeypatch.delenv("TWINE_PASSWORD", raising=False)
        monkeypatch.setenv("PYPI_PASSWORD", "pypi-token")
        result = runner.invoke(check_env)
        assert "PyPI token set" in result.output

    def test_pypi_token_not_set_shows_warning(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.delenv("TWINE_PASSWORD", raising=False)
        monkeypatch.delenv("PYPI_PASSWORD", raising=False)
        result = runner.invoke(check_env)
        assert "PyPI token not set" in result.output
        assert "splent env:set pypi" in result.output

    def test_legacy_pypi_token_variable_is_not_a_token(
        self, runner, product_workspace, monkeypatch
    ):
        """PYPI_TOKEN is read by nothing in the release pipeline, so it must
        not make check:env report a token that check:pypi will not find."""
        monkeypatch.delenv("TWINE_PASSWORD", raising=False)
        monkeypatch.delenv("PYPI_PASSWORD", raising=False)
        monkeypatch.setenv("PYPI_TOKEN", "pypi-token")
        result = runner.invoke(check_env)
        assert "PyPI token not set" in result.output
