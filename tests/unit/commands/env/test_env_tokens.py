"""env:tokens names every variable check:forge needs, on any forge."""

from click.testing import CliRunner

from splent_cli.commands.env.env_tokens import env_tokens


def test_github_user_is_listed_on_github(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
    out = CliRunner().invoke(env_tokens).output
    assert "GITHUB_USER=<your github.com username>" in out
    assert "GITHUB_TOKEN=" in out


def test_forge_user_is_listed_on_a_self_hosted_forge(monkeypatch):
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
    out = CliRunner().invoke(env_tokens).output
    assert "SPLENT_FORGE_USER=<your git.example.org username>" in out
    assert "SPLENT_FORGE_TOKEN=" in out
    assert "GITHUB_USER" not in out


def test_default_forge_is_git_splent_io(monkeypatch):
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    out = CliRunner().invoke(env_tokens).output
    assert "git.splent.io" in out
    assert "github.com" not in out


def test_points_at_check_forge_and_not_at_source_env(monkeypatch):
    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    out = CliRunner().invoke(env_tokens).output
    assert "splent check:forge" in out
    assert "check:github" not in out
    # The CLI loads .env itself; telling the reader to source it was noise.
    assert "source .env" not in out


def test_every_host_the_product_uses_gets_its_own_steps(monkeypatch):
    from splent_cli.services import remote

    monkeypatch.delenv("SPLENT_FORGE_HOST", raising=False)
    monkeypatch.setattr(
        remote,
        "accounts",
        lambda: [remote.account(), remote.account_for_host("gitlab.com")],
    )
    out = CliRunner().invoke(env_tokens).output
    assert "SPLENT_FORGE_TOKEN=" in out
    assert "GITLAB_TOKEN=glpat-" in out
    assert "https://gitlab.com/-/user_settings/personal_access_tokens" in out
    assert "Enable scopes api, write_registry" in out
