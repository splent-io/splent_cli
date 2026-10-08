"""product:create --force only ever replaces a product.

--force used to rmtree <workspace>/<name> after nothing but the name regex,
which splent_framework, splent_cli and every splent_feature_* pass. A typo
such as 'product:create splent_framework --force' wiped an editable repo with
its uncommitted work, and a render failure after the rmtree left nothing at
all. Now the target has to be a product (a pyproject with [tool.splent] and
no feature contract), reserved SPLENT repository names are refused, and the
old tree is only removed once the new one rendered.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_create import make_product
from tests.conftest import make_spl_working_copy

_RENDER = "splent_cli.commands.product.product_create.render_and_write_file"

PRODUCT_PYPROJECT = (
    '[project]\nname = "{name}"\nversion = "0.1.0"\n\n'
    '[tool.splent]\ncli_version = "1.0.0"\nfeatures = []\nspl = "demo_spl"\n'
)
FEATURE_PYPROJECT = (
    '[project]\nname = "{name}"\nversion = "0.1.0"\n\n'
    '[tool.splent]\ncli_version = "1.0.0"\n\n'
    '[tool.splent.contract]\ndescription = "a feature"\n'
)
FRAMEWORK_PYPROJECT = '[project]\nname = "{name}"\nversion = "1.0.0"\n'


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def spl(workspace):
    make_spl_working_copy(workspace, "demo_spl", "features\n  Root\n")
    return "demo_spl"


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _make_dir(workspace: Path, name: str, pyproject: str | None) -> Path:
    d = workspace / name
    (d / "src").mkdir(parents=True)
    (d / "src" / "precious.py").write_text("UNCOMMITTED = True\n")
    if pyproject is not None:
        (d / "pyproject.toml").write_text(pyproject.format(name=name))
    return d


def _create(runner, name, spl, *extra):
    return runner.invoke(make_product, [name, "--spl", spl, *extra])


class TestForceRefusesWhatIsNotAProduct:
    @pytest.mark.parametrize(
        "name, pyproject",
        [
            ("my_framework", FRAMEWORK_PYPROJECT),
            ("my_notes", FEATURE_PYPROJECT),
            ("plain_dir", None),
        ],
    )
    def test_a_non_product_directory_is_left_byte_identical(
        self, runner, workspace, spl, name, pyproject
    ):
        target = _make_dir(workspace, name, pyproject)
        before = _tree(target)

        result = _create(runner, name, spl, "--force")

        assert result.exit_code != 0
        assert "Traceback" not in (result.stderr or "")
        assert "not a SPLENT product" in result.stderr
        assert _tree(target) == before

    @pytest.mark.parametrize(
        "name, pyproject",
        [
            ("splent_framework", FRAMEWORK_PYPROJECT),
            ("splent_cli", FRAMEWORK_PYPROJECT),
            ("splent_feature_notes", FEATURE_PYPROJECT),
            # Even one that looks like a product: the name is a repository's.
            ("splent_feature_notes", PRODUCT_PYPROJECT),
            ("splent_spl_demo", None),
        ],
    )
    def test_a_splent_repository_name_is_refused(
        self, runner, workspace, spl, name, pyproject
    ):
        target = _make_dir(workspace, name, pyproject)
        before = _tree(target)

        result = _create(runner, name, spl, "--force")

        assert result.exit_code != 0
        assert "Traceback" not in (result.stderr or "")
        assert _tree(target) == before

    def test_an_unreadable_pyproject_is_refused(self, runner, workspace, spl):
        target = _make_dir(workspace, "broken_app", "this is = = not toml [")
        before = _tree(target)

        result = _create(runner, "broken_app", spl, "--force")

        assert result.exit_code != 0
        assert "not a SPLENT product" in result.stderr
        assert _tree(target) == before


class TestForceReplacesAProduct:
    def test_an_existing_product_is_replaced(self, runner, workspace, spl):
        target = _make_dir(workspace, "my_shop", PRODUCT_PYPROJECT)

        result = _create(runner, "my_shop", spl, "--force")

        assert result.exit_code == 0, result.stderr
        assert not (target / "src" / "precious.py").exists()
        assert (target / "src" / "my_shop" / "__init__.py").is_file()
        # The backup of the old tree is gone once the new one is in place.
        assert [p.name for p in workspace.iterdir() if "my_shop" in p.name] == [
            "my_shop"
        ]

    def test_a_render_failure_keeps_the_old_product(self, runner, workspace, spl):
        target = _make_dir(workspace, "my_shop", PRODUCT_PYPROJECT)
        before = _tree(target)

        def _boom(env, template_name, filename, ctx):
            raise OSError("disk full")

        with patch(_RENDER, side_effect=_boom):
            result = _create(runner, "my_shop", spl, "--force")

        assert result.exit_code != 0
        assert _tree(target) == before
        assert [p.name for p in workspace.iterdir() if "my_shop" in p.name] == [
            "my_shop"
        ]


class TestAnExplicitDoiIsPinnedAlone:
    """--spl-doi names a deposit. The version and remote filename read_pin
    found belong to whatever DOI it found, so they are only carried over when
    that DOI is the one given (coordinated with P12-02)."""

    def _capture(self, runner, workspace, *extra):
        make_spl_working_copy(
            workspace,
            "demo_spl",
            "features\n  Root\n",
            doi="10.5281/zenodo.111",
            concept_doi="10.5281/zenodo.100",
            version="v2",
            file="old_name.uvl",
        )
        captured = {}

        def _render(env, template_name, filename, ctx):
            import os

            captured.update(ctx)
            os.makedirs(os.path.dirname(filename), exist_ok=True)
            open(filename, "w").close()

        with (
            patch(_RENDER, side_effect=_render),
            patch("splent_cli.commands.product.product_create.spl_store.resolve_uvl"),
        ):
            result = runner.invoke(
                make_product, ["my_shop", "--spl", "demo_spl", *extra]
            )
        assert result.exit_code == 0, result.stderr
        return captured

    def test_a_different_doi_inherits_no_version_or_file(self, runner, workspace):
        ctx = self._capture(runner, workspace, "--spl-doi", "10.5281/zenodo.222")

        assert ctx["spl_doi"] == "10.5281/zenodo.222"
        assert ctx["spl_version"] == ""
        assert ctx["spl_file"] == ""
        assert ctx["spl_concept_doi"] == ""

    def test_the_same_doi_keeps_what_is_known_about_it(self, runner, workspace):
        ctx = self._capture(runner, workspace, "--spl-doi", "10.5281/zenodo.111")

        assert ctx["spl_doi"] == "10.5281/zenodo.111"
        assert ctx["spl_version"] == "v2"
        assert ctx["spl_file"] == "old_name.uvl"
        assert ctx["spl_concept_doi"] == "10.5281/zenodo.100"
