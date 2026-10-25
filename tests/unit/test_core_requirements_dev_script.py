"""The development start script installs the framework or the CLI again when
pip's record of the checkout is stale.

The check is the Python that scripts/00_core_requirements_dev.sh runs:
exit 1 means install again.
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

TEMPLATE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "splent_cli"
    / "templates"
    / "product"
    / "product_00_core_requirements_dev.sh.j2"
)


def _check_code() -> str:
    text = TEMPLATE.read_text()
    return re.search(r"<<'PY'[^\n]*\n(.*?)\nPY\n", text, re.S).group(1)


def _verdict(tmp_path, monkeypatch, declared_version, shown):
    root = tmp_path / "splent_framework"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "splent_framework"\n'
        f'version = "{declared_version}"\n'
        'dependencies = ["flask>=3"]\n'
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=shown, stderr=""),
    )
    monkeypatch.setattr(sys, "argv", ["check", "splent_framework", str(root)])
    with pytest.raises(SystemExit) as exit_:
        exec(compile(_check_code(), "check", "exec"), {"__name__": "__main__"})
    return exit_.value.code


def test_a_record_of_another_version_is_installed_again(tmp_path, monkeypatch):
    shown = "Name: splent_framework\nVersion: 1.18.2\nRequires: flask\n"
    assert _verdict(tmp_path, monkeypatch, "1.26.0", shown) == 1


def test_a_current_record_is_left_alone(tmp_path, monkeypatch):
    shown = "Name: splent_framework\nVersion: 1.26.0\nRequires: flask\n"
    assert _verdict(tmp_path, monkeypatch, "1.26.0", shown) == 0


def test_a_new_dependency_is_still_installed(tmp_path, monkeypatch):
    shown = "Name: splent_framework\nVersion: 1.26.0\nRequires: \n"
    assert _verdict(tmp_path, monkeypatch, "1.26.0", shown) == 1
