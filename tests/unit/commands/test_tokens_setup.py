"""tokens:setup names every variable check:github needs, on any forge."""

from click.testing import CliRunner

from splent_cli.commands.tokens_setup import tokens


def test_github_user_is_listed_on_github(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
    out = CliRunner().invoke(tokens).output
    assert "GITHUB_USER=<your github.com username>" in out


def test_github_user_is_listed_on_a_self_hosted_forge(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
    out = CliRunner().invoke(tokens).output
    assert "GITHUB_USER=<your git.example.org username>" in out
    assert "SPLENT_FORGE_TOKEN=" in out
