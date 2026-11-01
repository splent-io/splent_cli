"""The process's copy of the product .env follows the file when the CLI rewrites it.

dynamic_imports loads the product's docker/.env on import, and Compose lets
the process environment beat --env-file. product:derive merges a new .env and
starts the stacks from the same process, so after a pin moved from nginx 1.2.0
to 1.6.0 the container still mounted 1.2.0's template.
"""

import os

import pytest

import splent_cli
from splent_cli.utils import dynamic_imports

KEYS = ("NGINX_FEATURE_HOST_DIR", "REDIS_PORT", "MARIADB_HOSTNAME", "REDIS_PASSWORD")


@pytest.fixture
def product(tmp_path, monkeypatch):
    docker = tmp_path / "app" / "docker"
    docker.mkdir(parents=True)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(splent_cli, "SHELL_ENV", dict(os.environ))
    monkeypatch.setattr(dynamic_imports, "_product_env_files", set())
    monkeypatch.setattr(dynamic_imports, "_product_env_changes", {})
    monkeypatch.setattr(dynamic_imports, "_chosen_env", None)
    yield docker / ".env"
    for key in (*KEYS, "SPLENT_ENV"):
        os.environ.pop(key, None)


def test_the_rewritten_file_replaces_the_copy(product):
    product.write_text("NGINX_FEATURE_HOST_DIR=/cache/nginx@v1.2.0\n")
    dynamic_imports._load_product_env()

    product.write_text("NGINX_FEATURE_HOST_DIR=/cache/nginx@v1.6.0\n")
    dynamic_imports.reload_product_env(str(product))

    assert os.environ["NGINX_FEATURE_HOST_DIR"] == "/cache/nginx@v1.6.0"


def test_a_key_the_new_file_drops_goes_back_to_what_it_was(product, monkeypatch):
    # From the workspace .env, under the product's value until now.
    monkeypatch.setenv("MARIADB_HOSTNAME", "workspace_db")
    product.write_text("MARIADB_HOSTNAME=product_db\nREDIS_PORT=6392\n")
    dynamic_imports._load_product_env()

    product.write_text("\n")
    dynamic_imports.reload_product_env(str(product))

    assert os.environ["MARIADB_HOSTNAME"] == "workspace_db"
    assert "REDIS_PORT" not in os.environ


def test_a_value_set_since_is_left_alone(product):
    product.write_text("REDIS_PORT=6392\n")
    dynamic_imports._load_product_env()
    os.environ["REDIS_PORT"] = "7000"

    product.write_text("\n")
    dynamic_imports.reload_product_env(str(product))

    assert os.environ["REDIS_PORT"] == "7000"


def test_the_shell_still_wins_after_a_reload(product, monkeypatch):
    monkeypatch.setenv("REDIS_PORT", "mine")
    monkeypatch.setattr(splent_cli, "SHELL_ENV", dict(os.environ))
    product.write_text("REDIS_PORT=6392\n")
    dynamic_imports._load_product_env()

    product.write_text("REDIS_PORT=6400\n")
    dynamic_imports.reload_product_env(str(product))

    assert os.environ["REDIS_PORT"] == "mine"


def test_a_file_the_process_never_read_changes_nothing(product, tmp_path):
    product.write_text("REDIS_PORT=6392\n")
    dynamic_imports._load_product_env()
    other = tmp_path / "other" / "docker" / ".env"
    other.parent.mkdir(parents=True)
    other.write_text("REDIS_PORT=1\n")
    product.write_text("REDIS_PORT=6400\n")

    dynamic_imports.reload_product_env(str(other))

    assert os.environ["REDIS_PORT"] == "6392"


def _deployed(product):
    """A product product:deploy left: docker/.env says prod, deploy/.env
    holds the production secrets."""
    product.write_text("SPLENT_ENV=prod\nREDIS_PORT=6392\n")
    deploy = product.parent.parent / "deploy"
    deploy.mkdir()
    (deploy / ".env").write_text("REDIS_PASSWORD=from-deploy\n")


def test_back_to_development_the_deployment_secrets_go(product):
    """product:up --dev started a feature's development Redis with the
    password of deploy/.env, which the development app did not have."""
    _deployed(product)
    dynamic_imports._load_product_env()
    assert os.environ["REDIS_PASSWORD"] == "from-deploy"

    dynamic_imports.use_product_env("dev")

    assert "REDIS_PASSWORD" not in os.environ
    assert os.environ["SPLENT_ENV"] == "dev"
    assert os.environ["REDIS_PORT"] == "6392"


def test_production_keeps_the_deployment_settings(product):
    _deployed(product)
    dynamic_imports._load_product_env()

    dynamic_imports.use_product_env("prod")

    assert os.environ["REDIS_PASSWORD"] == "from-deploy"
