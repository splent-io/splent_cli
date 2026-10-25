"""The deploy artifacts follow the pins.

After a release was pinned (--attach, an edited pin), deploy/,
splent.contracts.json and docker/spl described the release before until
someone ran product:build --no-image, and the product's CI, which checks
them, failed.
"""

import json

import click
import pytest

from splent_cli.commands.product import product_build
from splent_cli.utils import deploy_freshness
from splent_cli.utils.ci_workflow import keeps_ci_workflows

APP = "test_app"
OLD = "splent_io/splent_feature_auth@v1.0.0"
NEW = "splent_io/splent_feature_auth@v1.1.0"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    product = tmp_path / APP
    (product / "deploy").mkdir(parents=True)
    (product / "deploy" / "docker-compose.yml").write_text("services: {}\n")
    _pin(tmp_path, "v1.0.0")
    _snapshot(tmp_path, OLD)
    for version in ("v1.0.0", "v1.1.0"):
        leaf = f"splent_feature_auth@{version}"
        (tmp_path / ".splent_cache" / "features" / "splent_io" / leaf).mkdir(
            parents=True
        )
        (product / "features" / "splent_io" / leaf).mkdir(parents=True)
    return tmp_path


def _pin(ws, version):
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f'[tool.splent]\nfeatures = ["splent-io/splent_feature_auth@{version}"]\n'
    )


def _snapshot(ws, entry):
    (ws / APP / "splent.contracts.json").write_text(
        json.dumps({"format": 1, "features": {"splent_feature_auth": {"entry": entry}}})
    )


@pytest.fixture
def writes(monkeypatch):
    """write_deploy_artifacts, recording its calls, writing the snapshot."""
    calls = []

    def write(workspace, product, declared, **kwargs):
        calls.append((product, list(declared), kwargs))
        print("📦 Generating deploy/.env.example...")
        _snapshot_path = f"{workspace}/{product}/splent.contracts.json"
        with open(_snapshot_path, "w") as handle:
            json.dump(
                {
                    "format": 1,
                    "features": {"splent_feature_auth": {"entry": declared[0]}},
                },
                handle,
            )

    monkeypatch.setattr(product_build, "write_deploy_artifacts", write)
    return calls


def test_artifacts_of_the_pins_are_left_alone(ws, writes):
    deploy_freshness.keep_in_step(str(ws), APP)
    assert writes == []


def test_a_moved_pin_writes_them_again_without_touching_pyproject(ws, writes, capsys):
    _pin(ws, "v1.1.0")
    before = (ws / APP / "pyproject.toml").read_text()

    deploy_freshness.keep_in_step(str(ws), APP)

    ((product, declared, kwargs),) = writes
    assert (product, declared) == (APP, [NEW])
    assert kwargs == {"runtime_pins": False}
    out = capsys.readouterr().out
    assert "Updated splent.contracts.json for the pins" in out
    # product:build's own lines stay out of the command's output.
    assert "Generating" not in out
    assert (ws / APP / "pyproject.toml").read_text() == before


def test_a_product_without_a_bundle_is_never_touched(ws, writes):
    (ws / APP / "deploy" / "docker-compose.yml").unlink()
    _pin(ws, "v1.1.0")
    deploy_freshness.keep_in_step(str(ws), APP)
    assert writes == []


def test_an_unresolved_pin_says_what_writes_them(ws, writes, capsys):
    _pin(ws, "v2.0.0")
    deploy_freshness.keep_in_step(str(ws), APP)
    assert writes == []
    assert "splent product:resolve fetches them" in capsys.readouterr().out


def test_an_editable_production_feature_says_to_build(ws, writes, capsys):
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_auth"]\n'
    )
    deploy_freshness.keep_in_step(str(ws), APP)
    assert writes == []
    assert "product:build --no-image" in capsys.readouterr().out


def test_a_failure_never_fails_the_command(ws, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise click.ClickException("no model")

    monkeypatch.setattr(product_build, "write_deploy_artifacts", broken)
    _pin(ws, "v1.1.0")
    deploy_freshness.keep_in_step(str(ws), APP)
    out = capsys.readouterr().out
    assert "could not be written again" in out and "no model" in out


def test_a_pin_changing_command_brings_them_along(ws, writes, capsys):
    """feature:attach, feature:upgrade, product:resolve and the rest are
    wrapped in keeps_ci_workflows, which now keeps these too."""

    @keeps_ci_workflows
    def attach():
        _pin(ws, "v1.1.0")

    attach()

    assert [declared for _, declared, _ in writes] == [[NEW]]
    assert "Updated splent.contracts.json" in capsys.readouterr().out
