"""Tests for product:select — SystemExit on missing product, .env update."""

from click.testing import CliRunner
from splent_cli.commands.product.product_select import select_app


def _make_product(path):
    """A folder product:select accepts: pyproject.toml with [tool.splent]."""
    path.mkdir()
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "{path.name}"\n[tool.splent]\nfeatures = []\n'
    )


class TestProductSelect:
    def test_exits_when_product_not_found(self, workspace):
        runner = CliRunner(mix_stderr=True)
        result = runner.invoke(select_app, ["nonexistent_app"])
        assert result.exit_code == 1
        assert (
            "not found" in result.output.lower() or "nonexistent_app" in result.output
        )

    def test_creates_env_entry_when_product_exists(self, workspace):
        _make_product(workspace / "myapp")
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(select_app, ["myapp"])
        assert result.exit_code == 0
        env_content = (workspace / ".env").read_text()
        assert "SPLENT_APP=myapp" in env_content

    def test_updates_existing_env_entry(self, workspace):
        _make_product(workspace / "myapp")
        _make_product(workspace / "otherapp")
        (workspace / ".env").write_text("SPLENT_APP=otherapp\n")
        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(select_app, ["myapp"])
        assert result.exit_code == 0
        env_content = (workspace / ".env").read_text()
        assert "SPLENT_APP=myapp" in env_content
        assert "SPLENT_APP=otherapp" not in env_content


class TestFolderAndName:
    """The folder is anything; the product's name is its [project].name."""

    def _popeye(self, workspace):
        (workspace / "POPEYE").mkdir()
        (workspace / "POPEYE" / "pyproject.toml").write_text(
            '[project]\nname = "popeye_app"\n[tool.splent]\nfeatures = []\n'
        )

    def test_selecting_the_folder_writes_the_name_and_the_folder(self, workspace):
        self._popeye(workspace)
        result = CliRunner(mix_stderr=False).invoke(select_app, ["POPEYE"])
        assert result.exit_code == 0, result.output
        env = (workspace / ".env").read_text()
        assert "SPLENT_APP=popeye_app\n" in env
        assert "SPLENT_APP_DIR=POPEYE\n" in env

    def test_selecting_the_name_finds_the_folder(self, workspace):
        self._popeye(workspace)
        (workspace / ".env").write_text("SPLENT_APP=old\nSPLENT_APP_DIR=old\n")
        result = CliRunner(mix_stderr=False).invoke(select_app, ["popeye_app"])
        assert result.exit_code == 0, result.output
        env = (workspace / ".env").read_text()
        assert env == "SPLENT_APP=popeye_app\nSPLENT_APP_DIR=POPEYE\n"

    def test_the_active_product_is_the_folder_and_its_name_is_separate(
        self, workspace, monkeypatch
    ):
        from splent_cli.services import context

        self._popeye(workspace)
        monkeypatch.setenv("SPLENT_APP", "popeye_app")
        monkeypatch.setenv("SPLENT_APP_DIR", "POPEYE")
        assert context.active_app() == "POPEYE"
        assert context.product_name() == "popeye_app"
        assert context.docker_name() == "popeye_app"

    def test_an_override_of_the_name_wins_over_a_folder_of_another_product(
        self, workspace, monkeypatch
    ):
        from splent_cli.services import context

        self._popeye(workspace)
        _make_product(workspace / "other")
        monkeypatch.setenv("SPLENT_APP", "other")
        monkeypatch.setenv("SPLENT_APP_DIR", "POPEYE")
        assert context.active_app() == "other"

    def test_a_name_alone_finds_its_folder(self, workspace, monkeypatch):
        from splent_cli.services import context

        self._popeye(workspace)
        monkeypatch.setenv("SPLENT_APP", "popeye_app")
        monkeypatch.delenv("SPLENT_APP_DIR", raising=False)
        assert context.active_app() == "POPEYE"

    def test_an_upper_case_name_is_lower_case_for_docker(self, workspace, monkeypatch):
        from splent_cli.services import context

        (workspace / "BRUTUS").mkdir()
        (workspace / "BRUTUS" / "pyproject.toml").write_text(
            '[project]\nname = "BRUTUS"\n[tool.splent]\nfeatures = []\n'
        )
        monkeypatch.setenv("SPLENT_APP", "BRUTUS")
        assert context.product_name("BRUTUS") == "BRUTUS"
        assert context.docker_name("BRUTUS") == "brutus"
