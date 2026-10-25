"""
Tests for splent_cli.services.context

These functions have no external dependencies — just os.getenv and click.
Test them directly (not through a command) for clarity.
"""

import pytest
from pathlib import Path
from click.testing import CliRunner
import click

from splent_cli.services import context


# ---------------------------------------------------------------------------
# context.workspace()
# ---------------------------------------------------------------------------


class TestWorkspace:
    def test_default_is_workspace(self, monkeypatch):
        monkeypatch.delenv("WORKING_DIR", raising=False)
        # The default only exists inside the container; existence is not what
        # this test is about, so pin it true to keep the test hermetic.
        monkeypatch.setattr(Path, "exists", lambda self: True)
        assert context.workspace() == Path("/workspace")

    def test_reads_working_dir_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        assert context.workspace() == tmp_path

    def test_returns_path_object(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        assert isinstance(context.workspace(), Path)


# ---------------------------------------------------------------------------
# context.require_app()
# ---------------------------------------------------------------------------


class TestRequireApp:
    def test_returns_app_name(self, monkeypatch):
        monkeypatch.setenv("SPLENT_APP", "my_product")
        assert context.require_app() == "my_product"

    # Not set means neither the environment nor the workspace .env selects
    # one: the `workspace` fixture is an empty workspace, never the real one.
    def test_exits_when_not_set(self, workspace):
        # require_app() calls raise SystemExit(1) — test it directly
        with pytest.raises(SystemExit) as exc_info:
            context.require_app()
        assert exc_info.value.code == 1

    def test_exit_message_shown(self, workspace):
        """The error message is printed to stdout before exit."""

        # Wrap it in a minimal Click command so CliRunner can capture output
        @click.command()
        def _cmd():
            context.require_app()

        result = CliRunner().invoke(_cmd, [])
        assert result.exit_code == 1
        assert "SPLENT_APP" in result.output


# ---------------------------------------------------------------------------
# context.active_app(): the one rule for the active product
# ---------------------------------------------------------------------------


def _select(workspace, line="SPLENT_APP=selected_app"):
    """The workspace .env as product:select leaves it."""
    (workspace / ".env").write_text(f"WORKING_DIR=/workspace\n{line}\n")


class TestActiveApp:
    def test_the_environment_overrides_the_workspace_selection(
        self, workspace, monkeypatch
    ):
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "other_app")
        assert context.active_app() == "other_app"
        assert context.require_app() == "other_app"

    def test_without_an_override_the_workspace_env_selects(self, workspace):
        _select(workspace)
        assert context.active_app() == "selected_app"

    @pytest.mark.parametrize(
        "line",
        [
            'SPLENT_APP="selected_app"',
            "export SPLENT_APP=selected_app",
            "SPLENT_APP=selected_app  # the active product",
        ],
    )
    def test_the_workspace_env_is_parsed_like_any_env_file(self, workspace, line):
        _select(workspace, line)
        assert context.active_app() == "selected_app"

    def test_an_empty_override_is_detached_for_that_command(
        self, workspace, monkeypatch
    ):
        """`SPLENT_APP= splent product:create x`, with a product selected."""
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "")
        assert context.active_app() is None
        assert context.is_detached()

    def test_nothing_selected_anywhere_is_detached(self, workspace):
        (workspace / ".env").write_text("WORKING_DIR=/workspace\n")
        assert context.active_app() is None

    def test_the_workspace_can_be_named(self, tmp_path, workspace):
        other = tmp_path / "elsewhere"
        other.mkdir()
        _select(other, "SPLENT_APP=elsewhere_app")
        assert context.active_app(other) == "elsewhere_app"
        assert context.active_app() is None


class TestIsOverride:
    def test_another_product_than_the_selection(self, workspace, monkeypatch):
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "other_app")
        assert context.is_override()

    def test_the_selection_itself_is_not(self, workspace, monkeypatch):
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "selected_app")
        assert not context.is_override()
        monkeypatch.delenv("SPLENT_APP")
        assert not context.is_override()

    def test_nothing_selected_has_nothing_to_override(self, workspace, monkeypatch):
        monkeypatch.setenv("SPLENT_APP", "other_app")
        assert not context.is_override()


class TestSelectedApp:
    def test_is_the_file_whatever_the_environment_says(self, workspace, monkeypatch):
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "other_app")
        assert context.selected_app() == "selected_app"

    def test_none_without_a_workspace_env(self, workspace):
        assert context.selected_app() is None


class TestUseApp:
    def test_a_commands_option_becomes_the_active_product(self, workspace, monkeypatch):
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "selected_app")
        context.use_app("option_app")
        assert context.active_app() == "option_app"

    def test_the_workspace_selection_is_left_alone(self, workspace, monkeypatch):
        _select(workspace)
        before = (workspace / ".env").read_bytes()
        monkeypatch.setenv("SPLENT_APP", "selected_app")
        context.use_app("option_app")
        assert (workspace / ".env").read_bytes() == before
        assert context.selected_app() == "selected_app"


class TestRefuseActiveApp:
    def test_names_the_overridden_product(self, workspace, monkeypatch):
        _select(workspace)
        monkeypatch.setenv("SPLENT_APP", "other_app")

        @click.command()
        def _cmd():
            context.refuse_active_app("Or pass --no-select.")

        result = CliRunner().invoke(_cmd, [])
        assert result.exit_code == 1
        assert "A product is currently selected: other_app" in result.output
        assert "Or pass --no-select." in result.output

    def test_passes_when_detached(self, workspace):
        context.refuse_active_app()


# ---------------------------------------------------------------------------
# context.resolve_env()
# ---------------------------------------------------------------------------


class TestResolveEnv:
    def test_prod_flag_wins(self, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        assert context.resolve_env(env_dev=False, env_prod=True) == "prod"

    def test_dev_flag_wins(self, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        assert context.resolve_env(env_dev=True, env_prod=False) == "dev"

    def test_falls_back_to_splent_env(self, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        assert context.resolve_env(env_dev=False, env_prod=False) == "prod"

    def test_default_is_dev(self, monkeypatch):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        assert context.resolve_env(env_dev=False, env_prod=False) == "dev"

    def test_no_flags_no_env(self, monkeypatch):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        assert context.resolve_env() == "dev"
