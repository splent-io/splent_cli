"""Commands that need the product's app run where the app's dependencies are.

Building the app imports what the features declare, which the product's
image installs and the CLI's does not. From the CLI container, db:upgrade,
db:seed and the features' own commands died on the first such import
(a product's identities feature needs authlib).
"""

import pytest
from click.testing import CliRunner

from splent_cli import cli as cli_module
from splent_cli.services import web_container


@pytest.fixture
def from_the_cli_container(monkeypatch, workspace):
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    # The selected product, as product:select leaves it: no override.
    (workspace / ".env").write_text("SPLENT_APP=hub_app\n")
    monkeypatch.setenv("SPLENT_APP", "hub_app")
    # Feature commands are discovered by building the app; nothing to find here.
    monkeypatch.setattr(cli_module.SPLENTCLI, "_load_feature_commands", lambda self: {})
    delegated = []

    def delegate(product, argv):
        delegated.append((product, argv))
        return 7

    monkeypatch.setattr(web_container, "delegate", delegate)
    return delegated


def _app_needs(monkeypatch, module="authlib"):
    """Building the app fails the way it does without a feature's package."""

    def build():
        try:
            raise ModuleNotFoundError(f"No module named '{module}'", name=module)
        except ModuleNotFoundError as e:
            raise RuntimeError(
                "Cannot import splent_io.splent_feature_identities"
            ) from e

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", build)


def test_an_app_command_runs_in_the_web_container_when_a_package_is_missing_here(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: name == "hub_app_web")
    _app_needs(monkeypatch)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == [("hub_app", ["db:status"])]
    assert result.exit_code == 7


def test_its_arguments_go_along(from_the_cli_container, monkeypatch):
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_needs(monkeypatch)

    CliRunner().invoke(cli_module.cli, ["db:reset", "-y"])

    assert from_the_cli_container == [("hub_app", ["db:reset", "-y"])]


def test_an_app_that_builds_here_runs_here(from_the_cli_container, monkeypatch):
    """db:migrate formats the migrations it writes with the CLI's ruff, which
    the product's image does not have."""
    monkeypatch.setattr(web_container, "running", lambda name: True)
    built = []

    class _App:
        def app_context(self):
            built.append(True)
            raise SystemExit(0)

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", lambda: _App())

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert built == [True]


def test_a_feature_command_this_container_cannot_see_is_delegated(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: True)

    CliRunner().invoke(cli_module.cli, ["feature:hubcatalog", "rebuild", "--all"])

    assert from_the_cli_container == [
        ("hub_app", ["feature:hubcatalog", "rebuild", "--all"])
    ]


def test_without_the_web_container_a_missing_dependency_says_what_to_do(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: False)
    _app_needs(monkeypatch)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert result.exit_code != 0
    assert "authlib" in result.output
    assert "product:up" in result.output


def test_inside_the_product_container_nothing_is_delegated(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_needs(monkeypatch)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert "authlib" in result.output


class TestTheDelegatedCommandRunsAsTheWorkspacesOwner:
    """db:seed, a feature's command or a product's own command ran as root in
    the web container, and the bytecode and files it wrote in the working
    copies stayed root's; the next release could not rewrite them."""

    def _seen(self, monkeypatch, tmp_path, container=None):
        from splent_cli.services import web_container as wc

        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setattr(wc, "_workspace_owner", lambda: (1000, 1000))
        seen = []

        class Done:
            returncode = 0
            stdout = "splent:x:1000:1000::/home/splent:/bin/bash\n"
            stderr = ""

        monkeypatch.setattr(wc, "run", lambda cmd, **kw: seen.append(cmd) or Done())
        wc.delegate("demo_app", ["db:seed"], container=container)
        return [cmd for cmd in seen if "-lc" in cmd][0]

    def test_in_the_development_container(self, monkeypatch, tmp_path):
        cmd = self._seen(monkeypatch, tmp_path)
        assert cmd[cmd.index("-u") + 1] == "1000:1000"
        assert cmd[cmd.index("-u") + 2 :][:2] == ["-e", "SPLENT_APP=demo_app"]

    def test_a_container_the_caller_names_keeps_its_user(self, monkeypatch, tmp_path):
        cmd = self._seen(monkeypatch, tmp_path, container="demo_app_web_deploy")
        assert "-u" not in cmd


# What building the app here logs before the command moves to the web
# container is not shown: the web container builds it again and logs there.


def _app_logs_then(monkeypatch, outcome):
    """Building the app logs a warning and a failure, then OUTCOME()."""
    import logging

    def build():
        log = logging.getLogger("splent_framework.app_factory")
        log.warning("PUBLIC_LINK is deprecated")
        log.error("Failed to initialise: features")
        return outcome()

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", build)


def _missing_package():
    try:
        raise ModuleNotFoundError("No module named 'authlib'", name="authlib")
    except ModuleNotFoundError as e:
        raise RuntimeError("Cannot import splent_io.splent_feature_x") from e


def test_the_build_here_says_nothing_before_the_command_moves(
    from_the_cli_container, monkeypatch, caplog
):
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_logs_then(monkeypatch, _missing_package)

    result = CliRunner(mix_stderr=False).invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == [("hub_app", ["db:status"])]
    for seen in (caplog.text, result.output, result.stderr):
        assert "deprecated" not in seen
        assert "Failed to initialise" not in seen


def test_with_splent_debug_it_says_it_all_the_same(
    from_the_cli_container, monkeypatch, caplog
):
    monkeypatch.setenv("SPLENT_DEBUG", "1")
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_logs_then(monkeypatch, _missing_package)

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert "PUBLIC_LINK is deprecated" in caplog.text


def test_a_build_that_fails_for_another_reason_keeps_its_logs(
    from_the_cli_container, monkeypatch, caplog
):
    monkeypatch.setattr(web_container, "running", lambda name: True)

    def broken():
        raise ValueError("config.py says no")

    _app_logs_then(monkeypatch, broken)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert isinstance(result.exception, ValueError)
    assert "PUBLIC_LINK is deprecated" in caplog.text
    assert "Failed to initialise: features" in caplog.text


def test_a_build_that_runs_here_keeps_its_logs(
    from_the_cli_container, monkeypatch, caplog
):
    class _App:
        def app_context(self):
            raise SystemExit(0)

    _app_logs_then(monkeypatch, _App)

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert "PUBLIC_LINK is deprecated" in caplog.text


def test_the_loggers_are_left_as_they_were(from_the_cli_container, monkeypatch):
    import logging

    handle = logging.Logger.handle
    monkeypatch.setattr(web_container, "running", lambda name: True)
    _app_logs_then(monkeypatch, _missing_package)

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert logging.Logger.handle is handle


@pytest.mark.parametrize(
    "argv", [["db:status", "--help"], ["storage:migrate", "--dry-run", "--help"]]
)
def test_the_help_of_an_app_command_builds_no_app(
    from_the_cli_container, monkeypatch, argv
):
    """Scripts ask for a command's help to find out whether it exists, and
    building the app for it took a second."""
    monkeypatch.setattr(web_container, "running", lambda name: True)
    built = []
    monkeypatch.setattr(
        "splent_cli.utils.dynamic_imports.get_app", lambda: built.append(True)
    )

    result = CliRunner().invoke(cli_module.cli, argv)

    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output
    assert built == []
    assert from_the_cli_container == []


def test_help_after_the_end_of_options_is_an_argument(
    from_the_cli_container, monkeypatch
):
    monkeypatch.setattr(web_container, "running", lambda name: True)
    built = []

    class _App:
        def app_context(self):
            built.append(True)
            raise SystemExit(0)

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", lambda: _App())

    CliRunner().invoke(cli_module.cli, ["db:status", "--", "--help"])

    assert built == [True]


# An app that could not be built here for a missing package is not built
# here again, only to fail the same way, before the command moves.

ABSENT = "splent_absent_package_for_tests"


@pytest.fixture
def built(monkeypatch):
    calls = []

    def build():
        calls.append(True)
        raise SystemExit(0)

    monkeypatch.setattr("splent_cli.utils.dynamic_imports.get_app", build)
    return calls


@pytest.fixture
def product_pyproject(workspace):
    path = workspace / "hub_app" / "pyproject.toml"
    path.parent.mkdir()
    path.write_text("[project]\nname = 'hub_app'\n")
    return path


def test_after_a_missing_package_the_command_moves_without_building_here(
    from_the_cli_container, monkeypatch, built, product_pyproject
):
    from splent_cli.utils import app_elsewhere

    monkeypatch.setattr(web_container, "running", lambda name: True)
    app_elsewhere.remember("hub_app", ABSENT)

    result = CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == [("hub_app", ["db:status"])]
    assert result.exit_code == 7
    assert built == []


def test_a_feature_command_moves_without_looking_for_it_here(
    from_the_cli_container, monkeypatch, product_pyproject
):
    from splent_cli.utils import app_elsewhere

    monkeypatch.setattr(web_container, "running", lambda name: True)
    looked = []
    monkeypatch.setattr(
        cli_module.SPLENTCLI,
        "_load_feature_commands",
        lambda self: looked.append(True) or {},
    )
    app_elsewhere.remember("hub_app", ABSENT)

    CliRunner().invoke(cli_module.cli, ["feature:hubcatalog", "rebuild"])

    assert from_the_cli_container == [("hub_app", ["feature:hubcatalog", "rebuild"])]
    assert looked == []


def test_a_command_without_the_app_stays_here(
    from_the_cli_container, monkeypatch, product_pyproject
):
    from splent_cli.utils import app_elsewhere

    monkeypatch.setattr(web_container, "running", lambda name: True)
    app_elsewhere.remember("hub_app", ABSENT)

    CliRunner().invoke(cli_module.cli, ["version"])
    CliRunner().invoke(cli_module.cli, ["db:status", "--help"])

    assert from_the_cli_container == []


def test_a_package_installed_since_builds_here_again(
    from_the_cli_container, monkeypatch, built, product_pyproject
):
    from splent_cli.utils import app_elsewhere

    monkeypatch.setattr(web_container, "running", lambda name: True)
    app_elsewhere.remember("hub_app", "json")

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert built == [True]


def test_a_changed_product_builds_here_again(
    from_the_cli_container, monkeypatch, built, product_pyproject
):
    import os

    from splent_cli.utils import app_elsewhere

    monkeypatch.setattr(web_container, "running", lambda name: True)
    app_elsewhere.remember("hub_app", ABSENT)
    stat = product_pyproject.stat()
    os.utime(product_pyproject, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))

    CliRunner().invoke(cli_module.cli, ["db:status"])

    assert from_the_cli_container == []
    assert built == [True]


class TestTheAppBuildIsWrittenDown:
    def _get_app(self, monkeypatch, build):
        from splent_cli.utils import dynamic_imports

        monkeypatch.setattr(dynamic_imports, "module_name", "hub_app")
        monkeypatch.setattr(dynamic_imports, "_app_instance", None)
        monkeypatch.setattr(dynamic_imports, "_app_failure", None)
        monkeypatch.setattr(dynamic_imports, "_build_app", build)
        return dynamic_imports.get_app

    def test_a_missing_package_is_written_down(
        self, monkeypatch, workspace, product_pyproject
    ):
        from splent_cli.utils import app_elsewhere

        def build():
            try:
                raise ModuleNotFoundError(ABSENT, name=ABSENT)
            except ModuleNotFoundError as e:
                raise RuntimeError("Cannot import a feature") from e

        with pytest.raises(RuntimeError):
            self._get_app(monkeypatch, build)()

        assert app_elsewhere.lacks_packages("hub_app")

    def test_an_app_built_here_clears_it(
        self, monkeypatch, workspace, product_pyproject
    ):
        from splent_cli.utils import app_elsewhere

        app_elsewhere.remember("hub_app", ABSENT)
        self._get_app(monkeypatch, lambda: object())()

        assert not app_elsewhere.lacks_packages("hub_app")

    def test_another_failure_is_not(self, monkeypatch, workspace, product_pyproject):
        from splent_cli.utils import app_elsewhere

        def build():
            raise RuntimeError("database down")

        with pytest.raises(RuntimeError):
            self._get_app(monkeypatch, build)()

        assert not app_elsewhere.lacks_packages("hub_app")


def test_the_help_does_not_build_an_app_that_lacks_a_package_here(
    monkeypatch, workspace, product_pyproject
):
    from splent_cli.utils import app_elsewhere

    monkeypatch.setenv("SPLENT_APP", "hub_app")
    built = []
    monkeypatch.setattr(
        "splent_cli.utils.dynamic_imports.get_app", lambda: built.append(True)
    )
    app_elsewhere.remember("hub_app", ABSENT)

    result = CliRunner().invoke(cli_module.cli, ["--help"])

    assert result.exit_code == 0
    assert built == []


def test_what_was_written_down_an_hour_ago_is_tried_again(workspace, product_pyproject):
    import os
    import time

    from splent_cli.utils import app_elsewhere

    app_elsewhere.remember("hub_app", ABSENT)
    assert app_elsewhere.lacks_packages("hub_app")
    old = time.time() - app_elsewhere.MAX_AGE - 1
    os.utime(app_elsewhere._mark("hub_app"), (old, old))

    assert not app_elsewhere.lacks_packages("hub_app")
