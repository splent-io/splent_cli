"""Tests for shared release helpers in services/release.py."""

import tomllib

import pytest

from splent_cli.services.release import (
    extract_repo,
    update_version,
    validate_release_env,
)


# ---------------------------------------------------------------------------
# validate_release_env
# ---------------------------------------------------------------------------


class TestValidateReleaseEnv:
    def test_passes_when_all_vars_set(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_abc")
        monkeypatch.setenv("TWINE_USERNAME", "__token__")
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")
        monkeypatch.delenv("PYPI_USERNAME", raising=False)
        monkeypatch.delenv("PYPI_PASSWORD", raising=False)
        validate_release_env()  # must not raise

    def test_exits_when_twine_username_missing(self, monkeypatch):
        monkeypatch.delenv("TWINE_USERNAME", raising=False)
        monkeypatch.delenv("PYPI_USERNAME", raising=False)
        monkeypatch.setenv("TWINE_PASSWORD", "a-password")
        with pytest.raises(SystemExit) as exc:
            validate_release_env()
        assert exc.value.code == 1

    def test_an_api_token_needs_no_username(self, monkeypatch):
        monkeypatch.delenv("TWINE_USERNAME", raising=False)
        monkeypatch.delenv("PYPI_USERNAME", raising=False)
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_abc")
        validate_release_env()  # must not raise

    def test_exits_when_twine_password_missing(self, monkeypatch):
        monkeypatch.setenv("TWINE_USERNAME", "__token__")
        monkeypatch.delenv("TWINE_PASSWORD", raising=False)
        monkeypatch.delenv("PYPI_PASSWORD", raising=False)
        with pytest.raises(SystemExit) as exc:
            validate_release_env()
        assert exc.value.code == 1

    def test_pypi_username_accepted_as_fallback(self, monkeypatch):
        monkeypatch.delenv("TWINE_USERNAME", raising=False)
        monkeypatch.setenv("PYPI_USERNAME", "__token__")
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_abc")
        validate_release_env()  # must not raise

    def test_pypi_password_accepted_as_fallback(self, monkeypatch):
        monkeypatch.setenv("TWINE_USERNAME", "__token__")
        monkeypatch.delenv("TWINE_PASSWORD", raising=False)
        monkeypatch.setenv("PYPI_PASSWORD", "pypi-abc")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_abc")
        validate_release_env()  # must not raise

    def test_no_github_token_does_not_exit(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.setenv("TWINE_USERNAME", "__token__")
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")
        validate_release_env()  # must not raise — token missing is just a warning

    def test_docker_validation_when_required(self, monkeypatch):
        monkeypatch.setenv("TWINE_USERNAME", "__token__")
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_abc")
        monkeypatch.delenv("SPLENT_FORGE_USER", raising=False)
        monkeypatch.delenv("GITHUB_USER", raising=False)
        monkeypatch.delenv("SPLENT_FORGE_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        from splent_cli.services import image_registry

        targets = image_registry.image_targets("app", "1.0.0", "org")
        with pytest.raises(SystemExit) as exc:
            validate_release_env(require_docker=True, image_targets=targets)
        assert exc.value.code == 1

    def test_a_mirror_is_never_required(self, monkeypatch):
        monkeypatch.setenv("TWINE_USERNAME", "__token__")
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")
        monkeypatch.setenv("SPLENT_FORGE_USER", "bot")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "tok")
        monkeypatch.delenv("DOCKERHUB_USERNAME", raising=False)
        monkeypatch.delenv("DOCKERHUB_PASSWORD", raising=False)
        from splent_cli.services import image_registry

        targets = image_registry.image_targets(
            "app", "1.0.0", "org", ("forge",), ("dockerhub",)
        )
        validate_release_env(require_docker=True, image_targets=targets)


# ---------------------------------------------------------------------------
# update_version
# ---------------------------------------------------------------------------


class TestUpdateVersion:
    def test_replaces_double_quoted_version(self, tmp_path):
        p = tmp_path / "pyproject.toml"
        p.write_text('[project]\nname = "mypkg"\nversion = "1.0.0"\n')
        update_version(str(p), "1.2.3")
        assert 'version = "1.2.3"' in p.read_text()

    def test_replaces_single_quoted_version(self, tmp_path):
        p = tmp_path / "pyproject.toml"
        p.write_text("[project]\nname = 'mypkg'\nversion = '0.9.0'\n")
        update_version(str(p), "2.0.0")
        assert 'version = "2.0.0"' in p.read_text()

    def test_preserves_rest_of_file(self, tmp_path):
        p = tmp_path / "pyproject.toml"
        original = (
            '[project]\nname = "mypkg"\nversion = "1.0.0"\n[tool.splent]\nfoo = "bar"\n'
        )
        p.write_text(original)
        update_version(str(p), "1.1.0")
        content = p.read_text()
        assert "[tool.splent]" in content
        assert 'foo = "bar"' in content

    def test_updates_only_project_version(self, tmp_path):
        p = tmp_path / "pyproject.toml"
        p.write_text(
            '[project]\nname = "mypkg"\nversion = "1.0.0"\n'
            '[tool]\nother_version = "not-this"\n'
            '[tool.splent.spl_model]\nname = "cms_spl"\nversion = "4"\n'
        )
        update_version(str(p), "1.5.0")
        data = tomllib.loads(p.read_text())
        assert data["project"]["version"] == "1.5.0"
        assert data["tool"]["other_version"] == "not-this"
        assert data["tool"]["splent"]["spl_model"]["version"] == "4"


# ---------------------------------------------------------------------------
# extract_repo
# ---------------------------------------------------------------------------


class TestExtractRepo:
    def test_https_url_with_token(self):
        result = extract_repo("https://ghp_token@github.com/myorg/myrepo.git")
        assert result == "myorg/myrepo"

    def test_https_url_without_token(self):
        result = extract_repo("https://github.com/myorg/myrepo.git")
        assert result == "myorg/myrepo"

    def test_ssh_url(self):
        result = extract_repo("git@github.com:myorg/myrepo.git")
        assert result == "myorg/myrepo"

    def test_url_without_git_suffix(self):
        result = extract_repo("https://github.com/myorg/myrepo")
        assert result == "myorg/myrepo"

    def test_unknown_url_raises_system_exit(self):
        with pytest.raises(SystemExit):
            extract_repo("not-a-valid-git-url")


class TestPypiCredentials:
    """PyPI takes an API token with the username __token__ and no other."""

    def test_a_token_is_sent_as_token(self, monkeypatch):
        from splent_cli.services.release_gate import pypi_credentials

        monkeypatch.delenv("TWINE_USERNAME", raising=False)
        monkeypatch.delenv("PYPI_USERNAME", raising=False)
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")

        assert pypi_credentials() == ("__token__", "pypi-abc")

    def test_an_account_name_next_to_a_token_is_replaced(self, monkeypatch):
        from splent_cli.services.release_gate import pypi_credentials

        monkeypatch.setenv("TWINE_USERNAME", "someone")
        monkeypatch.setenv("TWINE_PASSWORD", "pypi-abc")

        assert pypi_credentials() == ("__token__", "pypi-abc")

    def test_a_password_keeps_its_username(self, monkeypatch):
        from splent_cli.services.release_gate import pypi_credentials

        monkeypatch.setenv("TWINE_USERNAME", "someone")
        monkeypatch.setenv("TWINE_PASSWORD", "secret")

        assert pypi_credentials() == ("someone", "secret")
