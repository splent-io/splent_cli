"""Reading and writing .env files is lossless (P11-01).

load_env_file_with_markers kept the surrounding quotes as part of the value,
and env_line then quoted that value again. A value with a space or a "#"
gained one layer of literal quotes on the first deploy, and an operator's
filled-in <SET> secret gained another on every redeploy, until MariaDB
rejected the password. The parser now inverts env_line exactly, and env_line
escapes backslashes before quotes, so parse(env_line(k, v)) == v.
"""

import itertools
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from dotenv import dotenv_values

from splent_cli.commands.product.product_build import (
    load_env_file_with_markers,
    product_build,
)
from splent_cli.commands.product.product_deploy import product_deploy
from splent_cli.utils.io_utils import env_line, parse_env_line, parse_env_value

TRICKY_VALUES = [
    "plain",
    "",
    "a b#c",
    "my pass#1",
    'say "hi"',
    '"already quoted"',
    "'single'",
    "back\\slash",
    'back\\"mixed',
    "trailing\\",
    "  padded  ",
    "C:\\path with space\\",
    "Quiénes somos",
    "x=y#z",
    "<SET>",
    "a|b;c&d",
    "(x)",
]


def _alphabet_values():
    """Every short string over the characters that need care."""
    alphabet = ["a", " ", "#", '"', "'", "\\", "="]
    for n in range(1, 4):
        for combo in itertools.product(alphabet, repeat=n):
            yield "".join(combo)


@pytest.mark.parametrize("value", TRICKY_VALUES)
def test_parse_inverts_env_line(value):
    assert parse_env_line(env_line("KEY", value)) == ("KEY", value)


def test_parse_inverts_env_line_for_every_short_string():
    for value in _alphabet_values():
        assert parse_env_line(env_line("KEY", value)) == ("KEY", value), value


@pytest.mark.parametrize("value", TRICKY_VALUES)
def test_dotenv_reads_what_env_line_wrote(tmp_path, value):
    """The app reads the file with python-dotenv, so it must agree."""
    if value != value.strip() and not value.strip():
        pytest.skip("whitespace-only values are not meaningful")
    f = tmp_path / ".env"
    f.write_text(env_line("KEY", value), encoding="utf-8")
    assert dotenv_values(f)["KEY"] == value


@pytest.mark.parametrize("value", ["<SET>", "a|b", "a;b", "a&b", "(x)", "a b"])
def test_bash_sources_what_env_line_wrote(tmp_path, value):
    """product:restart sources the file with bash before starting the app.

    A bare <SET> placeholder is a redirection there, the source fails and the
    app never starts, with nothing on screen to say why.
    """
    import subprocess

    f = tmp_path / ".env"
    f.write_text(env_line("KEY", value), encoding="utf-8")
    out = subprocess.run(
        ["bash", "-c", f'set -a && . "{f}" && set +a && printf %s "$KEY"'],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout == value


def test_parse_env_value_strips_one_layer_of_quotes():
    assert parse_env_value('"a b#c"') == "a b#c"
    assert parse_env_value('"say \\"hi\\""') == 'say "hi"'
    assert parse_env_value('"a\\\\b"') == "a\\b"
    assert parse_env_value("'a \\\" b'") == 'a \\" b'
    assert parse_env_value("bare#value") == "bare#value"


def test_load_env_file_with_markers_unquotes(tmp_path):
    f = tmp_path / ".env.deploy.example"
    f.write_text(
        'MAP_QUERY="a b#c"\n'
        "# user-tunable: yours to edit.\n"
        'ABOUT_NAV_LABEL="Quiénes somos"\n'
        "export PLAIN=1\n"
        "SINGLE='x y'\n"
    )
    values, tunable = load_env_file_with_markers(str(f))
    assert values == {
        "MAP_QUERY": "a b#c",
        "ABOUT_NAV_LABEL": "Quiénes somos",
        "PLAIN": "1",
        "SINGLE": "x y",
    }
    assert tunable == {"ABOUT_NAV_LABEL"}


# ── product:deploy, three times in a row ────────────────────────────────────


def _deploy_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    docker_dir = tmp_path / "test_app" / "docker"
    docker_dir.mkdir(parents=True)
    (docker_dir.parent / "deploy").mkdir(exist_ok=True)
    (docker_dir.parent / "deploy" / ".env.example").write_text(
        'MAP_QUERY="a b#c"\nDB_PASSWORD=<SET>\nPLAIN=1\n'
    )
    (docker_dir.parent / "deploy" / "docker-compose.yml").write_text(
        "services:\n  web:\n    image: test\n"
    )
    return docker_dir


def _run_deploy(args=(), input=None):
    def fake_run(cmd, *a, **kw):
        if "exec" in cmd:
            return MagicMock(returncode=0, stdout="200", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("splent_cli.commands.product.product_deploy.require_docker"),
        patch(
            "splent_cli.commands.product.product_derive._extract_host_ports",
            return_value=[],
        ),
        patch(
            "splent_cli.commands.product.product_derive._containers_using_port",
            return_value=[],
        ),
        patch(
            "splent_cli.commands.product.product_deploy.subprocess.run",
            side_effect=fake_run,
        ),
    ):
        return CliRunner(mix_stderr=False).invoke(
            product_deploy, list(args), input=input
        )


def test_three_deploys_keep_quoted_template_and_operator_values(tmp_path, monkeypatch):
    docker_dir = _deploy_workspace(tmp_path, monkeypatch)
    env_deploy = docker_dir.parent / "deploy" / ".env"

    first = _run_deploy(input="my pass#1\n")
    assert first.exit_code == 0, first.output
    after_first = env_deploy.read_text()

    for _ in range(2):
        again = _run_deploy()
        assert again.exit_code == 0, again.output
        assert env_deploy.read_text() == after_first

    values = dotenv_values(env_deploy)
    assert values["MAP_QUERY"] == "a b#c"
    assert values["DB_PASSWORD"] == "my pass#1"
    assert values["PLAIN"] == "1"


def test_build_does_not_requote_a_quoted_product_value(product_workspace):
    docker_dir = product_workspace / "test_app" / "docker"
    (docker_dir / ".env.prod.example").write_text('SITE_TITLE="My Lab Site"\n')
    result = CliRunner(mix_stderr=False).invoke(
        product_build, ["--skip-preflight", "--no-image"]
    )
    assert result.exit_code == 0, result.output
    example = docker_dir.parent / "deploy" / ".env.example"
    assert 'SITE_TITLE="My Lab Site"\n' in example.read_text()
    assert dotenv_values(example)["SITE_TITLE"] == "My Lab Site"
