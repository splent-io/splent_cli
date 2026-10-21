"""feature:contract compares and writes provides.commands_help.

The table holds how each command a feature adds is called and the first
line of its help, read from the decorators and the docstring. The dry run
compared every other field and not this one, so a changed docstring left
the contract "already up to date", and --write, which only writes when
something changed, never brought it to the marketplace card.
"""

import tomllib

from click.testing import CliRunner

from splent_cli.commands.feature.feature_contract import feature_contract
from splent_cli.commands.feature.feature_release import infer_contract, write_contract

NAME = "splent_feature_demo"

COMMANDS = '''import click


@click.command("greet")
@click.argument("who")
def greet(who):
    """{doc}"""
    click.echo(who)


cli_commands = [greet]
'''


def _workspace(tmp_path, monkeypatch, doc):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    src = tmp_path / NAME / "src" / "splent_io" / NAME
    src.mkdir(parents=True)
    (src / "__init__.py").write_text("")
    (src / "commands.py").write_text(COMMANDS.format(doc=doc))
    pyproject = tmp_path / NAME / "pyproject.toml"
    pyproject.write_text(f'[project]\nname = "{NAME}"\nversion = "0.1.0"\n')
    # The contract as a write left it, with the help of that docstring.
    contract = infer_contract(
        str(tmp_path / NAME),
        "splent_io",
        NAME,
        service_map={},
        table_map={},
        signal_map={},
        slot_map={},
    )
    write_contract(str(pyproject), contract, NAME)
    return src, pyproject


def _written_help(pyproject):
    with open(pyproject, "rb") as f:
        data = tomllib.load(f)
    return data["tool"]["splent"]["contract"]["provides"]["commands_help"]


def test_an_unchanged_docstring_is_up_to_date(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch, "Greet somebody.")

    result = CliRunner().invoke(feature_contract, [NAME])

    assert result.exit_code == 0, result.output
    assert "Contract is already up to date" in result.output


def test_the_dry_run_shows_a_changed_docstring(tmp_path, monkeypatch):
    src, _ = _workspace(tmp_path, monkeypatch, "Greet somebody.")
    (src / "commands.py").write_text(COMMANDS.format(doc="Say hello to WHO."))

    result = CliRunner().invoke(feature_contract, [NAME])

    assert result.exit_code == 0, result.output
    assert "Contract is already up to date" not in result.output
    assert (
        "~ provides.commands_help.greet.help: 'Greet somebody.' → "
        "'Say hello to WHO.'" in result.output
    )


def test_write_brings_it_to_the_contract(tmp_path, monkeypatch):
    src, pyproject = _workspace(tmp_path, monkeypatch, "Greet somebody.")
    (src / "commands.py").write_text(COMMANDS.format(doc="Say hello to WHO."))

    result = CliRunner().invoke(feature_contract, [NAME, "--write"])

    assert result.exit_code == 0, result.output
    assert _written_help(pyproject) == {
        "greet": {"usage": "WHO", "help": "Say hello to WHO."}
    }
