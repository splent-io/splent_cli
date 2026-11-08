"""Root's bytecode goes outside the working copies (see splent_cli/__init__.py)."""

import sys

import splent_cli


def _as(monkeypatch, tmp_path, euid, owner_is_root=False):
    monkeypatch.setattr(sys, "pycache_prefix", None)
    # Set first, so the variable the function sets goes again after the test.
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", "")
    monkeypatch.delenv("PYTHONPYCACHEPREFIX")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    if splent_cli._os.geteuid() == 0:
        # Run as root, tmp_path is root's too: give it the owner the
        # workspace has outside a container.
        splent_cli._os.chown(workspace, 1000, 1000)
    monkeypatch.setattr(splent_cli._os, "geteuid", lambda: euid)
    monkeypatch.setenv("WORKING_DIR", str(workspace))
    if owner_is_root:
        real_stat = splent_cli._os.stat

        class Root:
            st_uid = 0

        monkeypatch.setattr(
            splent_cli._os,
            "stat",
            lambda p, *a, **k: Root() if str(p) == str(workspace) else real_stat(p),
        )
    splent_cli._bytecode_away_from_the_working_copies()
    return sys.pycache_prefix


def test_root_writes_it_under_tmp(monkeypatch, tmp_path):
    assert _as(monkeypatch, tmp_path, 0) == "/tmp/splent-root-pycache"
    # What the CLI runs, pytest and the build, writes there too.
    assert splent_cli._os.environ["PYTHONPYCACHEPREFIX"] == "/tmp/splent-root-pycache"


def test_the_owner_keeps_it_where_python_puts_it(monkeypatch, tmp_path):
    assert _as(monkeypatch, tmp_path, 1000) is None


def test_a_workspace_root_owns_is_left_alone(monkeypatch, tmp_path):
    assert _as(monkeypatch, tmp_path, 0, owner_is_root=True) is None
