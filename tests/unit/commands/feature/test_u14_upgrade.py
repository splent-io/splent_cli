"""feature:upgrade reads every feature list, upgrades started features and
exits non-zero when an upgrade does not go through.

The forge is stubbed; the new version is already in the cache.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_upgrade as module
from splent_cli.commands.feature.feature_upgrade import feature_upgrade
from splent_cli.utils.manifest import set_feature_state

NOTES = "splent_feature_notes"
NGINX = "splent_feature_nginx"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def product(product_workspace, monkeypatch):
    cache = product_workspace / ".splent_cache" / "features" / "splent_io"
    for name in (NOTES, NGINX):
        (cache / f"{name}@v1.1.0").mkdir(parents=True)
    monkeypatch.setattr(module, "_latest_remote_version", lambda *a, **k: "v1.1.0")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return product_workspace


def _write(product, body):
    (product / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n[tool.splent]\n' + body
    )


def _splent(product):
    data = tomllib.loads((product / "test_app" / "pyproject.toml").read_text())
    return data["tool"]["splent"]


def _state(product, name, version, state):
    set_feature_state(
        str(product / "test_app"),
        "test_app",
        f"splent_io/{name}@{version}",
        state,
        namespace="splent_io",
        name=name,
        version=version,
        mode="pinned",
    )


class TestStartedFeatures:
    def test_active_feature_without_applied_migrations_is_upgraded(
        self, runner, product
    ):
        """Every feature of a started product is 'active'. That used to block
        the upgrade, print Done and exit 0."""
        _write(product, f'features = ["splent_io/{NOTES}@v1.0.0"]\n')
        _state(product, NOTES, "v1.0.0", "active")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert _splent(product)["features"] == [f"splent_io/{NOTES}@v1.1.0"]


class TestEveryList:
    def test_dev_and_prod_lists_are_checked(self, runner, product):
        _write(
            product,
            f'features = []\nfeatures_dev = ["splent_io/{NOTES}@v1.0.0"]\n'
            f'features_prod = ["splent_io/{NGINX}@v1.0.0"]\n',
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        splent = _splent(product)
        assert splent["features_dev"] == [f"splent_io/{NOTES}@v1.1.0"]
        assert splent["features_prod"] == [f"splent_io/{NGINX}@v1.1.0"]

    def test_a_named_dev_feature_is_found(self, runner, product):
        _write(product, f'features_dev = ["splent_io/{NOTES}@v1.0.0"]\n')

        result = runner.invoke(feature_upgrade, [f"splent-io/{NOTES}", "--yes"])

        assert result.exit_code == 0, result.output
        assert _splent(product)["features_dev"] == [f"splent_io/{NOTES}@v1.1.0"]

    def test_a_feature_in_two_lists_is_offered_once(self, runner, product):
        _write(
            product,
            f'features_dev = ["splent_io/{NOTES}@v1.0.0"]\n'
            f'features_prod = ["splent-io/{NOTES}@v1.0.0"]\n',
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert result.output.count(f"splent_io/{NOTES}    ") == 1
        splent = _splent(product)
        assert splent["features_dev"] == [f"splent_io/{NOTES}@v1.1.0"]
        assert splent["features_prod"] == [f"splent-io/{NOTES}@v1.1.0"]

    def test_an_undeclared_feature_exits_1(self, runner, product):
        _write(product, f'features = ["splent_io/{NOTES}@v1.0.0"]\n')

        result = runner.invoke(feature_upgrade, [NGINX, "--yes"])

        assert result.exit_code == 1
        assert "not declared" in result.output


class TestFailures:
    def test_applied_migrations_exit_1_and_name_the_feature(self, runner, product):
        _write(
            product,
            f'features = ["splent_io/{NOTES}@v1.0.0", "splent_io/{NGINX}@v1.0.0"]\n',
        )
        _state(product, NOTES, "v1.0.0", "migrated")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "Done." not in result.output
        assert NOTES in result.output.split("did not go through")[-1]
        features = _splent(product)["features"]
        # The other feature still went through.
        assert features == [
            f"splent_io/{NOTES}@v1.0.0",
            f"splent_io/{NGINX}@v1.1.0",
        ]

    def test_a_clone_failure_exits_1(self, runner, product, monkeypatch):
        _write(product, f'features = ["splent_io/{NOTES}@v1.0.0"]\n')
        monkeypatch.setattr(module, "_latest_remote_version", lambda *a, **k: "v9.0.0")

        def no_clone(ns_fs, name, version, cache_root):
            raise module.click.ClickException(f"Could not clone {name}@{version}")

        monkeypatch.setattr(module, "_clone_if_missing", no_clone)

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "did not go through" in result.output
        assert _splent(product)["features"] == [f"splent_io/{NOTES}@v1.0.0"]


class TestDistribution:
    def test_the_new_versions_pypi_name_is_recorded(self, runner, product):
        cached = (
            product / ".splent_cache" / "features" / "splent_io" / f"{NOTES}@v1.1.0"
        )
        (cached / "pyproject.toml").write_text(
            '[project]\nname = "splent-feature-notes-alice"\nversion = "1.1.0"\n'
        )
        _write(product, f'features = ["splent_io/{NOTES}@v1.0.0"]\n')

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert _splent(product)["distributions"] == {
            NOTES: "splent-feature-notes-alice"
        }

    def test_a_stale_pypi_name_is_dropped(self, runner, product):
        cached = (
            product / ".splent_cache" / "features" / "splent_io" / f"{NOTES}@v1.1.0"
        )
        (cached / "pyproject.toml").write_text(
            f'[project]\nname = "{NOTES}"\nversion = "1.1.0"\n'
        )
        _write(
            product,
            f'features = ["splent_io/{NOTES}@v1.0.0"]\n\n'
            f'[tool.splent.distributions]\n{NOTES} = "splent-feature-notes-alice"\n',
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert "distributions" not in _splent(product)
