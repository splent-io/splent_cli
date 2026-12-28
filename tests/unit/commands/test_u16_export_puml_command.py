"""product:diagram command through CliRunner, on a temporary workspace.

Docker, network and PlantUML are never reached: the SPL model is a working
copy on disk (or deliberately absent), subprocess.run is stubbed and the
stale-contract check is patched.
"""

import os
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_diagram import product_diagram

UVL = """features
\tdemo_spl
\t\tmandatory
\t\t\tauth {org 'splent-io', package 'splent_feature_auth'}
\t\toptional
\t\t\tblog {org 'splent-io', package 'splent_feature_blog'}
constraints
\tblog => auth
"""

BLOG_MODELS = """class Post(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"))
"""

AUTH_MODELS = """class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
"""


def _pyproject(spl="demo_spl", features_dev=()):
    lines = ["[tool.splent]"]
    if spl:
        lines.append(f'spl = "{spl}"')
    lines.append('features = ["splent-io/splent_feature_auth@v1.0.0"]')
    if features_dev:
        quoted = ", ".join(f'"{f}"' for f in features_dev)
        lines.append(f"features_dev = [{quoted}]")
    return "\n".join(lines) + "\n"


def _feature(ws: Path, package: str, models: str):
    root = ws / "app" / "features" / "splent_io" / package
    pkg = root / "src" / "splent_io" / package
    pkg.mkdir(parents=True)
    (pkg / "models.py").write_text(models)
    return root


@pytest.fixture
def refresh_seen():
    return {}


@pytest.fixture
def ws(tmp_path, monkeypatch, refresh_seen):
    workspace = tmp_path / "ws"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "pyproject.toml").write_text(_pyproject())
    model_dir = workspace / "splent_spl_demo"
    model_dir.mkdir()
    (model_dir / "demo_spl.uvl").write_text(UVL)
    _feature(workspace, "splent_feature_auth", AUTH_MODELS)
    _feature(workspace, "splent_feature_blog", BLOG_MODELS)

    monkeypatch.setenv("WORKING_DIR", str(workspace))
    monkeypatch.setenv("SPLENT_APP", "app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)

    def fake_refresh(workspace_arg, features, **kwargs):
        refresh_seen["features"] = list(features)
        return []

    monkeypatch.setattr(
        "splent_cli.utils.contract_freshness.check_and_refresh_contracts",
        fake_refresh,
    )

    def no_subprocess(cmd, **kwargs):
        raise AssertionError(f"unexpected subprocess {cmd}")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    return workspace


def _invoke(*args):
    return CliRunner().invoke(product_diagram, list(args))


def test_default_mode_writes_feature_model(ws):
    result = _invoke()
    assert result.exit_code == 0, result.output
    puml = (ws / "app" / "exports" / "puml" / "app.puml").read_text()
    assert "blog ..> auth : requires" in puml


def test_classes_mode_draws_fk_with_ondelete(ws):
    result = _invoke("--classes")
    assert result.exit_code == 0, result.output
    puml = (ws / "app" / "exports" / "puml" / "app_classes.puml").read_text()
    assert 'User "1" -- "*" Post : user_id' in puml.splitlines()


def test_output_option_sets_the_base(ws, tmp_path):
    target = tmp_path / "docs" / "model"
    result = _invoke("--deps", "-o", str(target))
    assert result.exit_code == 0, result.output
    assert (tmp_path / "docs" / "model.puml").is_file()


def test_two_mode_flags_are_rejected(ws):
    result = _invoke("--classes", "--deps")
    assert result.exit_code == 2
    assert "Choose one diagram mode" in result.output
    assert not (ws / "app" / "exports").exists()


def test_unresolvable_spl_reports_where_it_looked(ws):
    (ws / "app" / "pyproject.toml").write_text(_pyproject(spl="ghost_spl"))
    result = _invoke()
    assert result.exit_code == 1
    assert "ghost_spl" in result.output
    assert "Looked in" in result.output
    assert "Set [tool.splent].spl" not in result.output


def test_product_without_spl_and_legacy_uvl_reports_both_keys(ws):
    (ws / "app" / "pyproject.toml").write_text(_pyproject(spl=None))
    result = _invoke()
    assert result.exit_code == 1
    assert "No UVL file found" in result.output


def test_legacy_uvl_is_used_when_product_names_no_spl(ws):
    (ws / "app" / "pyproject.toml").write_text(
        _pyproject(spl=None) + '\n[tool.splent.uvl]\nfile = "legacy.uvl"\n'
    )
    (ws / "app" / "uvl").mkdir()
    (ws / "app" / "uvl" / "legacy.uvl").write_text(UVL)
    result = _invoke("--deps")
    assert result.exit_code == 0, result.output
    assert "legacy.uvl" in result.output


def test_stale_contract_check_includes_features_dev_by_default(ws, refresh_seen):
    (ws / "app" / "pyproject.toml").write_text(
        _pyproject(features_dev=["splent-io/splent_feature_blog"])
    )
    result = _invoke("--deps")
    assert result.exit_code == 0, result.output
    assert "splent-io/splent_feature_blog" in refresh_seen["features"]


def test_render_failure_makes_the_command_fail(ws, monkeypatch):
    def fake(cmd, **kwargs):
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "PlantUML", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Syntax Error?")

    monkeypatch.setattr(subprocess, "run", fake)
    result = _invoke("--deps", "--png")
    assert result.exit_code == 1
    assert "PlantUML failed to render diagram" in result.output
    assert "Syntax Error?" in result.output
    assert os.path.isfile(ws / "app" / "exports" / "puml" / "app_deps.puml")
