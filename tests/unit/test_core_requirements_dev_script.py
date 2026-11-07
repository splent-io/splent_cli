"""The development start script installs the framework or the CLI again when
the installed record of the checkout is stale.

The check is the Python that scripts/00_core_requirements_dev.sh runs:
exit 1 means install again.
"""

import importlib.metadata as md
import json
import re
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


class _Dist:
    def __init__(self, version, requires, url, editable=True):
        self.version = version
        self.requires = requires
        self._direct_url = json.dumps(
            {"url": url, "dir_info": {"editable": True}} if editable else {"url": url}
        )

    def read_text(self, name):
        return self._direct_url if name == "direct_url.json" else None


def _verdict(tmp_path, monkeypatch, declared_version, dist):
    root = tmp_path / "splent_framework"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "splent_framework"\n'
        f'version = "{declared_version}"\n'
        'dependencies = ["flask>=3"]\n'
    )

    def distribution(name):
        if dist is None:
            raise md.PackageNotFoundError(name)
        if callable(dist):
            return dist(root)
        return dist

    monkeypatch.setattr(md, "distribution", distribution)
    monkeypatch.setattr(sys, "argv", ["check", "splent_framework", str(root)])
    with pytest.raises(SystemExit) as exit_:
        exec(compile(_check_code(), "check", "exec"), {"__name__": "__main__"})
    return exit_.value.code


def _at_checkout(version, requires, editable=True):
    return lambda root: _Dist(version, requires, root.as_uri(), editable)


def test_a_record_of_another_version_is_installed_again(tmp_path, monkeypatch):
    dist = _at_checkout("1.18.2", ["flask>=3"])
    assert _verdict(tmp_path, monkeypatch, "1.26.0", dist) == 1


def test_a_current_record_is_left_alone(tmp_path, monkeypatch):
    dist = _at_checkout("1.26.0", ["Flask>=3", 'pytest; extra == "dev"'])
    assert _verdict(tmp_path, monkeypatch, "1.26.0", dist) == 0


def test_a_new_dependency_is_still_installed(tmp_path, monkeypatch):
    dist = _at_checkout("1.26.0", [])
    assert _verdict(tmp_path, monkeypatch, "1.26.0", dist) == 1


def test_a_missing_package_is_installed(tmp_path, monkeypatch):
    assert _verdict(tmp_path, monkeypatch, "1.26.0", None) == 1


def test_a_regular_install_is_replaced_by_the_checkout(tmp_path, monkeypatch):
    dist = _at_checkout("1.26.0", ["flask>=3"], editable=False)
    assert _verdict(tmp_path, monkeypatch, "1.26.0", dist) == 1


def test_an_editable_install_of_another_path_is_replaced(tmp_path, monkeypatch):
    dist = _Dist("1.26.0", ["flask>=3"], "file:///elsewhere/splent_framework")
    assert _verdict(tmp_path, monkeypatch, "1.26.0", dist) == 1
