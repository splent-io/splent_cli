"""SPLENT_ENV is read the way the framework reads it (FW-9).

The framework maps 'production' to 'prod' (and 'development', 'testing'),
strips and lowercases the value. The CLI and the dev install script used the
raw value, so with SPLENT_ENV=production the framework loaded features_prod
while the CLI and the install script looked for features_production.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from splent_cli.services import context

TEMPLATES = Path(__file__).resolve().parents[3] / "src" / "splent_cli" / "templates"


class TestResolveEnvNormalises:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("dev", "dev"),
            ("prod", "prod"),
            ("production", "prod"),
            (" Production ", "prod"),
            ("DEVELOPMENT", "dev"),
            ("testing", "test"),
            ("Dev", "dev"),
            ("staging", "staging"),
        ],
    )
    def test_splent_env_is_normalised(self, monkeypatch, raw, expected):
        monkeypatch.setenv("SPLENT_ENV", raw)
        assert context.resolve_env() == expected

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_splent_env_is_dev(self, monkeypatch, raw):
        monkeypatch.setenv("SPLENT_ENV", raw)
        assert context.resolve_env() == "dev"

    def test_flags_still_win(self, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "production")
        assert context.resolve_env(env_dev=True) == "dev"
        monkeypatch.setenv("SPLENT_ENV", "development")
        assert context.resolve_env(env_prod=True) == "prod"

    def test_works_without_the_framework_helper(self, monkeypatch):
        """An older framework has no normalize_splent_env: same mapping."""
        monkeypatch.setitem(
            sys.modules, "splent_framework.utils.pyproject_reader", None
        )
        monkeypatch.setenv("SPLENT_ENV", " Production ")
        assert context.resolve_env() == "prod"
        monkeypatch.setenv("SPLENT_ENV", "")
        assert context.resolve_env() == "dev"

    def test_refuses_production_under_the_long_spelling(self, monkeypatch):
        import click
        from click.testing import CliRunner

        @click.command("db:reset")
        @context.refuses_production
        def cmd():
            click.echo("ran")

        monkeypatch.delenv("SPLENT_CONTAINER", raising=False)
        monkeypatch.setenv("SPLENT_ENV", "production")
        result = CliRunner().invoke(cmd, [])
        assert result.exit_code == 1
        assert "ran" not in result.output

    def test_agrees_with_the_framework(self, monkeypatch):
        reader = pytest.importorskip("splent_framework.utils.pyproject_reader")
        normalize = getattr(reader, "normalize_splent_env", None)
        if normalize is None:
            pytest.skip("installed splent_framework has no normalize_splent_env")
        for raw in ("production", " Dev ", "TESTING", "staging"):
            monkeypatch.setenv("SPLENT_ENV", raw)
            assert context.resolve_env() == normalize(raw)


# ---------------------------------------------------------------------------
# scripts/00_install_features.sh picks the same list
# ---------------------------------------------------------------------------


STUB_PIP = """#!/bin/bash
[ "$1" = "show" ] && exit 1
echo "$*" >> "$PIP_LOG"
exit 0
"""


@pytest.fixture
def install_script(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")

    ws = tmp_path / "workspace"
    product = ws / "test_app"
    product.mkdir(parents=True)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\n[tool.splent]\n'
        'features = ["splent-io/splent_feature_auth@v1.0.0"]\n'
        'features_dev = ["splent-io/splent_feature_debug@v1.0.0"]\n'
        'features_prod = ["splent-io/splent_feature_sentry@v1.0.0"]\n'
    )
    for name in ("auth", "debug", "sentry"):
        (product / "features" / "splent_io" / f"splent_feature_{name}@v1.0.0").mkdir(
            parents=True
        )

    text = (
        Environment(loader=FileSystemLoader(str(TEMPLATES / "product")))
        .get_template("product_00_install_features.sh.j2")
        .render(product_name="test_app")
        .replace("/workspace/", f"{ws}/")
    )
    script = tmp_path / "install.sh"
    script.write_text(text)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pip = bin_dir / "pip"
    pip.write_text(STUB_PIP)
    pip.chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)

    def run(splent_env):
        log = tmp_path / "pip.log"
        if log.exists():
            log.unlink()
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "PIP_LOG": str(log),
            "WORKING_DIR": str(ws),
            "SPLENT_APP": "test_app",
            "SPLENT_ENV": splent_env,
        }
        result = subprocess.run(
            ["bash", str(script)], capture_output=True, text=True, env=env
        )
        assert result.returncode == 0, result.stderr
        return log.read_text() if log.exists() else ""

    return run


@pytest.mark.parametrize("raw", ["production", " Prod ", "PRODUCTION"])
def test_install_script_maps_production_to_features_prod(install_script, raw):
    installed = install_script(raw)
    assert "splent_feature_sentry" in installed
    assert "splent_feature_debug" not in installed


@pytest.mark.parametrize("raw", ["development", "Dev"])
def test_install_script_maps_development_to_features_dev(install_script, raw):
    installed = install_script(raw)
    assert "splent_feature_debug" in installed
    assert "splent_feature_sentry" not in installed
