"""While production is deployed, the CLI builds the app from deploy/.env.

product:deploy writes SPLENT_ENV=prod into the product's docker/.env. The CLI
used to pick which env file to read before reading that line, so it built a
ProductionConfig app from the development .env, which has no SECRET_KEY, and
every command that builds the app died. It now reads the deployment's
settings as well: deploy/.env, or docker/.env.deploy for a deployment made
before the deploy bundle.
"""

import os

import click
import pytest
from click.testing import CliRunner

import splent_cli
from splent_cli.services import context
from splent_cli.utils import dynamic_imports

KEYS = ("SPLENT_ENV", "SECRET_KEY", "MARIADB_HOSTNAME", "MARIADB_PASSWORD")


@pytest.fixture
def product(tmp_path, monkeypatch):
    docker = tmp_path / "app" / "docker"
    docker.mkdir(parents=True)
    (docker.parent / "deploy").mkdir(exist_ok=True)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "app")
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    # What the shell exported before the CLI read any .env.
    monkeypatch.setattr(splent_cli, "SHELL_ENV", dict(os.environ))
    yield docker
    for key in KEYS:
        os.environ.pop(key, None)


def test_dev_reads_the_dev_env_only(product):
    (product / ".env").write_text("SPLENT_ENV=dev\nMARIADB_HOSTNAME=app_db\n")
    (product / ".env.deploy").write_text(
        "SECRET_KEY=s\nMARIADB_HOSTNAME=app_db_deploy\n"
    )
    path = dynamic_imports._load_product_env()
    assert path.endswith(".env")
    assert os.environ["MARIADB_HOSTNAME"] == "app_db"
    assert "SECRET_KEY" not in os.environ


def test_prod_reads_the_deploy_env_over_the_dev_one(product):
    (product / ".env").write_text(
        "SPLENT_ENV=prod\nMARIADB_HOSTNAME=app_db\nMARIADB_PASSWORD=dev\n"
    )
    (product / ".env.deploy").write_text(
        "SPLENT_ENV=prod\nSECRET_KEY=s3cret\nMARIADB_HOSTNAME=app_db_deploy\n"
        "MARIADB_PASSWORD=prod\n"
    )
    path = dynamic_imports._load_product_env()
    assert path.endswith(".env.deploy")
    assert os.environ["SECRET_KEY"] == "s3cret"
    assert os.environ["MARIADB_HOSTNAME"] == "app_db_deploy"
    assert os.environ["MARIADB_PASSWORD"] == "prod"


def test_prod_reads_the_deploy_bundle_env(product):
    (product / ".env").write_text("SPLENT_ENV=prod\nMARIADB_HOSTNAME=app_db\n")
    (product.parent / "deploy" / ".env").write_text(
        "SECRET_KEY=s3cret\nMARIADB_HOSTNAME=app_db_deploy\n"
    )
    path = dynamic_imports._load_product_env()
    assert path.endswith("deploy/.env")
    assert os.environ["MARIADB_HOSTNAME"] == "app_db_deploy"


def test_the_shell_still_wins(product, monkeypatch):
    monkeypatch.setenv("MARIADB_HOSTNAME", "mine")
    monkeypatch.setattr(splent_cli, "SHELL_ENV", dict(os.environ))
    (product / ".env").write_text("SPLENT_ENV=prod\n")
    (product / ".env.deploy").write_text("SECRET_KEY=s\nMARIADB_HOSTNAME=deploy\n")
    dynamic_imports._load_product_env()
    assert os.environ["MARIADB_HOSTNAME"] == "mine"


def test_missing_secret_key_is_a_clean_message(monkeypatch):
    def create_app():
        raise RuntimeError("SECRET_KEY environment variable must be set in production.")

    monkeypatch.setattr(dynamic_imports, "_app_instance", None)
    monkeypatch.setattr(dynamic_imports, "get_create_app", lambda: create_app)
    monkeypatch.setattr(dynamic_imports, "_join_the_products_network", lambda: None)
    with pytest.raises(click.ClickException) as e:
        dynamic_imports.get_app()
    assert "deploy/.env" in e.value.message
    assert "product:up --dev" in e.value.message


class TestRefusesProduction:
    @staticmethod
    def _cmd():
        @click.command("db:seed")
        @context.refuses_production
        def cmd():
            click.echo("seeded")

        return cmd

    def test_dev_runs(self, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        assert "seeded" in CliRunner().invoke(self._cmd()).output

    def test_prod_from_the_cli_is_refused(self, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        result = CliRunner().invoke(self._cmd())
        assert result.exit_code == 1
        assert "refuses to run against production" in result.output
        assert "seeded" not in result.output

    def test_the_production_container_refuses_too(self, monkeypatch):
        """A docker exec into it has SPLENT_CONTAINER=product as well, and
        reached the production database with db:reset (FW-8)."""
        monkeypatch.setenv("SPLENT_ENV", "prod")
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.delenv("SPLENT_SEEDING_FRESH_DB", raising=False)
        result = CliRunner().invoke(self._cmd())
        assert result.exit_code == 1
        assert "seeded" not in result.output
        assert "This is the production container" in result.output
        assert "product:sync-template" in result.output
        assert "product:up --dev" not in result.output

    def test_its_start_may_seed_the_database_it_found_empty(self, monkeypatch):
        """04_handle_migrations seeds on purpose when RUN_DB_SEED=true."""
        monkeypatch.setenv("SPLENT_ENV", "prod")
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setenv("SPLENT_SEEDING_FRESH_DB", "1")
        assert "seeded" in CliRunner().invoke(self._cmd()).output

    @pytest.mark.parametrize("container", ["cli", ""])
    def test_only_inside_the_production_container(self, container, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        monkeypatch.setenv("SPLENT_CONTAINER", container)
        monkeypatch.setenv("SPLENT_SEEDING_FRESH_DB", "1")
        result = CliRunner().invoke(self._cmd())
        assert result.exit_code == 1
        assert "seeded" not in result.output

    def test_and_only_to_seed(self, monkeypatch):
        @click.command("db:reset")
        @context.refuses_production
        def reset():
            click.echo("wiped")

        monkeypatch.setenv("SPLENT_ENV", "prod")
        monkeypatch.setenv("SPLENT_CONTAINER", "product")
        monkeypatch.setenv("SPLENT_SEEDING_FRESH_DB", "1")
        result = CliRunner().invoke(reset)
        assert result.exit_code == 1
        assert "wiped" not in result.output

    @pytest.mark.parametrize(
        "module, name, args",
        [
            ("splent_cli.commands.database.db_seed", "db_seed", ["-y"]),
            ("splent_cli.commands.database.db_reset", "db_reset", ["-y"]),
            ("splent_cli.commands.database.db_rollback", "db_rollback", ["notes"]),
        ],
    )
    def test_destructive_db_commands_are_guarded(
        self, module, name, args, product_workspace, monkeypatch
    ):
        import importlib

        monkeypatch.setenv("SPLENT_ENV", "prod")
        monkeypatch.setenv("SPLENT_CONTAINER", "cli")
        cmd = getattr(importlib.import_module(module), name)
        result = CliRunner().invoke(cmd, args)
        assert result.exit_code == 1
        assert "refuses to run against production" in result.output
