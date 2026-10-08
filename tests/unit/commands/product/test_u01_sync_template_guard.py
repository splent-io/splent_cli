"""product:sync-template and product:drift only ever look at a product.

PRODUCT_NAME used to be joined to the workspace with no check, so
'../other_project --yes' overwrote scripts outside the workspace, and naming a
repository that is not a product (splent_docs, a feature) wrote product files
into it. The name must now be a product name, the directory must sit directly
under the workspace and its pyproject must be a product's ([tool.splent]
without a feature contract). Files are written atomically.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_drift import product_drift
from splent_cli.commands.product.product_sync_template import product_sync_template

PRODUCT_PYPROJECT = (
    '[project]\nname = "{name}"\nversion = "0.1.0"\n\n'
    '[tool.splent]\ncli_version = "1.0.0"\nfeatures = []\n'
)
FEATURE_PYPROJECT = (
    '[project]\nname = "{name}"\n\n[tool.splent]\ncli_version = "1.0.0"\n\n'
    '[tool.splent.contract]\ndescription = "a feature"\n'
)
PLAIN_PYPROJECT = '[project]\nname = "{name}"\n'


@pytest.fixture
def ws(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("WORKING_DIR", str(workspace))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    return workspace


def _make(root: Path, name: str, pyproject: str | None) -> Path:
    d = root / name
    (d / "scripts").mkdir(parents=True)
    (d / "scripts" / "00_install_features.sh").write_text("# my own script\n")
    if pyproject is not None:
        (d / "pyproject.toml").write_text(pyproject.format(name=name))
    return d


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _sync(*args):
    return CliRunner(mix_stderr=False).invoke(product_sync_template, [*args, "--yes"])


def _drift(*args):
    return CliRunner(mix_stderr=False).invoke(product_drift, list(args))


COMMANDS = [pytest.param(_sync, id="sync-template"), pytest.param(_drift, id="drift")]


class TestOnlyAProductUnderTheWorkspace:
    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_path_outside_the_workspace_is_refused(self, ws, command):
        outside = _make(ws.parent, "other_project", PRODUCT_PYPROJECT)
        before = _tree(outside)

        result = command("../other_project")

        assert result.exit_code != 0
        assert "Traceback" not in (result.stderr or "")
        assert "not a valid product name" in result.stderr
        assert _tree(outside) == before

    @pytest.mark.parametrize("command", COMMANDS)
    def test_an_absolute_path_is_refused(self, ws, command):
        outside = _make(ws.parent, "other_project", PRODUCT_PYPROJECT)
        before = _tree(outside)

        result = command(str(outside))

        assert result.exit_code != 0
        assert _tree(outside) == before

    @pytest.mark.parametrize("command", COMMANDS)
    @pytest.mark.parametrize(
        "name, pyproject",
        [
            ("my_docs", PLAIN_PYPROJECT),
            ("my_notes", FEATURE_PYPROJECT),
            ("no_pyproject", None),
        ],
    )
    def test_a_directory_that_is_not_a_product_is_refused(
        self, ws, command, name, pyproject
    ):
        target = _make(ws, name, pyproject)
        before = _tree(target)

        result = command(name)

        assert result.exit_code != 0
        assert "not a SPLENT product" in result.stderr
        assert _tree(target) == before

    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_splent_repository_name_is_refused(self, ws, command):
        target = _make(ws, "splent_feature_notes", PRODUCT_PYPROJECT)
        before = _tree(target)

        result = command("splent_feature_notes")

        assert result.exit_code != 0
        assert _tree(target) == before

    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_symlink_leaving_the_workspace_is_refused(self, ws, command):
        outside = _make(ws.parent, "elsewhere", PRODUCT_PYPROJECT)
        (ws / "linked_app").symlink_to(outside, target_is_directory=True)
        before = _tree(outside)

        result = command("linked_app")

        assert result.exit_code != 0
        assert _tree(outside) == before

    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_missing_product_is_reported(self, ws, command):
        result = command("ghost_app")

        assert result.exit_code != 0
        assert "not found" in result.stderr


class TestAProductIsUpdated:
    def test_sync_template_updates_a_product(self, ws):
        product = _make(ws, "my_shop", PRODUCT_PYPROJECT)

        result = _sync("my_shop", "--scripts")

        assert result.exit_code == 0, result.output
        assert (
            product / "scripts" / "00_install_features.sh"
        ).read_text() != "# my own script\n"

    def test_sync_template_writes_atomically(self, ws):
        _make(ws, "my_shop", PRODUCT_PYPROJECT)

        with patch(
            "splent_cli.commands.product.product_sync_template.atomic_write"
        ) as write:
            result = _sync("my_shop", "--scripts")

        assert result.exit_code == 0, result.output
        written = {Path(c.args[0]).name for c in write.call_args_list}
        assert "00_install_features.sh" in written

    def test_drift_reports_a_product(self, ws):
        _make(ws, "my_shop", PRODUCT_PYPROJECT)

        result = _drift("my_shop")

        assert result.exit_code == 0, result.output
        assert "Drift report for my_shop" in result.output
