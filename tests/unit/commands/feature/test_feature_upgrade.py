"""feature:upgrade moves a declaration, its symlink and its manifest record.

The forge is stubbed: these tests are about what the command writes into the
product, not about tags.
"""

import os
import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_upgrade as module
from splent_cli.commands.feature.feature_upgrade import feature_upgrade
from splent_cli.utils.manifest import read_manifest, set_feature_state


FEATURE = "splent_feature_notes"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def product(product_workspace, monkeypatch):
    """A product with a cached v1.1.0 of the feature and a forge that serves it."""
    snapshot = product_workspace / ".splent_cache" / "features" / "splent_io"
    (snapshot / f"{FEATURE}@v1.1.0").mkdir(parents=True)
    monkeypatch.setattr(module, "_latest_remote_version", lambda *a, **k: "v1.1.0")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return product_workspace


def _declare(product, entries):
    (product / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        "[tool.splent]\nfeatures = [" + ", ".join(f'"{e}"' for e in entries) + "]\n"
    )


def _features(product):
    data = tomllib.loads((product / "test_app" / "pyproject.toml").read_text())
    return data["tool"]["splent"]["features"]


def _links(product):
    links_dir = product / "test_app" / "features" / "splent_io"
    return sorted(os.listdir(links_dir)) if links_dir.is_dir() else []


class TestEditableEntry:
    """An editable entry offered the latest tag becomes a pinned one."""

    def test_the_entry_is_pinned_however_the_namespace_is_spelled(
        self, runner, product
    ):
        """Products write splent_io, the forge says splent-io.

        The rewrite used to be a text replace spelled the forge's way, so an
        entry written the package's way was never touched: the symlink moved
        to the new version and the declaration stayed editable.
        """
        _declare(product, [f"splent_io/{FEATURE}"])

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert _features(product) == [f"splent_io/{FEATURE}@v1.1.0"]

    def test_the_forge_spelling_is_kept_too(self, runner, product):
        _declare(product, [f"splent-io/{FEATURE}"])

        runner.invoke(feature_upgrade, ["--yes"])

        assert _features(product) == [f"splent-io/{FEATURE}@v1.1.0"]

    def test_the_editable_link_is_replaced_by_the_versioned_one(self, runner, product):
        _declare(product, [f"splent_io/{FEATURE}"])
        links_dir = product / "test_app" / "features" / "splent_io"
        links_dir.mkdir(parents=True)
        (product / FEATURE).mkdir()
        os.symlink(f"../../../{FEATURE}", links_dir / FEATURE)

        runner.invoke(feature_upgrade, ["--yes"])

        assert _links(product) == [f"{FEATURE}@v1.1.0"]

    def test_the_manifest_record_follows(self, runner, product):
        _declare(product, [f"splent_io/{FEATURE}"])
        product_path = str(product / "test_app")
        set_feature_state(
            product_path,
            "test_app",
            f"splent_io/{FEATURE}",
            "installed",
            namespace="splent_io",
            name=FEATURE,
            mode="editable",
        )

        runner.invoke(feature_upgrade, ["--yes"])

        features = read_manifest(product_path)["features"]
        assert f"splent_io/{FEATURE}" not in features
        pinned = features[f"splent_io/{FEATURE}@v1.1.0"]
        assert pinned["mode"] == "pinned"
        assert pinned["version"] == "v1.1.0"
        assert pinned["state"] == "declared"


class TestPinnedEntry:
    def test_the_version_moves_and_the_old_link_goes(self, runner, product):
        _declare(product, [f"splent_io/{FEATURE}@v1.0.0"])
        links_dir = product / "test_app" / "features" / "splent_io"
        links_dir.mkdir(parents=True)
        os.symlink("nowhere", links_dir / f"{FEATURE}@v1.0.0")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert _features(product) == [f"splent_io/{FEATURE}@v1.1.0"]
        assert _links(product) == [f"{FEATURE}@v1.1.0"]

    def test_a_feature_with_applied_migrations_is_left_alone(self, runner, product):
        """The new version ships its own migrations, which have not run."""
        _declare(product, [f"splent_io/{FEATURE}@v1.0.0"])
        set_feature_state(
            str(product / "test_app"),
            "test_app",
            f"splent_io/{FEATURE}@v1.0.0",
            "migrated",
            namespace="splent_io",
            name=FEATURE,
            version="v1.0.0",
            mode="pinned",
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert "db:rollback" in result.output
        assert _features(product) == [f"splent_io/{FEATURE}@v1.0.0"]
