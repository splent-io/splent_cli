"""clear:uploads resolves the directory features write to and never deletes
outside the product.

Features store public uploads in current_app.static_folder/uploads, that is
<WORKING_DIR>/<product>/src/<product>/static/uploads. The directory is built
from the product on disk (the product does not need to be importable), and a
path that does not resolve strictly inside the product directory is refused
before anything is deleted.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.clear import clear_uploads as mod
from splent_cli.commands.clear.clear_uploads import (
    clear_product_uploads,
    clear_uploads,
)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture
def product(tmp_path, monkeypatch):
    """A product named demo_app (not importable) with its usual layout."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "demo_app")
    monkeypatch.delenv("SPLENT", raising=False)
    monkeypatch.delenv("UPLOADS_DIR", raising=False)
    root = tmp_path / "demo_app"
    package = root / "src" / "demo_app"
    (package / "static").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='demo_app'\n")
    (root / ".git").mkdir()
    (package / "__init__.py").write_text("")
    return root


def _uploads(product):
    return product / "src" / "demo_app" / "static" / "uploads"


def _combined(result):
    return result.output + (result.stderr or "")


def test_clears_static_uploads_the_features_use(runner, product):
    uploads = _uploads(product)
    (uploads / "thumbs").mkdir(parents=True)
    (uploads / "a.jpg").write_bytes(b"x")
    (uploads / "thumbs" / "a.jpg").write_bytes(b"x")
    # The old target, which no feature writes to, is left alone.
    legacy = product / "src" / "demo_app" / "uploads"
    legacy.mkdir()
    (legacy / "keep.txt").write_text("keep")

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 0, _combined(result)
    assert "successfully cleared" in result.output
    assert uploads.is_dir()
    assert list(uploads.iterdir()) == []
    assert (legacy / "keep.txt").exists()


@pytest.mark.parametrize("uploads_dir", ["", ".", "..", "/"])
@pytest.mark.parametrize("dev_mode", ["true", "false"])
def test_uploads_dir_variable_cannot_redirect_the_deletion(
    runner, product, monkeypatch, uploads_dir, dev_mode
):
    """UPLOADS_DIR empty or escaping used to empty the product root."""
    monkeypatch.setenv("UPLOADS_DIR", uploads_dir)
    monkeypatch.setenv("SPLENT", dev_mode)

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 0, _combined(result)
    assert (product / "pyproject.toml").exists()
    assert (product / ".git").is_dir()
    assert (product / "src" / "demo_app" / "__init__.py").exists()


def test_missing_product_dir_exits_1_without_traceback(runner, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "nover_app")

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 1
    out = _combined(result)
    assert "Product directory not found" in out
    assert "Traceback" not in out
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_symlinked_uploads_outside_product_is_refused(runner, product, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    os.symlink(outside, _uploads(product))

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 1
    assert "not inside the product directory" in _combined(result)
    assert (outside / "precious.txt").exists()


def test_symlinked_uploads_to_package_root_is_refused(runner, product):
    package = product / "src" / "demo_app"
    os.symlink(package, _uploads(product))

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 1
    assert (package / "__init__.py").exists()
    assert (package / "static").is_dir()


def test_symlinked_entry_is_unlinked_not_followed(runner, product, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    uploads = _uploads(product)
    uploads.mkdir()
    os.symlink(outside, uploads / "link")

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 0, _combined(result)
    assert not os.path.lexists(uploads / "link")
    assert (outside / "precious.txt").exists()


@pytest.mark.parametrize("name", ["..", ".", "../demo_app", "a/b"])
def test_invalid_product_name_is_refused(runner, product, monkeypatch, name):
    monkeypatch.setenv("SPLENT_APP", name)

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 1
    assert "not a valid product name" in _combined(result)
    assert (product / "pyproject.toml").exists()


def test_refuses_without_product(runner, product, monkeypatch):
    monkeypatch.delenv("SPLENT_APP", raising=False)
    uploads = _uploads(product)
    uploads.mkdir()
    (uploads / "a.jpg").write_bytes(b"x")

    result = runner.invoke(clear_uploads, [])

    assert result.exit_code == 1
    assert "No product selected" in _combined(result)
    assert (uploads / "a.jpg").exists()


def test_helper_returns_errors_instead_of_exiting(product, monkeypatch):
    """db:reset calls the helper after dropping the schema: it must not exit."""
    uploads = _uploads(product)
    uploads.mkdir()
    (uploads / "a.jpg").write_bytes(b"x")

    def boom(path):
        raise PermissionError("denied")

    monkeypatch.setattr(mod.os, "remove", boom)
    errors = clear_product_uploads()

    assert len(errors) == 1
    assert "a.jpg" in errors[0]


def test_helper_reports_unresolvable_dir_without_exiting(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "nover_app")

    errors = clear_product_uploads()

    assert errors and "Product directory not found" in errors[0]
