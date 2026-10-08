"""feature:detach: guards, pin dropping and the undeclared-version case."""

import tomllib

import pytest
from click.testing import CliRunner

import splent_cli.commands.feature.feature_detach as detach_module
from splent_cli.commands.feature.feature_detach import feature_detach
from splent_cli.utils.manifest import read_manifest, set_feature_state

AUTH = "splent_feature_auth"


@pytest.fixture(autouse=True)
def no_docker(monkeypatch):
    from splent_cli.services import compose

    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)


@pytest.fixture
def uninstalls(monkeypatch):
    calls = []
    monkeypatch.setattr(detach_module, "hot_uninstall", lambda *a, **k: calls.append(a))
    return calls


def _product(ws, features=(), dev=()):
    def toml_list(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    (ws / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = {toml_list(features)}\n"
        f"features_dev = {toml_list(dev)}\n"
    )


def _attached(ws, name=AUTH, version="v1.2.0", state="declared", requires=None):
    """A pinned feature: cache snapshot, product link and manifest record."""
    leaf = f"{name}@{version}"
    snap = ws / ".splent_cache" / "features" / "splent_io" / leaf
    snap.mkdir(parents=True)
    contract = ""
    if requires is not None:
        contract = (
            "[tool.splent.contract.requires]\nfeatures = ["
            + ", ".join(f'"{r}"' for r in requires)
            + "]\n"
        )
    (snap / "pyproject.toml").write_text(contract)
    links = ws / "test_app" / "features" / "splent_io"
    links.mkdir(parents=True, exist_ok=True)
    link = links / leaf
    link.symlink_to(snap)
    set_feature_state(
        str(ws / "test_app"),
        "test_app",
        f"splent_io/{leaf}",
        state,
        namespace="splent_io",
        name=name,
        version=version,
        mode="pinned",
    )
    return link


def _lists(ws):
    return tomllib.loads((ws / "test_app" / "pyproject.toml").read_text())["tool"][
        "splent"
    ]


class TestUndeclaredVersion:
    def test_has_no_side_effects_and_lists_what_is_declared(
        self, product_workspace, uninstalls
    ):
        ws = product_workspace
        _product(ws, features=[f"splent-io/{AUTH}@v1.2.0"])
        link = _attached(ws)
        before = (ws / "test_app" / "pyproject.toml").read_text()

        result = CliRunner().invoke(feature_detach, [f"splent-io/{AUTH}", "v1.1.0"])

        assert result.exit_code == 1
        assert "auth@v1.1.0 is not attached" in result.output
        assert f"splent-io/{AUTH}@v1.2.0" in result.output
        assert "removed from pyproject.toml" not in result.output
        assert uninstalls == []
        assert link.is_symlink()
        assert (ws / "test_app" / "pyproject.toml").read_text() == before
        assert (
            f"splent_io/{AUTH}@v1.2.0"
            in read_manifest(str(ws / "test_app"))["features"]
        )

    def test_a_feature_not_declared_at_all(self, product_workspace, uninstalls):
        _product(product_workspace, features=[])

        result = CliRunner().invoke(feature_detach, [AUTH, "v1.2.0"])

        assert result.exit_code == 1
        assert "not declared" in result.output
        assert uninstalls == []


class TestStateGuard:
    def test_an_active_feature_is_detached(self, product_workspace, uninstalls):
        ws = product_workspace
        _product(ws, features=[f"splent-io/{AUTH}@v1.2.0"])
        link = _attached(ws, state="active")

        result = CliRunner().invoke(feature_detach, [f"splent-io/{AUTH}", "v1.2.0"])

        assert result.exit_code == 0, result.output
        assert not link.is_symlink()
        assert _lists(ws)["features"] == [f"splent-io/{AUTH}"]
        assert uninstalls

    def test_a_migrated_feature_is_refused(self, product_workspace, uninstalls):
        ws = product_workspace
        _product(ws, features=[f"splent-io/{AUTH}@v1.2.0"])
        link = _attached(ws, state="migrated")

        result = CliRunner().invoke(feature_detach, [f"splent-io/{AUTH}", "v1.2.0"])

        assert result.exit_code == 1
        assert "state: migrated" in result.output
        assert "db:rollback" in result.output
        assert link.is_symlink()
        assert _lists(ws)["features"] == [f"splent-io/{AUTH}@v1.2.0"]
        assert uninstalls == []

    def test_force_skips_the_guards(self, product_workspace, uninstalls):
        ws = product_workspace
        _product(ws, features=[f"splent-io/{AUTH}@v1.2.0"])
        _attached(ws, state="migrated")

        result = CliRunner().invoke(
            feature_detach, [f"splent-io/{AUTH}", "v1.2.0", "--force"]
        )

        assert result.exit_code == 0, result.output
        assert _lists(ws)["features"] == [f"splent-io/{AUTH}"]


class TestDependencyGuard:
    def test_refuses_while_a_pinned_feature_requires_it(
        self, product_workspace, uninstalls
    ):
        ws = product_workspace
        _product(
            ws,
            features=[
                f"splent-io/{AUTH}@v1.2.0",
                "splent-io/splent_feature_admin@v1.4.0",
            ],
        )
        link = _attached(ws)
        _attached(ws, name="splent_feature_admin", version="v1.4.0", requires=["auth"])

        result = CliRunner().invoke(feature_detach, [f"splent-io/{AUTH}", "v1.2.0"])

        assert result.exit_code == 1
        assert "Cannot detach 'auth'" in result.output
        assert "splent_feature_admin" in result.output
        assert link.is_symlink()
        assert uninstalls == []


class TestPinDropping:
    def test_the_pin_is_dropped_in_features_dev(self, product_workspace, uninstalls):
        ws = product_workspace
        _product(
            ws,
            features=["splent-io/splent_feature_public"],
            dev=[f"splent_io/{AUTH}@v1.2.0"],
        )
        link = _attached(ws)

        result = CliRunner().invoke(feature_detach, [f"splent-io/{AUTH}", "v1.2.0"])

        assert result.exit_code == 0, result.output
        lists = _lists(ws)
        assert lists["features_dev"] == [f"splent_io/{AUTH}"]
        assert lists["features"] == ["splent-io/splent_feature_public"]
        assert not link.is_symlink()
        assert (
            f"splent_io/{AUTH}@v1.2.0"
            not in read_manifest(str(ws / "test_app"))["features"]
        )


class TestValidation:
    @pytest.mark.parametrize(
        "args",
        [
            [AUTH, "v1.0.0/../../.."],
            ["../..", "v1.0.0"],
            ["splent-io/../x", "v1.0.0"],
        ],
    )
    def test_unsafe_parts_are_refused(self, product_workspace, uninstalls, args):
        _product(product_workspace, features=[f"splent-io/{AUTH}@v1.0.0"])

        result = CliRunner().invoke(feature_detach, args)

        assert result.exit_code == 1
        assert "Invalid" in result.output
        assert uninstalls == []
