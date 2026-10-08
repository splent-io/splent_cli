"""db:seed picks its seeders before it touches the database.

Real seeder packages are written to a temporary directory on sys.path so the
import rules (missing seeders.py, broken imports, product ``replaces``) run
through importlib exactly as they do in a product.
"""

import sys
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.database import db_seed as mod

ORG = "u22org"
PRODUCT = "u22_app"


def _seeder_source(*classes, header=""):
    body = [
        "from splent_framework.seeders.BaseSeeder import BaseSeeder",
        "import u22_runlog",
        header,
    ]
    for name, replaces in classes:
        body.append(f"class {name}(BaseSeeder):")
        if replaces:
            body.append(f"    replaces = {replaces!r}")
        body.append("    def run(self):")
        body.append(f"        u22_runlog.RUNS.append({name!r})")
    return "\n".join(body) + "\n"


def _purge_modules():
    for name in list(sys.modules):
        if name.split(".")[0] in (ORG, PRODUCT, "u22_runlog"):
            del sys.modules[name]


@pytest.fixture
def seed_env(workspace, tmp_path, monkeypatch):
    """A product with real feature and product seeder modules."""
    monkeypatch.setenv("SPLENT_APP", PRODUCT)
    monkeypatch.setenv("SPLENT_ENV", "dev")
    (workspace / PRODUCT).mkdir()

    pkgs = tmp_path / "pkgs"
    pkgs.mkdir()
    (pkgs / "u22_runlog.py").write_text("RUNS = []\n")

    def feature(name, seeders=None):
        pkg = pkgs / ORG / name
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        if seeders is not None:
            (pkg / "seeders.py").write_text(seeders)

    (pkgs / ORG).mkdir()
    (pkgs / ORG / "__init__.py").write_text("")
    feature("splent_feature_auth", _seeder_source(("AuthSeeder", None)))
    feature("splent_feature_projects", _seeder_source(("ProjectsSeeder", None)))
    feature(
        "splent_feature_research_projects",
        _seeder_source(("ResearchProjectsSeeder", None)),
    )
    feature("splent_feature_team", _seeder_source(("FeatureTeamSeeder", None)))
    feature("splent_feature_noseed")
    feature(
        "splent_feature_missingdep",
        _seeder_source(("MissingDepSeeder", None), header="import u22_not_installed"),
    )
    feature(
        "splent_feature_broken",
        _seeder_source(("BrokenSeeder", None), header="raise RuntimeError('boom')"),
    )

    product_pkg = pkgs / PRODUCT
    product_pkg.mkdir()
    (product_pkg / "__init__.py").write_text("")
    (product_pkg / "seeders.py").write_text(
        _seeder_source(
            ("ProductTeamSeeder", (f"{ORG}.splent_feature_team",)),
            ("ProductHomeSeeder", None),
        )
    )

    _purge_modules()
    monkeypatch.syspath_prepend(str(pkgs))

    state = {
        "features": [
            f"{ORG}/splent_feature_auth@v1.0.0",
            f"{ORG}/splent_feature_projects@v1.0.0",
            f"{ORG}/splent_feature_research_projects@v1.0.0",
            f"{ORG}/splent_feature_team@v1.0.0",
            f"{ORG}/splent_feature_noseed@v1.0.0",
        ],
        "truncated": 0,
    }

    def truncate():
        state["truncated"] += 1

    with (
        patch.object(
            mod, "get_features_from_pyproject", side_effect=lambda: state["features"]
        ),
        patch.object(mod, "_resolve_feature_order", side_effect=lambda f: list(f)),
        patch.object(mod, "_truncate_data", side_effect=truncate),
    ):
        import u22_runlog

        state["runs"] = u22_runlog.RUNS
        yield state
    _purge_modules()


def _seed(*args):
    return CliRunner(mix_stderr=False).invoke(mod.db_seed, list(args))


class TestValidationBeforeReset:
    def test_reset_with_unknown_module_does_not_truncate(self, seed_env):
        result = _seed("autth", "--reset", "-y")

        assert result.exit_code == 1
        assert seed_env["truncated"] == 0
        assert seed_env["runs"] == []
        assert "autth" in result.output
        assert "Data cleared" not in result.output

    def test_reset_with_module_without_seeders_does_not_truncate(self, seed_env):
        result = _seed("splent_feature_noseed", "--reset", "-y")

        assert result.exit_code == 1
        assert seed_env["truncated"] == 0
        assert "No seeders found for 'splent_feature_noseed'" in result.output

    def test_unknown_module_without_reset_exits_non_zero(self, seed_env):
        result = _seed("autth")

        assert result.exit_code == 1
        assert seed_env["runs"] == []

    def test_reset_with_valid_module_clears_then_seeds(self, seed_env):
        result = _seed("splent_feature_auth", "--reset", "-y")

        assert result.exit_code == 0, result.output
        assert seed_env["truncated"] == 1
        assert seed_env["runs"] == ["AuthSeeder"]

    def test_declined_reset_changes_nothing(self, seed_env):
        result = CliRunner(mix_stderr=False).invoke(
            mod.db_seed, ["splent_feature_auth", "--reset"], input="n\n"
        )

        assert result.exit_code != 0
        assert seed_env["truncated"] == 0
        assert seed_env["runs"] == []


class TestModuleSelection:
    @pytest.mark.parametrize(
        "arg",
        [
            "projects",
            "splent_feature_projects",
            f"{ORG}/splent_feature_projects@v1.0.0",
            "splent_feature_projects@v1.0.0",
        ],
    )
    def test_specific_module_selects_exactly_one_feature(self, seed_env, arg):
        result = _seed(arg)

        assert result.exit_code == 0, result.output
        assert seed_env["runs"] == ["ProjectsSeeder"]

    def test_research_projects_does_not_pull_projects(self, seed_env):
        result = _seed("research_projects")

        assert result.exit_code == 0, result.output
        assert seed_env["runs"] == ["ResearchProjectsSeeder"]

    def test_product_name_selects_only_product_seeders(self, seed_env):
        result = _seed(PRODUCT)

        assert result.exit_code == 0, result.output
        assert sorted(seed_env["runs"]) == ["ProductHomeSeeder", "ProductTeamSeeder"]

    def test_suffix_of_product_name_is_not_the_product(self, seed_env):
        result = _seed("app")

        assert result.exit_code == 1
        assert seed_env["runs"] == []


class TestProductReplaces:
    def test_specific_module_honours_product_replaces(self, seed_env):
        result = _seed("splent_feature_team")

        assert result.exit_code == 0, result.output
        assert seed_env["runs"] == ["ProductTeamSeeder"]
        assert "splent_feature_team: seeder replaced by the product" in result.output

    def test_reset_for_replaced_feature_selects_the_same(self, seed_env):
        result = _seed("team", "--reset", "-y")

        assert result.exit_code == 0, result.output
        assert seed_env["truncated"] == 1
        assert seed_env["runs"] == ["ProductTeamSeeder"]

    def test_full_run_skips_replaced_feature_and_seeds_product_last(self, seed_env):
        result = _seed()

        assert result.exit_code == 0, result.output
        assert seed_env["runs"][:3] == [
            "AuthSeeder",
            "ProjectsSeeder",
            "ResearchProjectsSeeder",
        ]
        assert "FeatureTeamSeeder" not in seed_env["runs"]
        assert sorted(seed_env["runs"][3:]) == [
            "ProductHomeSeeder",
            "ProductTeamSeeder",
        ]
        assert "Database successfully populated" in result.output


class TestLoadErrors:
    def test_seeders_module_with_broken_import_is_reported(self, seed_env):
        seed_env["features"].append(f"{ORG}/splent_feature_missingdep@v1.0.0")

        result = _seed()

        assert result.exit_code == 1
        assert "u22_not_installed" in result.stderr
        assert "splent_feature_missingdep" in result.stderr
        assert "No seeders found" not in result.output
        assert "successfully populated" not in result.output

    def test_selected_feature_with_broken_import_is_not_no_seeders(self, seed_env):
        seed_env["features"].append(f"{ORG}/splent_feature_missingdep@v1.0.0")

        result = _seed("missingdep")

        assert result.exit_code == 1
        assert "u22_not_installed" in result.stderr
        assert "No seeders found" not in result.output

    def test_seed_load_error_fails_the_run_before_seeding(self, seed_env):
        seed_env["features"].append(f"{ORG}/splent_feature_broken@v1.0.0")

        result = _seed("--reset", "-y")

        assert result.exit_code == 1
        assert "boom" in result.stderr
        assert seed_env["truncated"] == 0
        assert seed_env["runs"] == []
        assert "successfully populated" not in result.output

    def test_broken_product_seeders_fail_the_run(self, seed_env, tmp_path):
        (tmp_path / "pkgs" / PRODUCT / "seeders.py").write_text(
            "import u22_not_installed\n"
        )

        result = _seed("splent_feature_team")

        assert result.exit_code == 1
        assert "u22_not_installed" in result.stderr
        # Without the product's replaces the feature seeder must not run.
        assert seed_env["runs"] == []

    def test_feature_without_seeders_module_is_not_an_error(self, seed_env):
        result = _seed()

        assert result.exit_code == 0, result.output
        assert result.stderr == ""

    def test_product_without_seeders_module_is_not_an_error(self, seed_env, tmp_path):
        (tmp_path / "pkgs" / PRODUCT / "seeders.py").unlink()

        result = _seed("splent_feature_team")

        assert result.exit_code == 0, result.output
        assert seed_env["runs"] == ["FeatureTeamSeeder"]
