"""
Tests for the feature:remove command.
"""

import tomllib
import tomli_w
import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_remove import feature_remove


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture(autouse=True)
def no_web_container(monkeypatch):
    """No running web container, so hot_uninstall never calls the host's
    docker. Tests of the exec path patch hot_uninstall themselves."""
    from splent_cli.services import compose

    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)


def _declare(product_workspace, features):
    body = ", ".join(f'"{f}"' for f in features)
    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{body}]\n"
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


class TestValidation:
    def test_requires_splent_app(self, runner, workspace):
        result = runner.invoke(feature_remove, ["splent_feature_my"])
        assert result.exit_code == 1
        assert "SPLENT_APP" in result.output

    def test_missing_pyproject_exits(self, runner, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        (tmp_path / "test_app").mkdir()
        # No pyproject.toml

        result = runner.invoke(feature_remove, ["splent_feature_my"])
        assert result.exit_code == 1
        assert "pyproject.toml" in result.output


# ---------------------------------------------------------------------------
# Removing from pyproject.toml
# ---------------------------------------------------------------------------


class TestPyprojectUpdate:
    def _write_pyproject(self, path, features):
        data = {
            "project": {
                "name": "test_app",
                "version": "1.0.0",
            },
            "tool": {"splent": {"features": features}},
        }
        with open(path, "wb") as f:
            tomli_w.dump(data, f)

    def test_removes_existing_feature(self, runner, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(pyproject, ["splent_feature_my"])

        result = runner.invoke(feature_remove, ["splent_feature_my"])
        assert result.exit_code == 0
        assert "removed" in result.output.lower()

        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        features = data["tool"]["splent"]["features"]
        assert "splent_feature_my" not in features

    def test_feature_not_found_shows_info(self, runner, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(pyproject, ["splent_feature_other"])

        result = runner.invoke(feature_remove, ["splent_feature_my"])
        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_invalid_name_is_refused(self, runner, product_workspace):
        result = runner.invoke(feature_remove, ["my_feature"])
        assert result.exit_code == 1
        assert "Invalid feature name 'my_feature'" in result.output

    def test_namespaced_feature_removed(self, runner, product_workspace, monkeypatch):
        """With --namespace, entry is ns_safe/feature_name."""
        monkeypatch.delenv("GITHUB_USER", raising=False)
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(pyproject, ["myorg/splent_feature_my"])

        result = runner.invoke(
            feature_remove, ["splent_feature_my", "--namespace", "myorg"]
        )
        assert result.exit_code == 0
        assert "removed" in result.output.lower()


# ---------------------------------------------------------------------------
# Symlink removal
# ---------------------------------------------------------------------------


class TestSymlinkRemoval:
    def test_removes_existing_symlink(self, runner, product_workspace, monkeypatch):
        # Ensure predictable org: no GITHUB_USER → org = "splent-io" → org_safe = "splent_io"
        monkeypatch.delenv("GITHUB_USER", raising=False)
        _declare(product_workspace, ["splent_feature_my"])
        link_dir = product_workspace / "test_app" / "features" / "splent_io"
        link_dir.mkdir(parents=True)
        target = product_workspace / "some_feature"
        target.mkdir()
        link = link_dir / "splent_feature_my"
        link.symlink_to(target)

        result = runner.invoke(feature_remove, ["splent_feature_my"])
        assert result.exit_code == 0
        assert not link.is_symlink()

    def test_missing_symlink_does_not_crash(
        self, runner, product_workspace, monkeypatch
    ):
        monkeypatch.delenv("GITHUB_USER", raising=False)
        _declare(product_workspace, ["splent_feature_nolink"])
        result = runner.invoke(feature_remove, ["splent_feature_nolink"])
        assert result.exit_code == 0


# ---------------------------------------------------------------------------
# Success message
# ---------------------------------------------------------------------------


class TestSuccessMessage:
    def test_always_shows_success_at_end(self, runner, product_workspace):
        _declare(product_workspace, ["splent_feature_my"])
        result = runner.invoke(feature_remove, ["splent_feature_my"])
        assert result.exit_code == 0
        assert "done" in result.output.lower()


# ---------------------------------------------------------------------------
# Env-scoped lists: features_dev / features_prod
# ---------------------------------------------------------------------------


class TestEnvScopedLists:
    def _write_pyproject(self, path, features=None, dev=None, prod=None):
        splent = {}
        if features is not None:
            splent["features"] = features
        if dev is not None:
            splent["features_dev"] = dev
        if prod is not None:
            splent["features_prod"] = prod
        data = {
            "project": {"name": "test_app", "version": "1.0.0"},
            "tool": {"splent": splent},
        }
        with open(path, "wb") as f:
            tomli_w.dump(data, f)

    def _lists(self, path):
        with open(path, "rb") as f:
            return tomllib.load(f)["tool"]["splent"]

    def test_removes_dev_only_entry_without_flags(self, runner, product_workspace):
        """A feature declared only in features_dev must be removable."""
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject, features=[], dev=["splent-io/splent_feature_admin"]
        )

        result = runner.invoke(
            feature_remove, ["splent_feature_admin", "-n", "splent-io"]
        )
        assert result.exit_code == 0
        assert "removed from features_dev" in result.output
        assert self._lists(pyproject)["features_dev"] == []

    def test_removes_prod_only_entry_without_flags(self, runner, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject, features=[], prod=["splent-io/splent_feature_admin"]
        )

        result = runner.invoke(feature_remove, ["splent_feature_admin"])
        assert result.exit_code == 0
        assert "removed from features_prod" in result.output
        assert self._lists(pyproject)["features_prod"] == []

    def test_dev_flag_restricts_removal(self, runner, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject,
            features=["splent-io/splent_feature_admin"],
            dev=["splent-io/splent_feature_admin"],
        )

        result = runner.invoke(feature_remove, ["splent_feature_admin", "--dev"])
        assert result.exit_code == 0

        lists = self._lists(pyproject)
        assert lists["features_dev"] == []
        assert lists["features"] == ["splent-io/splent_feature_admin"]

    def test_still_declared_elsewhere_keeps_its_symlink(
        self, runner, product_workspace
    ):
        """--dev must not tear down what the surviving declaration needs."""
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject,
            features=["splent-io/splent_feature_admin"],
            dev=["splent-io/splent_feature_admin"],
        )

        link_dir = product_workspace / "test_app" / "features" / "splent_io"
        link_dir.mkdir(parents=True)
        target = product_workspace / "splent_feature_admin"
        target.mkdir()
        link = link_dir / "splent_feature_admin"
        link.symlink_to(target)

        result = runner.invoke(feature_remove, ["splent_feature_admin", "--dev"])
        assert result.exit_code == 0
        assert link.is_symlink()

    def test_dev_flag_reports_where_the_entry_actually_is(
        self, runner, product_workspace
    ):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject, features=["splent-io/splent_feature_admin"], dev=[]
        )

        result = runner.invoke(feature_remove, ["splent_feature_admin", "--dev"])
        assert result.exit_code == 0
        assert "not in features_dev" in result.output
        assert "features" in result.output
        # Nothing was removed from the list it really lives in.
        assert self._lists(pyproject)["features"] == ["splent-io/splent_feature_admin"]

    def test_pinned_entry_is_removed(self, runner, product_workspace):
        """The entry may be pinned; the version must not stop the removal."""
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject, features=[], dev=["splent_io/splent_feature_admin@v1.2.0"]
        )

        result = runner.invoke(feature_remove, ["splent_feature_admin"])
        assert result.exit_code == 0
        assert self._lists(pyproject)["features_dev"] == []

    def test_removes_versioned_symlink_too(self, runner, product_workspace):
        pyproject = product_workspace / "test_app" / "pyproject.toml"
        self._write_pyproject(
            pyproject, features=[], dev=["splent-io/splent_feature_admin@v1.2.0"]
        )

        link_dir = product_workspace / "test_app" / "features" / "splent_io"
        link_dir.mkdir(parents=True)
        target = product_workspace / "splent_feature_admin"
        target.mkdir()
        link = link_dir / "splent_feature_admin@v1.2.0"
        link.symlink_to(target)

        result = runner.invoke(feature_remove, ["splent_feature_admin"])
        assert result.exit_code == 0
        assert not link.is_symlink()


# ---------------------------------------------------------------------------
# The migration guard sees pinned features
# ---------------------------------------------------------------------------


class TestMigrationGuardOnPinnedFeature:
    """The manifest is keyed on the version, the guard used to look up the
    bare key, so a pinned feature with applied migrations was removed without
    a word."""

    def _pinned_and_migrated(self, product_workspace, state="migrated"):
        from splent_cli.utils.manifest import set_feature_state

        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\n\n'
            '[tool.splent]\nfeatures = ["splent_io/splent_feature_notes@v1.0.0"]\n'
        )
        set_feature_state(
            str(product_workspace / "test_app"),
            "test_app",
            "splent_io/splent_feature_notes@v1.0.0",
            state,
            namespace="splent_io",
            name="splent_feature_notes",
            version="v1.0.0",
            mode="pinned",
        )

    def test_it_refuses_and_names_the_rollback(self, runner, product_workspace):
        self._pinned_and_migrated(product_workspace)

        result = runner.invoke(feature_remove, ["splent_feature_notes"])

        assert result.exit_code == 1
        assert "db:rollback" in result.output
        pyproject = (product_workspace / "test_app" / "pyproject.toml").read_text()
        assert "splent_feature_notes@v1.0.0" in pyproject

    def test_an_active_feature_is_removed(self, runner, product_workspace, monkeypatch):
        """Active is the state of every feature whose app has started, so it
        blocks nothing. Tutorial 5 removes an active feature."""
        import splent_cli.commands.feature.feature_remove as remove_module

        monkeypatch.setattr(remove_module, "hot_uninstall", lambda *a, **k: None)
        self._pinned_and_migrated(product_workspace, state="active")

        result = runner.invoke(feature_remove, ["splent_feature_notes"])

        assert result.exit_code == 0, result.output

    def test_force_still_removes_it(self, runner, product_workspace, monkeypatch):
        import splent_cli.commands.feature.feature_remove as remove_module

        monkeypatch.setattr(remove_module, "hot_uninstall", lambda *a, **k: None)
        self._pinned_and_migrated(product_workspace)

        result = runner.invoke(feature_remove, ["splent_feature_notes", "--force"])

        assert result.exit_code == 0, result.output
        pyproject = (product_workspace / "test_app" / "pyproject.toml").read_text()
        assert "splent_feature_notes" not in pyproject


# ---------------------------------------------------------------------------
# Tables left behind
# ---------------------------------------------------------------------------


class TestTablesLeftBehind:
    """Active blocks nothing, so removing a feature in use left its tables in
    the database without a word."""

    NAME = "splent_feature_notes"

    def _use(self, product_workspace, state, version=None, migrations=True):
        from splent_cli.utils.manifest import set_feature_state

        leaf = f"{self.NAME}@{version}" if version else self.NAME
        product = product_workspace / "test_app"
        _declare(product_workspace, [f"splent-io/{leaf}"])
        checkout = product_workspace / "checkouts" / leaf
        versions = (
            checkout / "src" / "splent_io" / self.NAME / "migrations" / "versions"
        )
        versions.mkdir(parents=True)
        if migrations:
            (versions / "0001_notes.py").write_text("")
        link = product / "features" / "splent_io" / leaf
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(checkout)
        set_feature_state(
            str(product),
            "test_app",
            f"splent_io/{leaf}",
            state,
            namespace="splent_io",
            name=self.NAME,
            version=version,
        )

    def test_a_feature_in_use_says_so_and_how_to_drop_them(
        self, runner, product_workspace
    ):
        self._use(product_workspace, "active")
        result = runner.invoke(feature_remove, [self.NAME])
        assert result.exit_code == 0, result.output
        assert "tables it created stay in the database" in result.output
        steps = [
            "splent feature:add splent-io/splent_feature_notes",
            "splent db:rollback splent_feature_notes --to-base",
            "splent feature:remove splent-io/splent_feature_notes",
        ]
        places = [result.output.index(step) for step in steps]
        assert places == sorted(places)

    def test_a_pinned_one_is_attached_back_at_its_version(
        self, runner, product_workspace
    ):
        self._use(product_workspace, "active", version="v1.0.0")
        result = runner.invoke(feature_remove, [self.NAME])
        assert (
            "splent feature:attach splent-io/splent_feature_notes v1.0.0"
            in result.output
        )

    def test_forcing_past_the_guard_says_it_too(self, runner, product_workspace):
        self._use(product_workspace, "migrated")
        result = runner.invoke(feature_remove, [self.NAME, "--force"])
        assert result.exit_code == 0, result.output
        assert "stay in the database" in result.output

    @pytest.mark.parametrize("state", ["declared", "installed"])
    def test_nothing_after_a_rollback(self, runner, product_workspace, state):
        self._use(product_workspace, state)
        result = runner.invoke(feature_remove, [self.NAME])
        assert result.exit_code == 0, result.output
        assert "stay in the database" not in result.output

    def test_nothing_without_migrations(self, runner, product_workspace):
        self._use(product_workspace, "active", migrations=False)
        result = runner.invoke(feature_remove, [self.NAME])
        assert result.exit_code == 0, result.output
        assert "stay in the database" not in result.output

    def test_no_message_recommends_more_steps_than_there_are(self):
        """Alembic refuses to go back further than the first migration, so
        --steps 999 never rolled anything back. --to-base does."""
        from pathlib import Path

        import splent_cli

        source = Path(splent_cli.__file__).parent
        assert [p for p in source.rglob("*.py") if "--steps 999" in p.read_text()] == []
