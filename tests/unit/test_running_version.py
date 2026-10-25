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


class _Dist:
    """A distribution as importlib.metadata hands it over."""

    def __init__(self, version, direct_url=None):
        self.version = version
        self._direct_url = direct_url

    def read_text(self, name):
        return self._direct_url if name == "direct_url.json" else None


def _checkout(tmp_path, name="splent_framework", version="1.26.0"):
    root = tmp_path / name
    root.mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version}"\n'
    )
    return root


def _editable(root):
    return '{"dir_info": {"editable": true}, "url": "file://%s"}' % root


class TestInstalledVersion:
    """pip records an editable install's version once, and the workspace
    released the framework eight times since: the release gate refused
    splent_framework>=1.26 in a container that ran 1.26."""

    def test_an_editable_install_reports_its_checkout(self, monkeypatch, tmp_path):
        root = _checkout(tmp_path)
        monkeypatch.setattr(
            running_version,
            "distribution",
            lambda name: _Dist("1.18.2", _editable(root)),
        )
        assert running_version.installed_version("splent_framework") == "1.26.0"

    def test_a_wheel_reports_its_metadata(self, monkeypatch):
        monkeypatch.setattr(
            running_version,
            "distribution",
            lambda name: _Dist("1.18.2", '{"url": "https://pypi.org/x.whl"}'),
        )
        assert running_version.installed_version("splent_framework") == "1.18.2"

    def test_a_checkout_of_another_project_is_not_believed(self, monkeypatch, tmp_path):
        root = _checkout(tmp_path, name="something_else", version="7.0.0")
        monkeypatch.setattr(
            running_version,
            "distribution",
            lambda name: _Dist("1.18.2", _editable(root)),
        )
        assert running_version.installed_version("splent_framework") == "1.18.2"

    def test_a_checkout_that_is_gone_falls_back_to_the_metadata(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(
            running_version,
            "distribution",
            lambda name: _Dist("1.18.2", _editable(tmp_path / "gone")),
        )
        assert running_version.installed_version("splent_framework") == "1.18.2"

    def test_nothing_installed_is_none(self):
        assert running_version.installed_version("surely_not_installed_xyz") is None

    def test_names_compare_as_pip_compares_them(self, monkeypatch, tmp_path):
        root = _checkout(tmp_path, name="splent-framework")
        monkeypatch.setattr(
            running_version,
            "distribution",
            lambda name: _Dist("1.0.0", _editable(root)),
        )
        assert running_version.installed_version("splent_framework") == "1.26.0"


def test_check_env_and_version_name_the_same_versions(
    runner, product_workspace, monkeypatch, tmp_path
):
    """check:env said CLI 1.34.1 / Framework 1.18.2 where version said 1.44.0
    and 1.26.0, in the same container."""
    import json

    from splent_cli.commands.check.check_env import check_env
    from splent_cli.commands.version import version

    (tmp_path / "checkouts").mkdir()
    framework = _checkout(tmp_path / "checkouts", version="1.26.0")
    cli = _checkout(tmp_path / "checkouts", name="splent_cli", version="1.44.0")
    dists = {
        "splent_framework": _Dist("1.18.2", _editable(framework)),
        "splent_cli": _Dist("1.34.1", _editable(cli)),
    }

    def distribution(name):
        if name in dists:
            return dists[name]
        raise running_version.PackageNotFoundError(name)

    monkeypatch.setattr(running_version, "distribution", distribution)

    env_out = runner.invoke(check_env).output
    snapshot = json.loads(runner.invoke(version, ["--json"]).output)

    assert "CLI 1.44.0 / Framework 1.26.0" in env_out
    assert (snapshot["cli"], snapshot["framework"]) == ("1.44.0", "1.26.0")
