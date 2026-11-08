"""scripts/00_install_features.sh, run for real against a stub pip.

Every time the dev container is created (each product:derive after a
product:down) it installs every feature. One pip call per feature resolved
the dependencies seven times over and took most of a restart.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

TEMPLATES = (
    Path(__file__).resolve().parents[4] / "src" / "splent_cli" / "templates" / "product"
)

FEATURES = [
    "splent-io/splent_feature_auth@v1.0.0",
    "splent-io/splent_feature_redis@v1.0.0",
    "splent-io/splent_feature_broken@v1.0.0",
]

STUB_PIP = """#!/bin/bash
[ "$1" = "show" ] && exit 1
echo "$*" >> "$PIP_LOG"
case "$*" in *splent_feature_broken*) exit 1 ;; esac
exit 0
"""


@pytest.fixture
def run_script(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")

    def run(features, failing=(), uv=None, overrides=None):
        ws = tmp_path / "workspace"
        product = ws / "test_app"
        feats = "".join(f'"{f}", ' for f in features)
        product.mkdir(parents=True)
        (product / "pyproject.toml").write_text(
            f'[project]\nname = "test_app"\n[tool.splent]\nfeatures = [{feats}]\n'
        )
        for f in features:
            (product / "features" / "splent_io" / f.split("/", 1)[1]).mkdir(
                parents=True
            )
        for f, entries in (overrides or {}).items():
            body = ", ".join(f'"{e}"' for e in entries)
            (product / "features" / "splent_io" / f / "pyproject.toml").write_text(
                f'[project]\nname = "{f}"\n[tool.uv]\noverride-dependencies = [{body}]\n'
            )

        text = (
            Environment(loader=FileSystemLoader(str(TEMPLATES)))
            .get_template("product_00_install_features.sh.j2")
            .render(product_name="test_app")
            .replace("/workspace/", f"{ws}/")
        )
        script = tmp_path / "install.sh"
        script.write_text(text)

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        pip = bin_dir / "pip"
        pip.write_text(STUB_PIP)
        pip.chmod(0o755)
        if uv is not None:
            (bin_dir / "uv").write_text(uv)
            (bin_dir / "uv").chmod(0o755)
        # python3 parses the pyproject; the manifest update it also runs is
        # best effort and may fail here without affecting the result. A
        # wrapper, not a symlink: a venv's python reached through a symlink
        # elsewhere finds no pyvenv.cfg and runs without the venv.
        python3 = bin_dir / "python3"
        if not python3.exists():
            python3.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            python3.chmod(0o755)

        log = tmp_path / "pip.log"
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "PIP_LOG": str(log),
            "WORKING_DIR": str(ws),
            "SPLENT_APP": "test_app",
        }
        env.pop("SPLENT_ENV", None)
        result = subprocess.run(
            ["bash", str(script)], capture_output=True, text=True, env=env
        )
        calls = log.read_text().splitlines() if log.exists() else []
        return result, calls

    return run


def test_all_features_go_to_pip_in_one_call(run_script):
    result, calls = run_script(FEATURES[:2])

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert "splent_feature_auth@v1.0.0" in calls[0]
    assert "splent_feature_redis@v1.0.0" in calls[0]
    assert "--no-build-isolation" in calls[0]
    assert "2 installed, 0 already up to date." in result.stdout


def test_a_failing_feature_is_named_and_the_others_still_install(run_script):
    result, calls = run_script(FEATURES)

    assert result.returncode == 0, result.stderr
    assert "FAIL: error installing splent-io/splent_feature_broken@v1.0.0" in (
        result.stdout
    )
    assert "FAIL: error installing splent-io/splent_feature_auth" not in (result.stdout)
    assert "2 installed, 0 already up to date." in result.stdout


STUB_UV = """#!/bin/bash
echo "$*" >> "$PIP_LOG"
while [ $# -gt 0 ]; do
    [ "$1" = "--overrides" ] && cat "$2" >> "$PIP_LOG"
    shift
done
exit 0
"""


def test_uv_applies_the_overrides_of_the_features(run_script):
    result, calls = run_script(
        FEATURES[:2],
        uv=STUB_UV,
        overrides={"splent_feature_auth@v1.0.0": ["python-sat>=1.8.dev19"]},
    )

    assert result.returncode == 0, result.stderr
    assert calls[0].startswith("pip install --system --overrides ")
    assert calls[1] == "python-sat>=1.8.dev19"


def test_uv_goes_without_overrides_when_none_are_declared(run_script):
    result, calls = run_script(FEATURES[:2], uv=STUB_UV)

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1 and "--overrides" not in calls[0]
