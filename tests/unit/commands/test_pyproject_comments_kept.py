"""Every command that edits a product's pyproject.toml keeps its comments.

They all used to rewrite the whole file with tomli_w, which drops every
comment, blank line and quote style. feature:unlock erased the comments in
the marketplace's [tool.splent.config], which explain why each value is what
it is. Each test runs one command against a pyproject with comments at the
top, in the features list and in [tool.splent.config], and checks that the
comments survive, the config section is byte for byte the same and the data
is what the command meant to write.
"""

import os
import tomllib
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

AUTH = "splent_feature_auth"
NOTES = "splent_feature_notes"

HEADER = """\
# test_app. Read the notes in [tool.splent.config] before editing.
[project]
name = "test_app"
version = "1.0.0"

[tool.splent]
spl = "MySpl"
# Base features, loaded in every environment.
features = [
    # Auth first, everything else needs it.
    "splent_io/splent_feature_auth@v1.0.0",  # pinned for the deploy
"""

CONFIG = """
[tool.splent.config]
# Uploads stay small, the VM disk is tiny.
MAX_UPLOAD_MB = 5  # agreed with ops
"""

COMMENTS = (
    "# test_app. Read the notes in [tool.splent.config] before editing.",
    "# Base features, loaded in every environment.",
    "# Auth first, everything else needs it.",
    "# Uploads stay small, the VM disk is tiny.",
    "# agreed with ops",
)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture(autouse=True)
def no_web_container(monkeypatch):
    """No running web container, so no hot (un)install reaches docker."""
    from splent_cli.services import compose

    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def default_namespace(monkeypatch):
    monkeypatch.delenv("SPLENT_FORGE_USER", raising=False)
    monkeypatch.delenv("GITHUB_USER", raising=False)


def _product(ws, *more_entries, tail=""):
    body = "".join(f'    "{entry}",\n' for entry in more_entries)
    path = ws / "test_app" / "pyproject.toml"
    path.write_text(HEADER + body + "]\n" + tail + CONFIG)
    return path


def _check(path, *, pinned_auth=True):
    """The comments and the config section survived; returns tool.splent."""
    text = path.read_text()
    for comment in COMMENTS:
        assert comment in text, f"{comment!r} was lost:\n{text}"
    if pinned_auth:
        assert "# pinned for the deploy" in text, text
    assert CONFIG in text, text
    splent = tomllib.loads(text)["tool"]["splent"]
    assert splent["spl"] == "MySpl"
    assert splent["config"] == {"MAX_UPLOAD_MB": 5}
    return splent


def _cache(ws, name, version, project_name=None, ns="splent_io"):
    d = ws / ".splent_cache" / "features" / ns / f"{name}@{version}"
    d.mkdir(parents=True)
    (d / "pyproject.toml").write_text(
        f'[project]\nname = "{project_name or name}"\nversion = "1.0.0"\n'
    )
    return d


class TestFeatureCommands:
    def test_feature_add(self, runner, product_workspace):
        from splent_cli.commands.feature.feature_add import feature_add

        path = _product(product_workspace)
        (product_workspace / NOTES).mkdir()

        result = runner.invoke(feature_add, [f"splent_io/{NOTES}"])

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"] == [
            f"splent_io/{AUTH}@v1.0.0",
            f"splent_io/{NOTES}",
        ]

    def test_feature_attach(self, runner, product_workspace):
        from splent_cli.commands.feature.feature_attach import feature_attach

        path = _product(product_workspace, f"splent_io/{NOTES}@v1.0.0")
        _cache(product_workspace, NOTES, "v1.1.0", project_name="notes-alice")

        result = runner.invoke(feature_attach, [f"splent_io/{NOTES}", "v1.1.0"])

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"] == [
            f"splent_io/{AUTH}@v1.0.0",
            f"splent_io/{NOTES}@v1.1.0",
        ]
        assert splent["distributions"] == {NOTES: "notes-alice"}

    def test_feature_detach(self, runner, product_workspace, monkeypatch):
        import splent_cli.commands.feature.feature_detach as detach_module

        monkeypatch.setattr(detach_module, "hot_uninstall", lambda *a, **k: None)
        path = _product(
            product_workspace,
            f"splent_io/{NOTES}@v1.2.0",
            tail=f'\n[tool.splent.distributions]\n{NOTES} = "notes-alice"\n',
        )
        _cache(product_workspace, NOTES, "v1.2.0")

        result = runner.invoke(
            detach_module.feature_detach, [f"splent_io/{NOTES}", "v1.2.0"]
        )

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"] == [
            f"splent_io/{AUTH}@v1.0.0",
            f"splent_io/{NOTES}",
        ]
        assert "distributions" not in splent

    def test_feature_remove(self, runner, product_workspace):
        from splent_cli.commands.feature.feature_remove import feature_remove

        path = _product(product_workspace, f"splent_io/{NOTES}")

        result = runner.invoke(feature_remove, [NOTES])

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"] == [f"splent_io/{AUTH}@v1.0.0"]

    def test_feature_pin(self, runner, product_workspace):
        from splent_cli.commands.feature.feature_pin import feature_pin

        path = _product(product_workspace, f"splent_io/{NOTES}")
        _cache(product_workspace, NOTES, "v1.0.0")

        result = runner.invoke(feature_pin, [])

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"] == [
            f"splent_io/{AUTH}@v1.0.0",
            f"splent_io/{NOTES}@v1.0.0",
        ]

    def test_feature_unlock(self, product_workspace):
        from splent_cli.commands.feature.feature_unlock import (
            replace_pyproject_reference,
        )

        path = _product(product_workspace, f"splent_io/{NOTES}")

        replace_pyproject_reference(str(path), AUTH, "v1.0.0")

        splent = _check(path)
        assert splent["features"] == [f"splent_io/{AUTH}", f"splent_io/{NOTES}"]

    def test_feature_rename(self, runner, product_workspace):
        from splent_cli.commands.feature.feature_rename import feature_rename

        root = product_workspace / "splent_feature_notepad"
        pkg = root / "src" / "splent_io" / "splent_feature_notepad"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_notepad"\n\n[tool.splent.contract]\n'
        )
        path = _product(product_workspace, "splent_io/splent_feature_notepad")

        result = runner.invoke(feature_rename, ["notepad", "notes"])

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"] == [f"splent_io/{AUTH}@v1.0.0", f"splent_io/{NOTES}"]


UVL = """features
    Root
        optional
            a {org 'splent-io', package 'splent_feature_a'}
            b {org 'splent-io', package 'splent_feature_b'}

constraints
    a => b
"""


class TestProductCommands:
    def test_product_missing_add(self, runner, product_workspace, monkeypatch):
        from splent_cli.commands.product.product_missing import product_missing
        from splent_cli.services import missing_features as ar

        uvl = product_workspace / "model.uvl"
        uvl.write_text(UVL)
        monkeypatch.setattr(ar, "_resolve_uvl_path", lambda ws, app, data: str(uvl))
        monkeypatch.setattr(
            ar,
            "_list_all_features_from_uvl",
            lambda p: (["Root", "a", "b"], "Root"),
        )
        path = _product(product_workspace, "splent-io/splent_feature_a")

        result = runner.invoke(product_missing, ["--add", "--yes"])

        assert result.exit_code == 0, result.output
        splent = _check(path)
        assert splent["features"][:2] == [
            f"splent_io/{AUTH}@v1.0.0",
            "splent-io/splent_feature_a",
        ]
        assert len(splent["features"]) == 3
        assert "splent_feature_b" in splent["features"][2]

    def test_product_configure(self, runner, product_workspace, monkeypatch):
        import splent_cli.commands.product.product_configure as pc
        from tests.conftest import make_spl_working_copy
        from tests.unit.commands.product.test_product_configure_atomic import (
            _make_model,
            _patch_flow,
        )

        path = _product(product_workspace, "stale/old@v0.0.1")
        make_spl_working_copy(product_workspace, "MySpl", "features\n\tMyProduct\n")
        cache = product_workspace / ".splent_cache" / "features" / "splent_io"
        (cache / f"{AUTH}@v1.2.3").mkdir(parents=True)
        _patch_flow(monkeypatch, _make_model(), selected={"Auth"}, pip_run=MagicMock())

        result = runner.invoke(pc.product_configure, input="y\n")

        assert result.exit_code == 0, result.output
        # The configuration replaces the list, so the pinned entry and its
        # comment go; everything around the list stays.
        splent = _check(path, pinned_auth=False)
        assert splent["features"] == [f"splent-io/{AUTH}@v1.2.3"]
        assert splent["features_dev"] == []
        assert splent["features_prod"] == []
        assert os.path.isfile(str(path) + ".bak")


LEGACY = """\
# Old product, from before [tool.splent].
[project]
name = "test_app"
version = "1.0.0"

[project.optional-dependencies]
# The features it ships.
features = [
    "splent_io/splent_feature_auth@v1.0.0",  # pinned for the deploy
]

# Sources live under src.
[tool.setuptools.package-dir]
"" = "src"
"""


class TestTablesOnlyImpliedBySubTables:
    """[tool] or [tool.splent] implied by a sub-table header is plain TOML.

    The editor refused both as tables "written with dotted keys", so a legacy
    product could no longer get a feature added at all.
    """

    def test_feature_add_moves_a_legacy_product_to_tool_splent(
        self, runner, product_workspace
    ):
        from splent_cli.commands.feature.feature_add import feature_add

        path = product_workspace / "test_app" / "pyproject.toml"
        path.write_text(LEGACY)
        (product_workspace / NOTES).mkdir()

        result = runner.invoke(feature_add, [f"splent_io/{NOTES}"])

        assert result.exit_code == 0, result.output
        text = path.read_text()
        assert "# Old product, from before [tool.splent]." in text
        assert (
            '# Sources live under src.\n[tool.setuptools.package-dir]\n"" = "src"\n'
            in text
        )
        data = tomllib.loads(text)
        assert data["tool"]["splent"]["features"] == [
            f"splent_io/{AUTH}@v1.0.0",
            f"splent_io/{NOTES}",
        ]
        assert "features" not in data["project"]["optional-dependencies"]
        assert data["tool"]["setuptools"] == {"package-dir": {"": "src"}}

    def test_feature_add_with_a_config_table_and_no_tool_splent_header(
        self, runner, product_workspace
    ):
        from splent_cli.commands.feature.feature_add import feature_add

        path = product_workspace / "test_app" / "pyproject.toml"
        path.write_text('[project]\nname = "test_app"\nversion = "1.0.0"\n' + CONFIG)
        (product_workspace / NOTES).mkdir()

        result = runner.invoke(feature_add, [f"splent_io/{NOTES}"])

        assert result.exit_code == 0, result.output
        text = path.read_text()
        assert CONFIG in text, text
        splent = tomllib.loads(text)["tool"]["splent"]
        assert splent["features"] == [f"splent_io/{NOTES}"]
        assert splent["config"] == {"MAX_UPLOAD_MB": 5}


DOTTED = """\
[project]
name = "test_app"
version = "1.0.0"

[tool]
# Written with dotted keys, which the editor cannot add a table under.
splent.features = ["splent_io/splent_feature_notes@v1.0.0"]
"""


class TestARefusalChangesNothing:
    """When the pyproject edit is refused, nothing else has been done yet."""

    def test_feature_attach(self, runner, product_workspace):
        from splent_cli.commands.feature.feature_attach import feature_attach

        path = product_workspace / "test_app" / "pyproject.toml"
        path.write_text(DOTTED)
        _cache(product_workspace, NOTES, "v1.0.0")
        _cache(product_workspace, NOTES, "v1.1.0", project_name="notes-alice")
        links = product_workspace / "test_app" / "features" / "splent_io"
        links.mkdir(parents=True)
        old_link = links / f"{NOTES}@v1.0.0"
        old_link.symlink_to(
            product_workspace
            / ".splent_cache"
            / "features"
            / "splent_io"
            / f"{NOTES}@v1.0.0"
        )

        result = runner.invoke(feature_attach, [f"splent_io/{NOTES}", "v1.1.0"])

        assert result.exit_code != 0, result.output
        assert "was left as it was" in result.output + result.stderr
        assert path.read_text() == DOTTED
        assert os.path.islink(old_link)
        assert sorted(os.listdir(links)) == [f"{NOTES}@v1.0.0"]

    def test_feature_unlock_rolls_back_its_copy(
        self, runner, product_workspace, monkeypatch
    ):
        from splent_cli.commands.feature import feature_unlock as module
        from splent_cli.utils.toml_edit import TomlEditError

        path = _product(product_workspace, f"splent_io/{NOTES}@v1.0.0")
        before = path.read_text()
        _cache(product_workspace, NOTES, "v1.0.0")
        monkeypatch.setattr(module, "ensure_git_main", lambda *a, **k: None)
        monkeypatch.setattr(module, "_hot_reinstall", lambda *a, **k: None)
        monkeypatch.setattr(module, "_compile_assets", lambda *a, **k: None)
        monkeypatch.setattr(module, "_warn_no_push_access", lambda *a, **k: None)

        def refuse(*a, **k):
            raise TomlEditError(f"{path} was left as it was, because of a test")

        monkeypatch.setattr(module, "replace_pyproject_reference", refuse)

        result = runner.invoke(module.feature_edit, [NOTES])

        assert result.exit_code == 1, result.output
        assert "was left as it was" in result.output
        assert not (product_workspace / NOTES).exists()
        assert path.read_text() == before
        assert not (product_workspace / "test_app" / "features").exists()
