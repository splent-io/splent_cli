"""Tests for the check:pyproject command and its _find_missing_pkgs helper."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_pyproject import (
    check_pyproject,
    _find_missing_pkgs,
)
from tests.conftest import make_spl_working_copy, write_product_spl_pin


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


# ---------------------------------------------------------------------------
# _find_missing_pkgs helper
# ---------------------------------------------------------------------------


class TestFindMissingPkgs:
    def test_installed_package_not_reported(self):
        # click is always installed in tests
        result = _find_missing_pkgs(["click"])
        assert "click" not in result

    def test_missing_package_is_reported(self):
        result = _find_missing_pkgs(["definitely_not_installed_xyz_99"])
        assert "definitely_not_installed_xyz_99" in result

    def test_empty_list(self):
        assert _find_missing_pkgs([]) == []

    def test_version_specifier_stripped(self):
        # "click>=8.0" → checks "click" which is installed
        result = _find_missing_pkgs(["click>=8.0"])
        assert "click" not in result

    def test_multiple_deps_mixed(self):
        result = _find_missing_pkgs(["click", "definitely_missing_abc"])
        assert "click" not in result
        assert "definitely_missing_abc" in result

    def test_empty_string_skipped(self):
        # Should not crash on empty strings
        result = _find_missing_pkgs([""])
        assert result == []

    def test_marker_and_url_requirements_are_parsed_by_name(self):
        """PEP 508 markers and direct URLs are not part of the name."""
        assert (
            _find_missing_pkgs(
                ['click ; python_version >= "3.8"', "click @ https://x/y.whl"]
            )
            == []
        )

    def test_extras_and_marker_together(self):
        assert _find_missing_pkgs(['click[dev]>=8 ; python_version >= "3"']) == []

    def test_dependency_excluded_by_its_marker_is_not_missing(self):
        """A dependency meant for another platform is not needed here."""
        assert (
            _find_missing_pkgs(['definitely_missing_xyz ; python_version < "3"']) == []
        )

    def test_dependency_included_by_its_marker_is_still_checked(self):
        assert _find_missing_pkgs(
            ['definitely_missing_xyz ; python_version >= "3"']
        ) == ["definitely_missing_xyz"]


# ---------------------------------------------------------------------------
# check:pyproject command
# ---------------------------------------------------------------------------


class TestCheckPyproject:
    def test_exits_when_no_splent_app(self, runner, workspace):
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert "SPLENT_APP" in result.output

    def test_exits_when_pyproject_missing(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").unlink()
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert "pyproject.toml" in result.output

    def test_parses_valid_pyproject(self, runner, product_workspace):
        result = runner.invoke(check_pyproject)
        assert "parsed successfully" in result.output

    def test_reports_project_name(self, runner, product_workspace):
        result = runner.invoke(check_pyproject)
        assert "test_app" in result.output

    def test_reports_project_version(self, runner, product_workspace):
        result = runner.invoke(check_pyproject)
        assert "1.0.0" in result.output

    def test_no_features_declared_shows_zero(self, runner, product_workspace):
        result = runner.invoke(check_pyproject)
        assert "0 features" in result.output

    def test_features_declared_shows_count(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            '[tool.splent]\nfeatures = ["splent-io/splent_feature_auth"]\n'
        )
        result = runner.invoke(check_pyproject)
        assert "1 features" in result.output

    def test_no_spl_configured_shows_warning(self, runner, product_workspace):
        result = runner.invoke(check_pyproject)
        assert "No SPL configured" in result.output

    def test_uvl_file_found_shows_ok(self, runner, product_workspace):
        uvl_dir = product_workspace / "test_app" / "uvl"
        uvl_dir.mkdir()
        (uvl_dir / "model.uvl").write_text("features\nconstraints\n")
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            "[project.optional-dependencies]\nfeatures = []\n"
            '[tool.splent.uvl]\nfile = "model.uvl"\n'
        )
        result = runner.invoke(check_pyproject)
        assert "UVL file found" in result.output

    def test_uvl_file_missing_shows_fail(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n'
            "[project.optional-dependencies]\nfeatures = []\n"
            '[tool.splent.uvl]\nfile = "missing.uvl"\n'
        )
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_no_version_shows_warning(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\n'
            "[project.optional-dependencies]\nfeatures = []\n"
        )
        result = runner.invoke(check_pyproject)
        assert "version" in result.output.lower()

    def test_no_name_shows_warning(self, runner, product_workspace):
        (product_workspace / "test_app" / "pyproject.toml").write_text(
            '[project]\nversion = "1.0.0"\n'
            "[project.optional-dependencies]\nfeatures = []\n"
        )
        result = runner.invoke(check_pyproject)
        assert "name" in result.output.lower()


# ---------------------------------------------------------------------------
# Every documented row, pinned at command level
# ---------------------------------------------------------------------------


def _write(product_workspace, body: str, *, deps: str = "[]"):
    (product_workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"dependencies = {deps}\n" + body
    )


class TestCheckPyprojectRows:
    def test_missing_dependency_fails_the_command(self, runner, product_workspace):
        _write(product_workspace, "", deps='["click", "definitely_missing_abc>=1"]')
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert "Missing dependencies: definitely_missing_abc" in result.output
        assert "1 check(s) failed." in result.output

    def test_marker_dependency_does_not_fail_the_command(
        self, runner, product_workspace
    ):
        _write(
            product_workspace,
            "",
            deps="[\"click ; python_version >= '3.8'\", "
            "\"definitely_missing_abc ; python_version < '3'\"]",
        )
        result = runner.invoke(check_pyproject)
        assert "Missing dependencies" not in result.output
        assert "All 1 dependencies satisfied" in result.output

    def test_invalid_requirement_fails_naming_the_string(
        self, runner, product_workspace
    ):
        _write(product_workspace, "", deps='["click", "not a ;; requirement"]')
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert (
            "Invalid dependency 'not a ;; requirement' (not a PEP 508 requirement)"
            in result.output
        )
        assert "All 1 dependencies satisfied" not in result.output

    def test_duplicate_across_lists_fails_and_lists_every_entry(
        self, runner, product_workspace
    ):
        _write(
            product_workspace,
            "[tool.splent]\n"
            'features = ["splent_io/splent_feature_auth@v1.0.0"]\n'
            'features_dev = ["splent_io/splent_feature_auth"]\n',
        )
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert (
            "Duplicate feature 'auth': splent_io/splent_feature_auth@v1.0.0, "
            "splent_io/splent_feature_auth" in result.output
        )

    def test_mixed_namespaces_warn_but_pass(self, runner, product_workspace):
        _write(
            product_workspace,
            "[tool.splent]\n"
            "features = [\n"
            '  "splent_io/splent_feature_auth",\n'
            '  "splent-io/splent_feature_profile",\n'
            "]\n",
        )
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 0
        assert (
            "Inconsistent namespaces: splent-io, splent_io. "
            "Use one spelling consistently" in result.output
        )
        line = next(
            ln for ln in result.output.splitlines() if "Inconsistent namespaces" in ln
        )
        assert "\u2014" not in line

    def test_check_pyproject_two_orgs_no_namespace_warning(
        self, runner, product_workspace
    ):
        """Features from two different orgs are fine; only two spellings of
        one org are inconsistent."""
        _write(
            product_workspace,
            "[tool.splent]\n"
            "features = [\n"
            '  "splent_io/splent_feature_auth",\n'
            '  "acme/splent_feature_billing",\n'
            "]\n",
        )
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 0
        assert "Inconsistent namespaces" not in result.output

    def test_spl_model_on_disk_is_ok(self, runner, product_workspace):
        _write(product_workspace, '[tool.splent]\nspl = "demo_spl"\n')
        copy = make_spl_working_copy(product_workspace, "demo_spl", "features\n")
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 0
        assert (
            f"SPL model demo_spl (UVL found at {copy / 'demo_spl.uvl'})"
            in result.output
        )

    def test_spl_pinned_but_not_fetched_warns_with_fetch_command(
        self, runner, product_workspace
    ):
        _write(product_workspace, '[tool.splent]\nspl = "demo_spl"\n')
        write_product_spl_pin(
            product_workspace, "test_app", "demo_spl", doi="10.1/demo", version="v1"
        )
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 0
        assert (
            "SPL model demo_spl not downloaded yet, run: splent spl:fetch demo_spl"
            in result.output
        )

    def test_spl_without_uvl_or_doi_fails(self, runner, product_workspace):
        _write(product_workspace, '[tool.splent]\nspl = "demo_spl"\n')
        result = runner.invoke(check_pyproject)
        assert result.exit_code == 1
        assert (
            "SPL model demo_spl has no UVL on disk and no DOI recorded."
            in result.output
        )
        assert "splent spl:create demo_spl" in result.output
