"""The CLI reports the version of the code that runs, not the one an editable install recorded."""

import tomllib
from pathlib import Path

import splent_cli
from splent_cli.utils import running_version, template_drift


def _checkout_version() -> str:
    pyproject = Path(splent_cli.__file__).resolve().parents[2] / "pyproject.toml"
    return tomllib.loads(pyproject.read_text())["project"]["version"]


def test_a_checkout_reports_its_pyproject_version(monkeypatch):
    monkeypatch.setattr(running_version, "version", lambda name: "0.0.1")
    assert running_version.cli_version() == _checkout_version()


def test_templates_record_the_running_version():
    assert template_drift.CLI_VERSION == _checkout_version()


def test_an_installed_wheel_answers_through_its_metadata(monkeypatch, tmp_path):
    fake = tmp_path / "site" / "pkg" / "splent_cli" / "__init__.py"
    fake.parent.mkdir(parents=True)
    fake.write_text("")
    monkeypatch.setattr(splent_cli, "__file__", str(fake))
    monkeypatch.setattr(running_version, "version", lambda name: "9.9.9")
    assert running_version.cli_version() == "9.9.9"
