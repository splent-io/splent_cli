"""A feature published on PyPI under a name of its own, end to end.

Someone releasing their own splent_feature_notes needs a PyPI name nobody
else owns, set in [project].name (splent-feature-notes-alice), while the
import package and the pin stay splent_feature_notes. The release uploads
under that name, feature:attach records it in the product, and the
production image installs it by that name.
"""

import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_pip_install as pip_module
from splent_cli.commands.feature.feature_attach import feature_attach
from splent_cli.commands.feature.feature_detach import feature_detach
from splent_cli.commands.feature.feature_remove import feature_remove
from splent_cli.services import preflight, release
from splent_cli.utils.feature_utils import (
    feature_distribution,
    set_feature_distribution,
)

FEATURE = "splent_feature_notes"
DIST = "splent-feature-notes-alice"


class TestHelpers:
    def test_defaults_to_the_feature_name(self):
        assert feature_distribution({}, FEATURE) == FEATURE

    def test_reads_the_recorded_name(self):
        data = {"tool": {"splent": {"distributions": {FEATURE: DIST}}}}
        assert feature_distribution(data, FEATURE) == DIST

    def test_only_a_different_name_is_stored(self):
        data = {}
        assert set_feature_distribution(data, FEATURE, "splent-feature-notes") is False
        assert "distributions" not in data["tool"]["splent"]
        assert set_feature_distribution(data, FEATURE, DIST) is True
        assert data["tool"]["splent"]["distributions"] == {FEATURE: DIST}

    def test_forgetting_drops_an_empty_table(self):
        data = {"tool": {"splent": {"distributions": {FEATURE: DIST}}}}
        assert set_feature_distribution(data, FEATURE, None) is True
        assert "distributions" not in data["tool"]["splent"]


@pytest.fixture
def cached(product_workspace, monkeypatch):
    """notes@v1.0.0 in the cache, published as splent-feature-notes-alice."""
    import splent_cli.commands.feature.feature_attach as attach_module

    monkeypatch.setattr(attach_module, "hot_reinstall", lambda *a, **k: None)
    snap = (
        product_workspace
        / ".splent_cache"
        / "features"
        / "splent_io"
        / f"{FEATURE}@v1.0.0"
    )
    snap.mkdir(parents=True)
    (snap / "pyproject.toml").write_text(
        f'[project]\nname = "{DIST}"\nversion = "1.0.0"\n'
    )
    return product_workspace


def _product(ws):
    return tomllib.loads((ws / "test_app" / "pyproject.toml").read_text())


class TestAttachRecordsIt:
    def test_attach_records_the_pypi_name(self, cached):
        result = CliRunner().invoke(feature_attach, [f"splent_io/{FEATURE}", "v1.0.0"])
        assert result.exit_code == 0, result.output
        data = _product(cached)
        assert f"splent_io/{FEATURE}@v1.0.0" in data["tool"]["splent"]["features"]
        assert data["tool"]["splent"]["distributions"] == {FEATURE: DIST}
        assert f"published on PyPI as {DIST}" in result.output

    def test_attach_records_nothing_for_the_usual_name(self, cached):
        snap = cached / ".splent_cache" / "features" / "splent_io" / f"{FEATURE}@v1.0.0"
        (snap / "pyproject.toml").write_text(
            f'[project]\nname = "{FEATURE}"\nversion = "1.0.0"\n'
        )
        CliRunner().invoke(feature_attach, [f"splent_io/{FEATURE}", "v1.0.0"])
        assert "distributions" not in _product(cached)["tool"]["splent"]

    def test_remove_forgets_it(self, cached, monkeypatch):
        import splent_cli.commands.feature.feature_remove as remove_module

        monkeypatch.setattr(remove_module, "hot_uninstall", lambda *a, **k: None)
        CliRunner().invoke(feature_attach, [f"splent_io/{FEATURE}", "v1.0.0"])
        result = CliRunner().invoke(feature_remove, [FEATURE], input="y\n")
        assert result.exit_code == 0, result.output
        assert "distributions" not in _product(cached)["tool"]["splent"]

    def test_detach_forgets_it(self, cached, monkeypatch):
        import splent_cli.commands.feature.feature_detach as detach_module

        monkeypatch.setattr(detach_module, "hot_uninstall", lambda *a, **k: None)
        CliRunner().invoke(feature_attach, [f"splent_io/{FEATURE}", "v1.0.0"])
        CliRunner().invoke(
            feature_detach, [f"splent_io/{FEATURE}", "v1.0.0"], input="y\n"
        )
        assert "distributions" not in _product(cached)["tool"]["splent"]


class TestProductionInstallsIt:
    @pytest.fixture
    def product(self, tmp_path, monkeypatch):
        (tmp_path / "app").mkdir()
        (tmp_path / "app" / "pyproject.toml").write_text(
            "[tool.splent]\n"
            f'features = ["splent_io/{FEATURE}@v1.0.0", '
            '"splent_io/splent_feature_auth@v1.7.0"]\n\n'
            "[tool.splent.distributions]\n"
            f'{FEATURE} = "{DIST}"\n'
        )
        monkeypatch.setattr(pip_module.context, "require_app", lambda: "app")
        monkeypatch.setattr(pip_module.context, "workspace", lambda: tmp_path)
        monkeypatch.setattr(pip_module, "_install_together", lambda *a, **k: None)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        return tmp_path

    def test_pip_install_uses_the_pypi_name(self, product, monkeypatch):
        calls = []
        monkeypatch.setattr(
            pip_module, "_pip_install", lambda spec: calls.append(spec) or (True, "")
        )
        result = CliRunner().invoke(pip_module.feature_pip_install, [])
        assert result.exit_code == 0, result.output
        assert calls == [f"{DIST}==1.0.0", "splent_feature_auth==1.7.0"]

    def test_the_git_fallback_names_the_same_distribution(self, product, monkeypatch):
        calls = []

        def pip(spec):
            calls.append(spec)
            if spec == f"{DIST}==1.0.0":
                return False, "ERROR: No matching distribution found for x"
            return True, ""

        monkeypatch.setattr(pip_module, "_pip_install", pip)
        result = CliRunner().invoke(pip_module.feature_pip_install, [])
        assert result.exit_code == 0, result.output
        assert any(c.startswith(f"{DIST} @ git+") for c in calls)

    def test_preflight_asks_pypi_about_the_pypi_name(self, product, monkeypatch):
        asked = []
        monkeypatch.setattr(
            preflight,
            "_check_pypi_exists",
            lambda package, version: asked.append((package, version)) or True,
        )
        assert preflight._check_features_ready(
            str(product), str(product / "app"), interactive=False
        )
        assert (DIST, "v1.0.0") in asked


class TestReleaseBody:
    def test_install_line_names_the_pypi_name(self):
        body = release.release_body(
            f"alice/{FEATURE}", "v1.0.0", on_pypi=True, package=DIST
        )
        assert f"pip install {DIST}==1.0.0" in body

    def test_defaults_to_the_repository_name(self):
        body = release.release_body(f"alice/{FEATURE}", "v1.0.0")
        assert f"pip install {FEATURE}==1.0.0" in body


class TestSnapshotFollowsOrigin:
    def test_the_snapshot_is_cloned_from_the_repository_that_was_tagged(
        self, tmp_path, monkeypatch
    ):
        from splent_cli.commands.feature import feature_release as fr

        cloned = []
        monkeypatch.setattr(fr, "run", lambda cmd, **k: cloned.append(cmd) or None)
        monkeypatch.setattr(
            "splent_cli.utils.cache_utils.make_feature_readonly", lambda p: None
        )
        fr.create_versioned_snapshot(
            "splent_io", FEATURE, "v1.0.0", str(tmp_path), repo=f"alice/{FEATURE}"
        )
        url = cloned[0][-2]
        assert f"alice/{FEATURE}" in url
        assert (
            str(tmp_path / ".splent_cache" / "features" / "splent_io") in cloned[0][-1]
        )
