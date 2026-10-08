"""feature:rename never leaves a half-renamed feature behind.

A non-UTF-8 file used to stop the rewrite midway; the rollback then moved
the folder back but left src/<ns>/<new> and the files already rewritten,
while reporting 'rolled back'.
"""

import os

import pytest
from click.testing import CliRunner

import splent_cli.commands.feature.feature_rename as rename_module
from splent_cli.commands.feature.feature_rename import feature_rename


@pytest.fixture
def cache(product_workspace, monkeypatch):
    monkeypatch.delenv("SPLENT_FORGE_USER", raising=False)
    monkeypatch.delenv("GITHUB_USER", raising=False)
    root = product_workspace / ".splent_cache" / "features" / "splent_io"
    old = root / "notepad"
    pkg = old / "src" / "splent_io" / "notepad"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from splent_io.notepad.routes import bp\n")
    (pkg / "routes.py").write_text("TEMPLATE = 'templates/notepad/index.html'\n")
    (old / "pyproject.toml").write_text(
        '[project]\nname = "notepad"\n[tool.setuptools]\n'
        'packages = ["splent_io.notepad"]\n'
    )
    return root


def _snapshot(root):
    out = {}
    for d, _, files in os.walk(root):
        for f in files:
            path = os.path.join(d, f)
            with open(path, "rb") as fh:
                out[os.path.relpath(path, root)] = fh.read()
    return out


def test_a_non_utf8_file_aborts_before_any_change(cache):
    old = cache / "notepad"
    (old / "src" / "splent_io" / "notepad" / "zz_legacy.js").write_bytes(
        b"var s = '\xe9t\xe9'; // splent_io.notepad\n"
    )
    before = _snapshot(old)

    result = CliRunner().invoke(feature_rename, ["notepad", "notes"])

    assert result.exit_code == 1
    assert "zz_legacy.js" in result.output
    assert not (cache / "notes").exists()
    assert _snapshot(old) == before


def test_a_failed_write_is_rolled_back_completely(cache, monkeypatch):
    old = cache / "notepad"
    before = _snapshot(old)
    real_ensure = rename_module._ensure_writable
    seen = []

    def fail_on_second(path):
        seen.append(path)
        if len(seen) == 2:
            raise OSError("disk full")
        real_ensure(path)

    monkeypatch.setattr(rename_module, "_ensure_writable", fail_on_second)

    result = CliRunner().invoke(feature_rename, ["notepad", "notes"])

    assert result.exit_code == 1
    assert "rolled back" in result.output
    assert not (cache / "notes").exists()
    assert (old / "src" / "splent_io" / "notepad").is_dir()
    assert not (old / "src" / "splent_io" / "notes").exists()
    assert _snapshot(old) == before


def test_a_successful_rename_rewrites_everything(cache):
    result = CliRunner().invoke(feature_rename, ["notepad", "notes"])

    assert result.exit_code == 0, result.output
    new = cache / "notes"
    assert not (cache / "notepad").exists()
    init = new / "src" / "splent_io" / "notes" / "__init__.py"
    assert init.read_text() == "from splent_io.notes.routes import bp\n"
    routes = new / "src" / "splent_io" / "notes" / "routes.py"
    assert "templates/notes/index.html" in routes.read_text()
    assert "splent_io.notes" in (new / "pyproject.toml").read_text()
