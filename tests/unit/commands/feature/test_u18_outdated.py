"""feature:outdated: forge org spelling and exit code of --upgrade.

Products declare features as ``splent_io/splent_feature_x@v1``, but the forge
org is ``splent-io``. The command must query the forge, and call
feature:upgrade, with the dash spelling, and --upgrade must exit 1 when an
upgrade fails. Network and subprocesses are mocked.
"""

import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_outdated import feature_outdated

MOD = "splent_cli.commands.feature.feature_outdated"


@pytest.fixture
def outdated_product(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        "[tool.splent]\n"
        'features = ["splent_io/splent_feature_auth@v1.0.0", '
        '"splent_feature_mail@v1.0.0"]\n'
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return product


def _forge_with_dash_org_only(org, repo, token=None, limit=None, quiet=True):
    # The forge only knows the dash spelling, as git.splent.io does.
    return ["v2.0.0"] if org == "splent-io" else []


def _completed(returncode):
    cp = MagicMock(spec=subprocess.CompletedProcess)
    cp.returncode = returncode
    return cp


def test_outdated_normalises_underscore_namespace(outdated_product):
    with patch(
        "splent_cli.services.registry.list_semver_tags",
        side_effect=_forge_with_dash_org_only,
    ) as tags:
        result = CliRunner().invoke(feature_outdated, [])

    assert result.exit_code == 0, result.output
    assert "unreachable" not in result.output
    assert "2 feature(s) can be updated." in result.output
    orgs = {call.args[0] for call in tags.call_args_list}
    assert orgs == {"splent-io"}


def test_outdated_upgrade_passes_dash_namespace(outdated_product):
    """One feature:upgrade call for all of them, so pip resolves them as a set."""
    with (
        patch(
            "splent_cli.services.registry.list_semver_tags",
            side_effect=_forge_with_dash_org_only,
        ),
        patch(f"{MOD}.run", return_value=_completed(0)) as run,
    ):
        result = CliRunner().invoke(feature_outdated, ["--upgrade"])

    assert result.exit_code == 0, result.output
    assert run.call_count == 1
    cmd = run.call_args.args[0]
    assert cmd[:4] == [sys.executable, "-m", "splent_cli", "feature:upgrade"]
    assert cmd[4:] == [
        "splent-io/splent_feature_auth",
        "splent-io/splent_feature_mail",
        "--yes",
    ]


def test_outdated_upgrade_failure_exits_1(outdated_product):
    with (
        patch(
            "splent_cli.services.registry.list_semver_tags",
            side_effect=_forge_with_dash_org_only,
        ),
        patch(f"{MOD}.run", return_value=_completed(1)),
    ):
        result = CliRunner().invoke(feature_outdated, ["--upgrade"])

    assert result.exit_code == 1, result.output
    assert "did not upgrade every feature" in result.output
