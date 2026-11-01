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

# GNU stat's -c, which the containers have and macOS's stat lacks.
STUB_STAT = """#!/bin/bash
if [ "$1" = "-c" ] && [ "$2" = "%u:%g" ]; then echo "$(id -u):$(id -g)"; exit 0; fi
exec /usr/bin/stat "$@"
"""


@pytest.fixture
def run_script(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash not available")

    def run(features, failing=()):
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
        stat = bin_dir / "stat"
        stat.write_text(STUB_STAT)
        stat.chmod(0o755)
        # python3 parses the pyproject; the manifest update it also runs is
        # best effort and may fail here without affecting the result.
        (bin_dir / "python3").symlink_to(sys.executable)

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
