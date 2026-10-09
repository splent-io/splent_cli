"""env:set: one atomic write per run, the forge branches, and the group's
bare and wizard behaviour (env-set.md)."""

import os
from types import MappingProxyType

import pytest
from click.testing import CliRunner

import splent_cli

from splent_cli.commands.env import env_set as env_set_mod
from splent_cli.commands.env.env_set import env_set_group, load_env

FORGE_VARS = (
    "SPLENT_FORGE_HOST",
    "SPLENT_FORGE_KIND",
    "SPLENT_FORGE_USER",
    "SPLENT_FORGE_TOKEN",
    "GITHUB_USER",
    "GITHUB_TOKEN",
)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    for name in FORGE_VARS:
        monkeypatch.delenv(name, raising=False)
    # SHELL_ENV is the environment the CLI started with, before load_dotenv.
    # Keep the real shell's forge variables out of it.
    monkeypatch.setattr(
        splent_cli,
        "SHELL_ENV",
        MappingProxyType(
            {k: v for k, v in splent_cli.SHELL_ENV.items() if k not in FORGE_VARS}
        ),
    )
    return tmp_path


def _invoke(args, input=None):
    runner = CliRunner(mix_stderr=False)
    return runner.invoke(env_set_group, args, input=input)


# ---------------------------------------------------------------------------
# P03-01: atomic write, both keys in one write, OSError as a clean error
# ---------------------------------------------------------------------------


class TestAtomicWrite:
    def test_failed_write_keeps_previous_env(self, ws, monkeypatch):
        original = "".join(f"KEY_{i}=value_{i}\n" for i in range(200))
        (ws / ".env").write_text(original)

        def boom(*args, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "replace", boom)
        result = _invoke(["pypi"], input="pypi-abc\n")

        assert result.exit_code != 0
        assert not isinstance(result.exception, OSError), result.exception
        assert "No space left on device" in result.stderr
        assert "Traceback" not in result.output + result.stderr
        assert (ws / ".env").read_text() == original
        leftovers = [p.name for p in ws.iterdir() if p.name != ".env"]
        assert leftovers == []

    def test_forge_writes_file_once(self, ws, monkeypatch):
        (ws / ".env").write_text("A=1\n")
        calls = []
        real = env_set_mod.atomic_write

        def spy(path, content, **kwargs):
            calls.append(content)
            return real(path, content, **kwargs)

        monkeypatch.setattr(env_set_mod, "atomic_write", spy)
        result = _invoke(["forge"], input="alice\ntok-1\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert len(calls) == 1
        assert "SPLENT_FORGE_USER=alice" in calls[0]
        assert "SPLENT_FORGE_TOKEN=tok-1" in calls[0]

    def test_pypi_writes_file_once(self, ws, monkeypatch):
        calls = []
        real = env_set_mod.atomic_write

        def spy(path, content, **kwargs):
            calls.append(content)
            return real(path, content, **kwargs)

        monkeypatch.setattr(env_set_mod, "atomic_write", spy)
        result = _invoke(["pypi"], input="pypi-abc\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert len(calls) == 1

    def test_keeps_the_file_mode(self, ws):
        env = ws / ".env"
        env.write_text("A=1\n")
        env.chmod(0o600)
        _invoke(["pypi"], input="pypi-abc\n")
        assert (env.stat().st_mode & 0o777) == 0o600


# ---------------------------------------------------------------------------
# P03-14: env:set forge and the hidden github alias
# ---------------------------------------------------------------------------


class TestEnvSetForge:
    def test_writes_splent_forge_variables_by_default(self, ws):
        result = _invoke(["forge"], input="alice\nforge-token\n")

        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert env["SPLENT_FORGE_USER"] == "alice"
        assert env["SPLENT_FORGE_TOKEN"] == "forge-token"
        assert "GITHUB_USER" not in env
        assert "GITHUB_TOKEN" not in env
        assert "git.splent.io configuration updated." in result.output

    def test_writes_github_variables_on_github_com(self, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
        result = _invoke(["forge"], input="alice\nghp_abc\n")

        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert env["GITHUB_USER"] == "alice"
        assert env["GITHUB_TOKEN"] == "ghp_abc"
        assert "SPLENT_FORGE_USER" not in env
        assert "SPLENT_FORGE_TOKEN" not in env

    def test_forgejo_host_writes_splent_forge_variables(self, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        result = _invoke(["forge"], input="bob\nfj-token\n")

        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert env["SPLENT_FORGE_USER"] == "bob"
        assert env["SPLENT_FORGE_TOKEN"] == "fj-token"
        assert "git.example.org username" in result.output

    def test_github_alias_is_hidden_and_behaves_like_forge(self, ws):
        help_result = _invoke(["--help"])
        assert "github" not in help_result.output

        result = _invoke(["github"], input="carol\nalias-token\n")
        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert env["SPLENT_FORGE_USER"] == "carol"
        assert env["SPLENT_FORGE_TOKEN"] == "alias-token"

    def test_rewrite_keeps_pairs_comments_and_blank_lines(self, ws):
        (ws / ".env").write_text(
            "# a comment\nWORKING_DIR=/workspace\n\nSPLENT_APP=demo\n"
        )
        result = _invoke(["forge"], input="alice\ntok\n")

        assert result.exit_code == 0, result.output + result.stderr
        content = (ws / ".env").read_text()
        assert content.startswith(
            "# a comment\nWORKING_DIR=/workspace\n\nSPLENT_APP=demo\n"
        )
        assert "SPLENT_FORGE_USER=alice" in content

    def test_token_is_not_echoed(self, ws):
        result = _invoke(["forge"], input="alice\nsecret-token-xyz\n")
        assert "secret-token-xyz" not in result.output


# ---------------------------------------------------------------------------
# P03-18: on github.com a stale SPLENT_FORGE_* pair must not keep winning
# ---------------------------------------------------------------------------


class TestGithubShadowing:
    def test_forge_on_github_wins_over_stale_splent_forge_token(self, ws, monkeypatch):
        from splent_cli.utils import forge

        monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
        (ws / ".env").write_text(
            "SPLENT_FORGE_HOST=github.com\n"
            "SPLENT_FORGE_USER=olduser\n"
            "SPLENT_FORGE_TOKEN=oldtoken123\n"
        )
        result = _invoke(["forge"], input="alice\nghp_new\n")

        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert "SPLENT_FORGE_TOKEN" not in env
        assert "SPLENT_FORGE_USER" not in env
        assert env["SPLENT_FORGE_HOST"] == "github.com"
        assert env["GITHUB_TOKEN"] == "ghp_new"
        assert "SPLENT_FORGE_TOKEN" in result.output

        # What a fresh shell loading this .env resolves.
        for name in FORGE_VARS:
            monkeypatch.delenv(name, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        assert forge.token() == "ghp_new"
        assert forge.user() == "alice"

    def test_warns_when_the_shell_still_exports_the_old_pair(self, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "oldtoken123")
        monkeypatch.setattr(
            splent_cli,
            "SHELL_ENV",
            MappingProxyType(
                {**splent_cli.SHELL_ENV, "SPLENT_FORGE_TOKEN": "oldtoken123"}
            ),
        )
        result = _invoke(["forge"], input="alice\nghp_new\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert "unset SPLENT_FORGE_TOKEN" in result.output
        assert "oldtoken123" not in result.output

    def test_no_unset_notice_for_a_value_loaded_from_env(self, ws, monkeypatch):
        # On a host run, load_dotenv copies the stale pair from .env into
        # os.environ. The shell never exported it, so only "Removed" applies.
        monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
        (ws / ".env").write_text(
            "SPLENT_FORGE_USER=olduser\nSPLENT_FORGE_TOKEN=oldtoken123\n"
        )
        monkeypatch.setenv("SPLENT_FORGE_USER", "olduser")
        monkeypatch.setenv("SPLENT_FORGE_TOKEN", "oldtoken123")
        result = _invoke(["forge"], input="alice\nghp_new\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert "Removed SPLENT_FORGE_USER and SPLENT_FORGE_TOKEN" in result.output
        assert "unset" not in result.output
        assert "still exports" not in result.output

    def test_no_notice_without_a_stale_pair(self, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "github.com")
        result = _invoke(["forge"], input="alice\nghp_new\n")
        assert "unset" not in result.output
        assert "Removed" not in result.output

    def test_forgejo_keeps_github_fallback_pair(self, ws):
        (ws / ".env").write_text("GITHUB_USER=old\nGITHUB_TOKEN=old-gh\n")
        result = _invoke(["forge"], input="alice\nnew\n")

        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert env["GITHUB_TOKEN"] == "old-gh"
        assert env["SPLENT_FORGE_TOKEN"] == "new"


# ---------------------------------------------------------------------------
# P03-28: bare invocation, wizard dispatch and invalid option
# ---------------------------------------------------------------------------


class TestEnvSetGroupBehaviour:
    def test_bare_env_set_prints_nothing(self, ws):
        result = _invoke([])
        assert result.exit_code == 0
        assert result.output == ""
        assert result.stderr == ""
        assert not (ws / ".env").exists()

    def test_wizard_option_two_sets_pypi(self, ws):
        result = _invoke(["--wizard"], input="2\npypi-wiz\n3\n")

        assert result.exit_code == 0, result.output + result.stderr
        env = load_env()
        assert env["TWINE_USERNAME"] == "__token__"
        assert env["TWINE_PASSWORD"] == "pypi-wiz"
        assert "Leaving wizard." in result.output

    def test_wizard_option_one_sets_forge(self, ws):
        result = _invoke(["--wizard"], input="1\nalice\nwiz-token\n3\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert load_env()["SPLENT_FORGE_TOKEN"] == "wiz-token"

    def test_wizard_invalid_option_reprompts(self, ws):
        result = _invoke(["--wizard"], input="9\n3\n")

        assert result.exit_code == 0
        assert "Invalid option. Try again." in result.output
        assert result.output.count("=== SPLENT ENV CONFIG WIZARD ===") == 2
        assert "Leaving wizard." in result.output
        assert not (ws / ".env").exists()
