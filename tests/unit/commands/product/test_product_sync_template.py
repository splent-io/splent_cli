"""product:sync-template brings a product's SPLENT-owned files up to date."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_sync_template import product_sync_template


@pytest.fixture
def product_workspace(product_workspace):
    """The shared test_app, with the [tool.splent] table that makes it a
    product: sync-template and drift refuse a directory without it."""
    pyproject = product_workspace / "test_app" / "pyproject.toml"
    pyproject.write_text(pyproject.read_text() + "\n[tool.splent]\nfeatures = []\n")
    return product_workspace


def test_it_creates_a_file_a_newer_cli_added(product_workspace):
    """The dev .dockerignore arrived after many products were created. Missing
    files used to be skipped, so those products never got it."""
    result = CliRunner().invoke(product_sync_template, ["--docker", "--yes"])

    assert result.exit_code == 0, result.output
    ignore = product_workspace / "test_app/docker/Dockerfile.test_app.dev.dockerignore"
    assert ignore.is_file()
    assert "**/__pycache__" in ignore.read_text()
    assert "new file" in result.output


def test_dev_image_copies_only_what_pip_needs(product_workspace):
    """Copying whole directories carried the product's manifest and the
    bytecode caches into the build, so every derive rebuilt the image."""
    CliRunner().invoke(product_sync_template, ["--docker", "--yes"])

    dockerfile = (
        product_workspace / "test_app/docker/Dockerfile.test_app.dev"
    ).read_text()
    assert "COPY ${SPLENT_APP_DIR}/ ${SPLENT_APP_DIR}/" not in dockerfile
    assert "COPY splent_cli/ splent_cli/" not in dockerfile
    # Not even src/: the bytecode caches Python writes there changed it.
    assert "/src/ " not in dockerfile
    # The product's folder is a build argument: it need not be its name.
    assert "ARG SPLENT_APP_DIR=test_app" in dockerfile
    assert "COPY ${SPLENT_APP_DIR}/pyproject.toml" in dockerfile
    # System layers come before anything copied from the workspace.
    assert dockerfile.index("nodesource") < dockerfile.index("COPY ")


def test_a_second_run_has_nothing_to_do(product_workspace):
    CliRunner().invoke(product_sync_template, ["--docker", "--yes"])
    result = CliRunner().invoke(product_sync_template, ["--docker", "--yes"])

    assert "already up to date" in result.output


def test_drift_reports_a_file_a_newer_cli_added(product_workspace):
    """product:drift used to call a missing file up to date."""
    from splent_cli.commands.product.product_drift import product_drift

    result = CliRunner().invoke(product_drift, [])

    assert "Dockerfile.test_app.dev.dockerignore" in result.output
    assert "missing" in result.output
    assert "sync-template" in result.output


def test_drift_fails_only_when_asked_to_check(product_workspace):
    """A drift a CI cannot see is one nobody fixes, so --check exits 1."""
    from splent_cli.commands.product.product_drift import product_drift

    assert CliRunner().invoke(product_drift, []).exit_code == 0
    assert CliRunner().invoke(product_drift, ["--check"]).exit_code == 1


def _stored_cli_version(product_workspace):
    import tomllib

    pyproject = product_workspace / "test_app" / "pyproject.toml"
    return tomllib.loads(pyproject.read_text())["tool"]["splent"].get("cli_version")


def test_a_full_sync_records_the_cli_version(product_workspace):
    """drift kept saying "generated with" the CLI the product was created
    with, however many times it was brought up to date."""
    from splent_cli.utils.template_drift import CLI_VERSION

    result = CliRunner().invoke(product_sync_template, ["--yes"])

    assert result.exit_code == 0, result.output
    assert _stored_cli_version(product_workspace) == CLI_VERSION


def test_a_partial_sync_leaves_the_cli_version(product_workspace):
    CliRunner().invoke(product_sync_template, ["--docker", "--yes"])

    assert _stored_cli_version(product_workspace) is None


def test_a_dry_run_leaves_the_cli_version(product_workspace):
    CliRunner().invoke(product_sync_template, ["--dry-run"])

    assert _stored_cli_version(product_workspace) is None
