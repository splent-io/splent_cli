"""feature:pin pins editable entries to the highest cached release.

A final release beats its own pre-release, every list is rewritten, and the
PyPI name of the pinned version is recorded as feature:attach does.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_pin import feature_pin, _latest_cached_version

NOTES = "splent_feature_notes"
NGINX = "splent_feature_nginx"
MAIL = "splent_feature_mailhog"


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _cache(workspace, name, *versions, project_name=None):
    base = workspace / ".splent_cache" / "features" / "splent_io"
    for version in versions:
        d = base / f"{name}@{version}"
        d.mkdir(parents=True)
        if project_name:
            (d / "pyproject.toml").write_text(
                f'[project]\nname = "{project_name}"\nversion = "1.0.0"\n'
            )
    return base


def _write(workspace, body):
    (workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n[tool.splent]\n' + body
    )


def _splent(workspace):
    text = (workspace / "test_app" / "pyproject.toml").read_text()
    return tomllib.loads(text)["tool"]["splent"]


class TestLatestCachedVersion:
    def test_final_release_beats_its_prerelease(self, tmp_path):
        base = _cache(tmp_path, NOTES, "v1.2.3-rc1", "v1.2.3", "v1.2.2")
        assert _latest_cached_version(str(base), NOTES) == "v1.2.3"

    def test_numeric_order_not_string_order(self, tmp_path):
        base = _cache(tmp_path, NOTES, "v1.9.0", "v1.10.0")
        assert _latest_cached_version(str(base), NOTES) == "v1.10.0"

    def test_a_prerelease_of_a_newer_version_still_wins(self, tmp_path):
        base = _cache(tmp_path, NOTES, "v1.2.3", "v1.3.0-rc1")
        assert _latest_cached_version(str(base), NOTES) == "v1.3.0-rc1"

    def test_non_version_folders_are_ignored(self, tmp_path):
        base = _cache(tmp_path, NOTES, "main", "v1.0.0")
        assert _latest_cached_version(str(base), NOTES) == "v1.0.0"


class TestPin:
    def test_every_list_is_rewritten(self, runner, product_workspace):
        for name in (NOTES, NGINX, MAIL):
            _cache(product_workspace, name, "v1.0.0")
        _write(
            product_workspace,
            f'features = ["splent_io/{NOTES}"]\n'
            f'features_dev = ["splent-io/{MAIL}"]\n'
            f'features_prod = ["splent_io/{NGINX}"]\n',
        )

        result = runner.invoke(feature_pin, [])

        assert result.exit_code == 0, result.output
        splent = _splent(product_workspace)
        assert splent["features"] == [f"splent_io/{NOTES}@v1.0.0"]
        assert splent["features_dev"] == [f"splent-io/{MAIL}@v1.0.0"]
        assert splent["features_prod"] == [f"splent_io/{NGINX}@v1.0.0"]

    def test_dry_run_writes_nothing(self, runner, product_workspace):
        _cache(product_workspace, NOTES, "v1.0.0", project_name="other-name")
        _write(product_workspace, f'features = ["splent_io/{NOTES}"]\n')
        before = (product_workspace / "test_app" / "pyproject.toml").read_text()

        result = runner.invoke(feature_pin, ["--dry-run"])

        assert result.exit_code == 0, result.output
        after = (product_workspace / "test_app" / "pyproject.toml").read_text()
        assert after == before

    def test_feature_without_cache_is_skipped_with_a_warning(
        self, runner, product_workspace
    ):
        _write(product_workspace, f'features = ["splent_io/{NOTES}"]\n')

        result = runner.invoke(feature_pin, [])

        assert result.exit_code == 0, result.output
        assert "no cached version found" in result.output
        assert _splent(product_workspace)["features"] == [f"splent_io/{NOTES}"]

    def test_the_pypi_name_is_recorded(self, runner, product_workspace):
        _cache(
            product_workspace,
            NOTES,
            "v1.0.0",
            project_name="splent-feature-notes-alice",
        )
        _write(product_workspace, f'features = ["splent_io/{NOTES}"]\n')

        result = runner.invoke(feature_pin, [])

        assert result.exit_code == 0, result.output
        assert _splent(product_workspace)["distributions"] == {
            NOTES: "splent-feature-notes-alice"
        }

    def test_the_final_release_is_pinned(self, runner, product_workspace):
        _cache(product_workspace, NOTES, "v1.2.3-rc1", "v1.2.3")
        _write(product_workspace, f'features = ["splent_io/{NOTES}"]\n')

        runner.invoke(feature_pin, [])

        assert _splent(product_workspace)["features"] == [f"splent_io/{NOTES}@v1.2.3"]
