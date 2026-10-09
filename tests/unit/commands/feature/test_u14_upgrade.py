"""feature:upgrade reads every feature list, upgrades started features and
exits non-zero when an upgrade does not go through.

PyPI, pip and the forge are the fakes of ``upgrade_world``; the new versions
are already in the cache.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_upgrade import feature_upgrade
from splent_cli.utils import upgrade_plan
from splent_cli.utils.manifest import set_feature_state
from tests.unit.commands.feature.upgrade_world import (
    FakeIndex,
    install,
    script,
    version_dir,
)

NOTES = "splent_feature_notes"
NGINX = "splent_feature_nginx"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def product(product_workspace, monkeypatch):
    install(
        monkeypatch,
        product_workspace,
        {NOTES: ["1.0.0", "1.1.0"], NGINX: ["1.0.0", "1.1.0"]},
    )
    for name in (NOTES, NGINX):
        version_dir(product_workspace, name, "v1.0.0")
        version_dir(product_workspace, name, "v1.1.0")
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

    def test_applied_migrations_no_longer_block_when_the_history_continues(
        self, runner, product
    ):
        """What protects the database is migration continuity, not the state."""
        first = script("notes0001")
        version_dir(product, NOTES, "v1.0.0", {"notes0001.py": first})
        version_dir(
            product,
            NOTES,
            "v1.1.0",
            {"notes0001.py": first, "notes0002.py": script("notes0002", "notes0001")},
        )
        _write(product, f'features = ["splent_io/{NOTES}@v1.0.0"]\n')
        _state(product, NOTES, "v1.0.0", "migrated")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert "notes0002" in result.output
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

    def test_a_feature_in_two_lists_is_planned_once(self, runner, product):
        _write(
            product,
            f'features_dev = ["splent_io/{NOTES}@v1.0.0"]\n'
            f'features_prod = ["splent-io/{NOTES}@v1.0.0"]\n',
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        rows = [
            line
            for line in result.output.splitlines()
            if line.split()[:1] == ["notes"] and "upgrade" in line
        ]
        assert len(rows) == 1
        splent = _splent(product)
        assert splent["features_dev"] == [f"splent_io/{NOTES}@v1.1.0"]
        assert splent["features_prod"] == [f"splent-io/{NOTES}@v1.1.0"]

    def test_an_undeclared_feature_exits_1(self, runner, product):
        _write(product, f'features = ["splent_io/{NOTES}@v1.0.0"]\n')

        result = runner.invoke(feature_upgrade, [NGINX, "--yes"])

        assert result.exit_code == 1
        assert "not declared" in result.output


class TestFailures:
    def test_a_refused_feature_exits_1_and_the_other_still_goes_through(
        self, runner, product
    ):
        version_dir(product, NOTES, "v1.0.0", {"notes0001.py": script("notes0001")})
        _write(
            product,
            f'features = ["splent_io/{NOTES}@v1.0.0", "splent_io/{NGINX}@v1.0.0"]\n',
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "notes0001" in result.output
        assert _splent(product)["features"] == [
            f"splent_io/{NOTES}@v1.0.0",
            f"splent_io/{NGINX}@v1.1.0",
        ]

    def test_a_distribution_of_its_own_is_what_pip_is_asked_about(
        self, runner, product, monkeypatch
    ):
        """The pin moves; the PyPI name the product records stays as it is."""
        (product / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n\n[tool.splent]\n'
            f'features = ["splent_io/{NOTES}@v1.0.0"]\n\n'
            f'[tool.splent.distributions]\n{NOTES} = "splent-feature-notes-alice"\n'
        )
        index = FakeIndex(
            {
                "splent-feature-notes-alice": ["1.0.0", "1.1.0"],
                "splent_framework": ["1.16.1"],
                "splent_cli": ["1.27.1"],
            }
        )
        monkeypatch.setattr(upgrade_plan, "pypi_releases", index.releases)
        monkeypatch.setattr(upgrade_plan, "run", index.pip)

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert index.asked[0][0] == "splent-feature-notes-alice>=1.0.0"
        splent = _splent(product)
        assert splent["features"] == [f"splent_io/{NOTES}@v1.1.0"]
        assert splent["distributions"] == {NOTES: "splent-feature-notes-alice"}
