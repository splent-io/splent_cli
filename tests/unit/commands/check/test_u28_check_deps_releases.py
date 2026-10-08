"""check:deps on a half-cloned feature and check:releases on a name that
matches nothing.

check:deps used to raise FileNotFoundError on a feature directory without
src/ (an interrupted clone), and check:releases --feature <typo> exited 0
saying the workspace had nothing to release, which a release script reads as
"in sync".
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.check import check_releases as releases_mod
from splent_cli.commands.check.check_deps import _scan_feature_imports, check_deps


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


UVL = (
    "features\n"
    "    profile {package 'splent_feature_profile'}\n"
    "    auth {package 'splent_feature_auth'}\n"
    "constraints\n"
    "    profile => auth\n"
)


@pytest.fixture
def deps_product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    product = tmp_path / "test_app"
    (product / "uvl").mkdir(parents=True)
    (product / "uvl" / "model.uvl").write_text(UVL)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        '[tool.splent.uvl]\nfile = "model.uvl"\n'
    )
    return product


class TestCheckDepsWithoutSrc:
    def test_scan_returns_empty_sets_without_src(self, tmp_path):
        (tmp_path / "splent_feature_auth").mkdir()
        assert _scan_feature_imports(
            str(tmp_path / "splent_feature_auth"), "splent_feature_auth", set()
        ) == (set(), set())

    def test_feature_without_src_is_skipped_not_a_crash(self, runner, deps_product):
        org = deps_product / "features" / "splent_io"
        # auth was interrupted mid-clone: the directory exists, src/ does not.
        (org / "splent_feature_auth").mkdir(parents=True)
        profile_src = (
            org
            / "splent_feature_profile"
            / "src"
            / "splent_io"
            / "splent_feature_profile"
        )
        profile_src.mkdir(parents=True)
        (profile_src / "code.py").write_text("x = 1\n")

        result = runner.invoke(check_deps)

        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output + result.stderr
        assert result.exit_code == 0
        lines = result.output.splitlines()
        assert any("auth" in line and "(no src/, skipped)" in line for line in lines), (
            result.output
        )
        assert "profile — no cross-feature dependencies" in result.output


class TestCheckReleasesUnknownFeature:
    def test_unknown_feature_name_is_an_error(self, runner, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        d = tmp_path / "splent_feature_alpha"
        d.mkdir()
        (d / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_alpha"\nversion = "1.0.0"\n'
        )

        result = runner.invoke(releases_mod.check_releases, ["--feature", "alpah"])

        assert result.exit_code == 1
        assert (
            "No package named alpah (looked for splent_feature_alpah too)"
            in result.output
        )
        assert "No releasable packages found" not in result.output

    def test_full_name_typo_names_only_what_was_given(
        self, runner, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        result = runner.invoke(
            releases_mod.check_releases, ["--feature", "splent_feature_nope"]
        )
        assert result.exit_code == 1
        assert "No package named splent_feature_nope" in result.output
        assert "looked for" not in result.output

    def test_empty_workspace_without_feature_still_exits_zero(
        self, runner, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        result = runner.invoke(releases_mod.check_releases, [])
        assert result.exit_code == 0
        assert "No releasable packages found in the workspace." in result.output
