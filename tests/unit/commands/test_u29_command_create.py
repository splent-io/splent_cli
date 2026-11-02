"""
command:create turns a command name into a file and a Python identifier.
Names that cannot produce a valid module, or that would write outside the
commands directory, are refused before anything is written.
"""

import pytest
from click.testing import CliRunner

from splent_cli.commands.command import command_create as cc_mod


@pytest.fixture
def commands_dir(tmp_path, monkeypatch):
    cmds = tmp_path / "commands"
    cmds.mkdir()
    monkeypatch.setattr(cc_mod.PathUtils, "get_commands_path", lambda: str(cmds))
    return cmds


def _invoke(name, answer="n"):
    return CliRunner().invoke(cc_mod.command_create, [name], input=f"{answer}\n")


def _all_files(root):
    return sorted(p for p in root.parent.rglob("*") if p.is_file())


@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "a/b",
        "1abc",
        "class",
        "my cmd",
        "feature:",
        ":x",
        "a::b",
        "a:b:c",
        "db:1x",
        "foo\n",
        "a:b\n",
        "click",
        "current_app",
        "requires_app",
        "current-app",
    ],
)
def test_invalid_names_are_refused_and_nothing_is_written(commands_dir, name):
    result = _invoke(name)

    assert result.exit_code != 0
    assert "Invalid command name" in result.output
    assert _all_files(commands_dir) == []


def test_namespaced_name_creates_compilable_module(commands_dir):
    result = _invoke("feature:foo")

    assert result.exit_code == 0, result.output
    path = commands_dir / "feature_foo.py"
    source = path.read_text()
    compile(source, str(path), "exec")
    assert '@click.command("feature:foo"' in source
    assert "cli_command = feature_foo" in source


def test_dashed_name_keeps_click_name_and_maps_identifier(commands_dir):
    result = _invoke("db:dump-all")

    assert result.exit_code == 0, result.output
    path = commands_dir / "db_dump_all.py"
    source = path.read_text()
    compile(source, str(path), "exec")
    assert '@click.command("db:dump-all"' in source
    assert "def db_dump_all():" in source


def test_my_cmd_registers_as_my_cmd(commands_dir):
    result = _invoke("my-cmd")

    assert result.exit_code == 0, result.output
    path = commands_dir / "my_cmd.py"
    namespace = {}
    exec(compile(path.read_text(), str(path), "exec"), namespace)
    assert namespace["cli_command"].name == "my-cmd"


def test_existing_file_is_refused_with_nonzero_exit(commands_dir):
    (commands_dir / "my_cmd.py").write_text("# original\n")

    result = _invoke("my-cmd")

    assert result.exit_code != 0
    assert "already exists as file my_cmd.py" in result.output
    assert (commands_dir / "my_cmd.py").read_text() == "# original\n"


def test_flask_answer_adds_requires_app(commands_dir):
    result = _invoke("hello", answer="y")

    assert result.exit_code == 0, result.output
    source = (commands_dir / "hello.py").read_text()
    compile(source, "hello.py", "exec")
    assert "@requires_app" in source
    assert "from flask import current_app" in source
