"""check:contracts — split dependency truth between contracts and UVL."""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_contracts import (
    _exists_remotely,
    check_contracts,
)
from tests.conftest import make_spl_working_copy


@pytest.fixture(autouse=True)
def features_exist_remotely():
    """Every feature in these fixtures is assumed to exist on GitHub.

    check:contracts asks GitHub about features it cannot find locally, to tell
    "not cloned yet" from "declared but never written". That question belongs
    to the one test that is about it; everywhere else it would put a real
    network call in a unit test and make the outcome depend on which of these
    fixture names happens to be a released repository.
    """
    with patch(
        "splent_cli.commands.check.check_contracts._exists_remotely",
        return_value=True,
    ):
        yield


UVL = """features
\tdemo_spl
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tteam {org 'splent-io', package 'splent_feature_team'}
\t\t\tmedia {org 'splent-io', package 'splent_feature_media'}
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
constraints
\tteam => media
"""


def _workspace(tmp_path, monkeypatch, contracts: dict[str, list[str]]):
    """Create a working copy of one SPL plus feature dirs with given requires."""
    make_spl_working_copy(tmp_path, "demo_spl", UVL)

    for short, requires in contracts.items():
        feat = tmp_path / f"splent_feature_{short}"
        feat.mkdir()
        deps = ", ".join(f'"{d}"' for d in requires)
        (feat / "pyproject.toml").write_text(
            f"[tool.splent.contract.requires]\nfeatures = [{deps}]\n"
        )

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))


class TestCheckContracts:
    def test_agreement_passes(self, tmp_path, monkeypatch):
        _workspace(
            tmp_path,
            monkeypatch,
            {"auth": [], "team": ["media"], "media": [], "notes": []},
        )
        result = CliRunner().invoke(check_contracts, [])
        assert result.exit_code == 0
        assert "agree" in result.output

    def test_contract_dep_without_uvl_constraint_is_error(self, tmp_path, monkeypatch):
        # notes requires auth in its contract, but the UVL has no notes => auth.
        _workspace(
            tmp_path,
            monkeypatch,
            {"auth": [], "team": ["media"], "media": [], "notes": ["auth"]},
        )
        result = CliRunner().invoke(check_contracts, [])
        assert result.exit_code == 1
        assert "notes" in result.output
        assert "no 'notes => auth' constraint" in result.output
        assert "spl:add-constraints" in result.output

    def test_uvl_constraint_without_contract_is_warning(self, tmp_path, monkeypatch):
        # UVL says team => media but team's contract declares nothing.
        _workspace(
            tmp_path,
            monkeypatch,
            {"auth": [], "team": [], "media": [], "notes": []},
        )
        result = CliRunner().invoke(check_contracts, [])
        assert result.exit_code == 0  # warning, not error
        assert "team => media" in result.output
        assert "does not" in result.output

    def test_missing_local_features_are_skipped(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch, {"team": ["media"], "media": []})
        result = CliRunner().invoke(check_contracts, [])
        assert result.exit_code == 0
        assert "not local" in result.output
        assert "auth" in result.output


class TestAFeatureTheModelOffersButNobodyWrote:
    """A variability model is a promise about which products can be built.

    A feature that exists nowhere is offered by product:configure all the
    same, selected, written into the pyproject, and only fails at derive time
    on a repository that returns 404. That used to read as "not local", which
    is the right words for a feature that is merely not cloned.
    """

    def test_it_is_an_error_and_not_an_aside(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch, {"team": ["media"], "media": [], "notes": []})

        with patch(
            "splent_cli.commands.check.check_contracts._exists_remotely",
            return_value=False,
        ):
            result = CliRunner().invoke(check_contracts, [])

        assert result.exit_code == 1
        assert "does not exist" in result.output
        assert "splent-io/splent_feature_auth" in result.output

    def test_a_feature_merely_not_cloned_stays_an_aside(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch, {"team": ["media"], "media": [], "notes": []})
        result = CliRunner().invoke(check_contracts, [])

        assert result.exit_code == 0
        assert "not local" in result.output
        assert "does not exist" not in result.output

    def test_the_network_being_unreachable_never_invents_a_missing_feature(self):
        """Everything else here is checked from disk; a diagnostic that failed
        the build because the wifi dropped would be worse than a quiet one."""
        with patch("urllib.request.urlopen", side_effect=OSError("no network")):
            assert _exists_remotely("splent-io", "whatever") is True

    def test_a_feature_with_no_org_is_left_alone(self):
        """Nothing to look under, so nothing can be concluded."""
        assert _exists_remotely(None, "splent_feature_x") is True


OTHER_UVL = """features
\tother_spl
\t\toptional
\t\t\tnotes {org 'splent-io', package 'splent_feature_notes'}
\t\t\tbroken {org 'splent-io', package 'splent_feature_broken'}
"""


class TestDocumentedBranches:
    def test_spl_option_checks_one_model_only(self, tmp_path, monkeypatch):
        _workspace(
            tmp_path,
            monkeypatch,
            {"auth": [], "team": ["media"], "media": [], "notes": []},
        )
        # A second model whose contract disagreement would fail the run.
        make_spl_working_copy(tmp_path, "other_spl", OTHER_UVL)
        broken = tmp_path / "splent_feature_broken"
        broken.mkdir()
        (broken / "pyproject.toml").write_text(
            '[tool.splent.contract.requires]\nfeatures = ["notes"]\n'
        )

        everything = CliRunner().invoke(check_contracts, [])
        assert everything.exit_code == 1
        assert "check:contracts  other_spl" in everything.output

        one = CliRunner().invoke(check_contracts, ["--spl", "demo_spl"])
        assert one.exit_code == 0, one.output
        assert "check:contracts  demo_spl" in one.output
        assert "other_spl" not in one.output

    def test_dependency_outside_the_model_is_an_error(self, tmp_path, monkeypatch):
        _workspace(
            tmp_path,
            monkeypatch,
            {"auth": [], "team": ["media"], "media": [], "notes": ["payments"]},
        )
        result = CliRunner().invoke(check_contracts, [])
        assert result.exit_code == 1
        assert (
            "✗ notes requires 'payments' (contract), but 'payments' is not a "
            "feature of demo_spl"
        ) in result.output

    def test_uvl_hardening_an_optional_dependency_is_fine(self, tmp_path, monkeypatch):
        _workspace(tmp_path, monkeypatch, {"auth": [], "media": [], "notes": []})
        team = tmp_path / "splent_feature_team"
        team.mkdir()
        (team / "pyproject.toml").write_text(
            "[tool.splent.contract.requires]\n"
            'features = []\nfeatures_optional = ["media"]\n'
        )
        result = CliRunner().invoke(check_contracts, [])
        assert result.exit_code == 0, result.output
        assert "team => media" not in result.output
        assert "Contracts and UVL agree." in result.output

    def test_model_not_on_disk_points_at_spl_fetch(self, tmp_path, monkeypatch):
        copy = make_spl_working_copy(
            tmp_path, "demo_spl", UVL, doi="10.5281/zenodo.1", version="v1.0.0"
        )
        (copy / "demo_spl.uvl").unlink()
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))

        result = CliRunner().invoke(check_contracts, ["--spl", "demo_spl"])
        assert result.exit_code == 0, result.output
        assert "UVL not on disk, run: splent spl:fetch demo_spl" in result.output
        assert "0 error(s), 1 warning(s)." in result.output

    def test_model_with_no_uvl_and_no_doi(self, tmp_path, monkeypatch):
        copy = make_spl_working_copy(tmp_path, "demo_spl", UVL)
        (copy / "demo_spl.uvl").unlink()
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))

        result = CliRunner().invoke(check_contracts, ["--spl", "demo_spl"])
        assert "No UVL and no DOI for 'demo_spl', nothing to check against." in (
            result.output
        )


def _http_error(code):
    import urllib.error

    return urllib.error.HTTPError("url", code, "msg", {}, None)


class TestExistsRemotely:
    def test_exists_remotely_404_is_false(self):
        with patch("urllib.request.urlopen", side_effect=_http_error(404)):
            assert _exists_remotely("splent-io", "splent_feature_ghost") is False

    def test_exists_remotely_403_is_not_a_verdict(self):
        with patch("urllib.request.urlopen", side_effect=_http_error(403)):
            assert _exists_remotely("splent-io", "splent_feature_x") is True

    def test_github_asks_the_api_with_the_account_token(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "gh-token-value")
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise _http_error(404)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            assert _exists_remotely("splent-io", "splent_feature_x") is False
        req = seen[0]
        assert req.get_method() == "GET"
        assert req.full_url == "https://api.github.com/repos/splent-io/splent_feature_x"
        assert "gh-token-value" in req.unredirected_hdrs["Authorization"]
        assert "Authorization" not in req.headers

    def test_without_a_token_the_question_is_anonymous(self, monkeypatch):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise _http_error(404)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            assert _exists_remotely("splent-io", "splent_feature_x") is False
        assert seen[0].get_header("Authorization") is None

    def test_exists_remotely_uses_the_api_with_the_token_on_forgejo(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "forge-token-value")
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req)
            raise _http_error(404)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            assert _exists_remotely("splent-io", "splent_feature_x") is False
        req = seen[0]
        assert req.get_method() == "GET"
        assert req.full_url == (
            "https://git.example.org/api/v1/repos/splent-io/splent_feature_x"
        )
        assert req.get_header("Authorization") == "token forge-token-value"
        # Unredirected: urllib never forwards it to another host.
        assert "Authorization" in req.unredirected_hdrs
        assert "Authorization" not in req.headers
