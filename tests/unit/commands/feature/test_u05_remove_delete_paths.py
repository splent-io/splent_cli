"""feature:remove and cache:clear stay inside their own directories.

* Deleting a version holding '..' used to rmtree the workspace.
* feature:remove with '..' in the name used to unlink the workspace .env.
* feature:remove of a name declared under another namespace used to
  pip-uninstall it from the web container anyway.
* The dependency guard of feature:remove never fired on real contracts.
"""

from pathlib import Path

import pytest
from click.testing import CliRunner

import splent_cli.commands.feature.feature_remove as remove_module
from splent_cli.commands.cache.cache_clear import cache_clear
from splent_cli.commands.feature.feature_remove import feature_remove
from splent_cli.utils.feature_utils import (
    feature_ref_error,
    remove_feature_link,
)
from splent_cli.utils.manifest import read_manifest, set_feature_state


@pytest.fixture(autouse=True)
def no_docker(monkeypatch):
    """No web container: hot_uninstall must never reach the host's docker."""
    from splent_cli.services import compose

    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)


@pytest.fixture
def uninstalls(monkeypatch):
    calls = []
    monkeypatch.setattr(remove_module, "hot_uninstall", lambda *a, **k: calls.append(a))
    return calls


def _write_features(ws, features):
    body = ", ".join(f'"{f}"' for f in features)
    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{body}]\n"
    )


# ---------------------------------------------------------------------------
# Shared validator
# ---------------------------------------------------------------------------


class TestFeatureRefValidator:
    @pytest.mark.parametrize(
        "namespace", ["splent-io", "splent_io", "drorganvidez", "Org2"]
    )
    def test_valid_namespaces(self, namespace):
        assert feature_ref_error(namespace=namespace) is None

    @pytest.mark.parametrize(
        "namespace", ["..", "a/b", "", "-io", "my.org", "../..", "/abs"]
    )
    def test_invalid_namespaces(self, namespace):
        assert "Invalid namespace" in feature_ref_error(namespace=namespace)

    @pytest.mark.parametrize(
        "name", ["splent_feature_auth", "splent_feature_auth_2fa", "splent_feature_x"]
    )
    def test_valid_names(self, name):
        assert feature_ref_error(name=name) is None

    @pytest.mark.parametrize(
        "name",
        [
            "../../../.env",
            "splent_feature_my-notes",
            "notes",
            "splent_feature_x@v1",
            "splent_feature_",
            "splent_feature_Auth",
            "splent_feature_a/b",
        ],
    )
    def test_invalid_names(self, name):
        assert "Invalid feature name" in feature_ref_error(name=name)

    @pytest.mark.parametrize("version", ["v1.2.0", "1.0.0", "v2.0.0-rc_1"])
    def test_valid_versions(self, version):
        assert feature_ref_error(version=version) is None

    @pytest.mark.parametrize(
        "version", ["v1.0.0/../../../..", "..", "v1..0", "a/b", "", "v1 0"]
    )
    def test_invalid_versions(self, version):
        assert "Invalid version" in feature_ref_error(version=version)


# ---------------------------------------------------------------------------
# remove_feature_link
# ---------------------------------------------------------------------------


class TestRemoveFeatureLink:
    def test_a_regular_file_is_never_unlinked(self, tmp_path):
        links = tmp_path / "app" / "features" / "splent_io"
        links.mkdir(parents=True)
        stray = links / "splent_feature_auth"
        stray.write_text("not a link")

        assert (
            remove_feature_link(str(tmp_path / "app"), "splent_io", stray.name) is False
        )
        assert stray.exists()

    def test_a_name_escaping_the_namespace_dir_is_left_alone(self, tmp_path):
        (tmp_path / "app" / "features" / "splent_io").mkdir(parents=True)
        env = tmp_path / ".env"
        env.write_text("TOKEN=secret\n")

        removed = remove_feature_link(
            str(tmp_path / "app"), "splent_io", "../../../.env"
        )

        assert removed is False
        assert env.read_text() == "TOKEN=secret\n"

    def test_a_symlink_outside_the_namespace_dir_is_left_alone(self, tmp_path):
        (tmp_path / "app" / "features" / "splent_io").mkdir(parents=True)
        target = tmp_path / "target"
        target.mkdir()
        outside = tmp_path / "app" / "link"
        outside.symlink_to(target)

        removed = remove_feature_link(str(tmp_path / "app"), "splent_io", "../../link")

        assert removed is False
        assert outside.is_symlink()

    def test_the_feature_symlink_is_removed(self, tmp_path):
        links = tmp_path / "app" / "features" / "splent_io"
        links.mkdir(parents=True)
        target = tmp_path / "splent_feature_auth"
        target.mkdir()
        link = links / "splent_feature_auth@v1.0.0"
        link.symlink_to(target)

        assert remove_feature_link(
            str(tmp_path / "app"), "splent_io", "splent_feature_auth", "v1.0.0"
        )
        assert not link.is_symlink()
        assert target.is_dir()


# ---------------------------------------------------------------------------
# feature:remove
# ---------------------------------------------------------------------------


class TestRemoveRejectsUnsafeNames:
    @pytest.mark.parametrize(
        "args",
        [
            ["-n", "splent-io", "../../../.env"],
            ["-n", "splent-io", "../../pyproject.toml"],
            ["-n", "..", "splent_feature_auth"],
            ["splent_feature_x; touch /tmp/pwned"],
        ],
    )
    def test_refused_and_nothing_deleted(self, product_workspace, uninstalls, args):
        ws = product_workspace
        _write_features(ws, ["splent-io/splent_feature_auth"])
        (ws / "test_app" / "features" / "splent_io").mkdir(parents=True)
        pyproject_before = (ws / "test_app" / "pyproject.toml").read_text()

        result = CliRunner().invoke(feature_remove, args)

        assert result.exit_code == 1
        assert "Invalid" in result.output
        assert (ws / ".env").exists()
        assert (ws / "test_app" / "pyproject.toml").read_text() == pyproject_before
        assert uninstalls == []


class TestRemoveNotDeclared:
    def test_declared_under_another_namespace_has_no_side_effects(
        self, product_workspace, uninstalls
    ):
        ws = product_workspace
        _write_features(ws, ["drorganvidez/splent_feature_notes"])
        links = ws / "test_app" / "features" / "drorganvidez"
        links.mkdir(parents=True)
        (ws / "splent_feature_notes").mkdir()
        link = links / "splent_feature_notes"
        link.symlink_to(ws / "splent_feature_notes")
        pyproject_before = (ws / "test_app" / "pyproject.toml").read_text()

        result = CliRunner().invoke(feature_remove, ["splent_feature_notes"])

        assert result.exit_code == 1
        assert "not found" in result.output
        assert "drorganvidez/splent_feature_notes" in result.output
        assert "--namespace drorganvidez" in result.output
        assert uninstalls == []
        assert link.is_symlink()
        assert (ws / "test_app" / "pyproject.toml").read_text() == pyproject_before

    def test_not_declared_anywhere_has_no_side_effects(
        self, product_workspace, uninstalls
    ):
        ws = product_workspace
        _write_features(ws, [])
        set_feature_state(
            str(ws / "test_app"),
            "test_app",
            "splent_io/splent_feature_notes",
            "declared",
            namespace="splent_io",
            name="splent_feature_notes",
        )

        result = CliRunner().invoke(feature_remove, ["splent_feature_notes"])

        assert result.exit_code == 1
        assert "not found" in result.output
        assert uninstalls == []
        manifest = read_manifest(str(ws / "test_app"))
        assert "splent_io/splent_feature_notes" in manifest["features"]


class TestRemoveDependencyGuard:
    def _product_with_dependent(self, ws, *, pinned):
        _write_features(
            ws,
            [
                "splent-io/splent_feature_auth",
                "splent-io/splent_feature_admin@v1.4.0"
                if pinned
                else "splent-io/splent_feature_admin",
            ],
        )
        version = "v1.4.0" if pinned else None
        leaf = "splent_feature_admin@v1.4.0" if pinned else "splent_feature_admin"
        set_feature_state(
            str(ws / "test_app"),
            "test_app",
            f"splent_io/{leaf}",
            "active",
            namespace="splent_io",
            name="splent_feature_admin",
            version=version,
            mode="pinned" if pinned else "editable",
        )
        snap = ws / ".splent_cache" / "features" / "splent_io" / leaf
        snap.mkdir(parents=True)
        (snap / "pyproject.toml").write_text(
            '[tool.splent.contract.requires]\nfeatures = ["auth"]\n'
        )
        links = ws / "test_app" / "features" / "splent_io"
        links.mkdir(parents=True)
        (links / leaf).symlink_to(snap)

    @pytest.mark.parametrize("pinned", [True, False], ids=["pinned", "editable"])
    def test_refuses_while_a_real_contract_requires_it(
        self, product_workspace, uninstalls, pinned
    ):
        self._product_with_dependent(product_workspace, pinned=pinned)

        result = CliRunner().invoke(feature_remove, ["splent_feature_auth"])

        assert result.exit_code == 1
        assert "depend on it" in result.output
        assert "splent_feature_admin" in result.output
        assert uninstalls == []
        pyproject = (product_workspace / "test_app" / "pyproject.toml").read_text()
        assert "splent-io/splent_feature_auth" in pyproject

    def test_force_skips_it(self, product_workspace, uninstalls):
        self._product_with_dependent(product_workspace, pinned=True)

        result = CliRunner().invoke(feature_remove, ["splent_feature_auth", "--force"])

        assert result.exit_code == 0, result.output
        assert uninstalls


# ---------------------------------------------------------------------------
# cache:clear, which deletes one version
# ---------------------------------------------------------------------------


class TestDeleteStaysInTheCache:
    def _cache(self, ws):
        snap = ws / ".splent_cache" / "features" / "splent_io"
        (snap / "splent_feature_auth@v1.0.0").mkdir(parents=True)
        (snap / "splent_feature_auth@v2.0.0").mkdir()
        (ws / "precious.txt").write_text("keep me")
        return snap

    @pytest.mark.parametrize(
        "ref",
        [
            "splent_feature_auth@v1.0.0/../../../..",
            "splent_feature_auth@v1.0.0/../..",
            "splent-io/../../..@v1.0.0",
            "splent_io/../splent_feature_auth@v1.0.0",
        ],
    )
    def test_traversal_is_refused(self, workspace, ref):
        snap = self._cache(workspace)

        result = CliRunner().invoke(cache_clear, ["--feature", ref, "--yes"])

        assert result.exit_code == 2
        assert (workspace / "precious.txt").read_text() == "keep me"
        assert (snap / "splent_feature_auth@v1.0.0").is_dir()

    def test_a_symlinked_cache_entry_is_not_followed(self, workspace, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside")
        (outside / "data.txt").write_text("keep me")
        snap = workspace / ".splent_cache" / "features" / "splent_io"
        snap.mkdir(parents=True)
        (snap / "splent_feature_auth@v1.0.0").symlink_to(outside)

        CliRunner().invoke(
            cache_clear, ["--feature", "splent_feature_auth@v1.0.0", "--yes"]
        )

        assert (outside / "data.txt").read_text() == "keep me"

    def test_only_that_version_is_deleted(self, workspace):
        snap = self._cache(workspace)

        result = CliRunner().invoke(
            cache_clear, ["--feature", "splent-io/splent_feature_auth@v1.0.0", "--yes"]
        )

        assert result.exit_code == 0, result.output
        assert not (snap / "splent_feature_auth@v1.0.0").exists()
        assert (snap / "splent_feature_auth@v2.0.0").is_dir()
        assert Path(workspace / "precious.txt").exists()

    @pytest.mark.parametrize(
        "scope",
        [
            ["--feature", "splent_feature_auth@v1.0.0"],
            ["--feature", "splent_feature_auth"],
            ["--namespace", "splent-io"],
            [],
        ],
    )
    def test_it_says_which_products_use_it_before_asking(
        self, product_workspace, scope
    ):
        snap = self._cache(product_workspace)
        _write_features(product_workspace, ["splent-io/splent_feature_auth@v1.0.0"])

        result = CliRunner().invoke(cache_clear, scope, input="n\n")

        assert "splent_io/splent_feature_auth@v1.0.0 by test_app" in result.output
        assert "@v2.0.0 by" not in result.output
        assert "Get them back with: splent product:resolve" in result.output
        assert (snap / "splent_feature_auth@v1.0.0").is_dir()

    def test_nothing_is_said_of_a_version_nobody_uses(self, product_workspace):
        self._cache(product_workspace)
        _write_features(product_workspace, ["splent-io/splent_feature_auth@v1.0.0"])

        result = CliRunner().invoke(
            cache_clear, ["--feature", "splent_feature_auth@v2.0.0", "--yes"]
        )

        assert "In use" not in result.output
