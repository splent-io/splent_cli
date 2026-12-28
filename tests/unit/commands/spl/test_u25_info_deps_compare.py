"""spl:info, spl:deps and product:compare, which had no tests at all.

spl:deps answered '- (none)' for a name the model does not have, the same
output it documents for "nothing to report", so a typo or a package name
read as "nothing depends on it". product:compare read only [tool.splent].features
and missed what products share in features_dev and features_prod.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_compare import product_compare
from splent_cli.commands.spl.spl_deps import spl_deps
from splent_cli.commands.spl.spl_info import spl_info
from tests.conftest import make_spl_working_copy

SPL = "demo_spl"
MODEL = """\
features
\tdemo_spl
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tprofile {org 'splent-io', package 'splent_feature_profile'}
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
\t\t\tmail {org 'splent-io', package 'splent_feature_mail'}
constraints
\tnotes => profile
\tprofile => auth
"""


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def no_network(monkeypatch):
    import requests

    def _boom(*args, **kwargs):
        raise AssertionError(f"network call attempted: {args}")

    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setattr(requests, "post", _boom)


def _out(result):
    return result.output + (result.stderr or "")


def _product(workspace, name, *, features=(), dev=(), prod=(), spl=None, doi=None):
    path = workspace / name
    path.mkdir()

    def _list(items):
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    text = f'[project]\nname = "{name}"\n\n[tool.splent]\n'
    if spl:
        text += f'spl = "{spl}"\n'
    text += f"features = {_list(features)}\n"
    if dev:
        text += f"features_dev = {_list(dev)}\n"
    if prod:
        text += f"features_prod = {_list(prod)}\n"
    if doi:
        text += f'\n[tool.splent.spl_model]\ndoi = "{doi}"\nversion = "v2"\n'
    (path / "pyproject.toml").write_text(text)
    return path


# ---------------------------------------------------------------------------
# spl:deps
# ---------------------------------------------------------------------------


class TestSplDeps:
    @pytest.fixture(autouse=True)
    def _flamapy(self):
        pytest.importorskip("flamapy")

    def test_deps_closure_is_transitive(self, workspace, runner, no_network):
        make_spl_working_copy(workspace, SPL, MODEL)

        result = runner.invoke(spl_deps, ["notes", SPL])

        assert result.exit_code == 0, _out(result)
        out = result.output
        assert "Dependencies of 'notes' (features it requires):" in out
        assert "- auth\n- profile\n" in out
        assert "Features : 5" in out

    def test_reverse_closure(self, workspace, runner, no_network):
        make_spl_working_copy(workspace, SPL, MODEL)

        result = runner.invoke(spl_deps, ["auth", SPL, "--reverse"])

        assert result.exit_code == 0, _out(result)
        assert "Reverse dependencies of 'auth'" in result.output
        assert "- notes\n- profile\n" in result.output

    def test_a_feature_with_nothing_to_report_reads_none(
        self, workspace, runner, no_network
    ):
        make_spl_working_copy(workspace, SPL, MODEL)

        result = runner.invoke(spl_deps, ["mail", SPL])

        assert result.exit_code == 0, _out(result)
        assert "- (none)" in result.output

    def test_deps_unknown_feature_exits_1(self, workspace, runner, no_network):
        make_spl_working_copy(workspace, SPL, MODEL)

        result = runner.invoke(spl_deps, ["profle", SPL])

        assert result.exit_code == 1
        out = _out(result)
        assert "'profle' is not a feature of demo_spl." in out
        assert "Did you mean profile?" in out
        assert "- (none)" not in out

    def test_the_package_name_is_accepted(self, workspace, runner, no_network):
        make_spl_working_copy(workspace, SPL, MODEL)

        result = runner.invoke(spl_deps, ["splent_feature_notes", SPL])

        assert result.exit_code == 0, _out(result)
        assert "Dependencies of 'notes'" in result.output
        assert "- auth\n- profile\n" in result.output


# ---------------------------------------------------------------------------
# spl:info
# ---------------------------------------------------------------------------


class TestSplInfo:
    def test_info_status_lines_for_a_working_copy(self, workspace, runner, no_network):
        pytest.importorskip("flamapy")
        make_spl_working_copy(workspace, SPL, MODEL)

        result = runner.invoke(spl_info, [SPL])

        assert result.exit_code == 0, _out(result)
        out = result.output
        assert "Name        : demo_spl" in out
        assert "splent_spl_demo" in out
        assert "Features    : 5" in out
        assert "DOI         : (none recorded)" in out
        assert "Status      : available offline" in out

    def test_info_says_how_to_download_a_pinned_model(
        self, workspace, runner, no_network
    ):
        _product(workspace, "demo_app", spl=SPL, doi="10.5281/zenodo.7")

        result = runner.invoke(spl_info, [SPL])

        assert result.exit_code == 0, _out(result)
        out = result.output
        assert "Editing     : (no working copy)" in out
        assert "DOI         : 10.5281/zenodo.7" in out
        assert "Pinned by" in out
        assert "demo_app  v2" in out
        assert "not downloaded, run splent spl:fetch demo_spl" in out

    def test_info_with_no_model_and_no_doi(self, workspace, runner, no_network):
        result = runner.invoke(spl_info, ["ghost_spl"])

        assert result.exit_code == 0, _out(result)
        assert "Status      : no model and no DOI" in result.output


# ---------------------------------------------------------------------------
# product:compare
# ---------------------------------------------------------------------------


class TestSplCompare:
    def test_compare_matches_on_org_and_package_ignoring_version(
        self, workspace, runner, no_network
    ):
        _product(
            workspace,
            "a_app",
            features=[
                "splent-io/splent_feature_auth@v1.0.0",
                "splent-io/splent_feature_events@v1.0.0",
                "someone/splent_feature_team@v1.0.0",
            ],
        )
        _product(
            workspace,
            "b_app",
            features=[
                "splent-io/splent_feature_auth@v2.0.0",
                "splent-io/splent_feature_team@v1.0.0",
            ],
        )

        result = runner.invoke(product_compare, ["a_app", "b_app"])

        assert result.exit_code == 0, _out(result)
        out = result.output
        assert "Reuse: 1/4 shared (25%)" in out
        assert "Shared (1)\n    splent_io/splent_feature_auth\n" in out
        assert "someone/splent_feature_team" in out
        assert "Only in b_app (1)\n    splent_io/splent_feature_team\n" in out

    def test_compare_includes_env_lists(self, workspace, runner, no_network):
        _product(
            workspace,
            "a_app",
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=["splent-io/splent_feature_mailhog@v1.0.0"],
        )
        _product(
            workspace,
            "b_app",
            features=["splent-io/splent_feature_auth@v1.0.0"],
            dev=["splent-io/splent_feature_mailhog@v1.1.0"],
            prod=["splent-io/splent_feature_cloudflare@v1.0.0"],
        )

        result = runner.invoke(product_compare, ["a_app", "b_app"])

        assert result.exit_code == 0, _out(result)
        out = result.output
        assert "2 feature(s) in a_app" in out
        assert "3 feature(s) in b_app" in out
        assert "Reuse: 2/3 shared (67%)" in out
        assert "splent_io/splent_feature_mailhog" in out.split("Only in")[0]
        assert "Only in b_app (1)\n    splent_io/splent_feature_cloudflare\n" in out

    def test_an_unknown_product_is_a_clean_error(self, workspace, runner, no_network):
        _product(workspace, "a_app", features=[])

        result = runner.invoke(product_compare, ["a_app", "ghost_app"])

        assert result.exit_code == 1
        assert "Product not found: 'ghost_app'" in _out(result)
