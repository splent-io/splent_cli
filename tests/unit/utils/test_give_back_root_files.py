"""A release gives back what root left in the package before it builds.

A root exec in a container left __pycache__, .pytest_cache and egg-info in
the working copies, and the release, run as their owner, stopped at "Cannot
update time stamp of directory ... egg-info". The workspace's .release.sh
chowned them before every release.
"""

import os
import subprocess

from splent_cli.services import release
from splent_cli.utils import io_utils


def _package(tmp_path):
    if os.geteuid() == 0:
        # Run as root, tmp_path is root's too, and a tree root owns is left
        # alone: give it the owner a workspace has outside a container.
        os.chown(tmp_path, 1000, 1000)
    package = tmp_path / "splent_feature_demo"
    (package / "src" / "demo.egg-info").mkdir(parents=True)
    (package / "src" / "demo.egg-info" / "PKG-INFO").write_text("x")
    return package


def test_nothing_of_roots_means_nothing_to_do(tmp_path, monkeypatch):
    package = _package(tmp_path)
    monkeypatch.setattr(io_utils, "root_owned", lambda root: [])
    assert io_utils.give_back_what_root_left(package) == (0, True)


def test_the_cli_container_asks_itself_as_root(tmp_path, monkeypatch):
    package = _package(tmp_path)
    left = [str(package / "src" / "demo.egg-info")]
    monkeypatch.setattr(io_utils, "root_owned", lambda root: list(left))
    monkeypatch.setattr(io_utils.os, "geteuid", lambda: 1000)
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    import socket

    monkeypatch.setattr(socket, "gethostname", lambda: "6fd9e7d4020b")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        left.clear()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert io_utils.give_back_what_root_left(package) == (1, True)
    owner = package.parent.stat()
    assert calls == [
        [
            "docker",
            "exec",
            "-u",
            "root",
            "6fd9e7d4020b",
            "find",
            "-H",
            str(package),
            "-user",
            "0",
            "-exec",
            "chown",
            "-h",
            f"{owner.st_uid}:{owner.st_gid}",
            "{}",
            "+",
        ]
    ]


def test_root_gives_them_back_itself(tmp_path, monkeypatch):
    package = _package(tmp_path)
    left = [str(package / "src" / "demo.egg-info")]
    monkeypatch.setattr(io_utils, "root_owned", lambda root: left)
    monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
    chowned = []
    monkeypatch.setattr(
        io_utils.os, "lchown", lambda path, uid, gid: chowned.append(path)
    )
    assert io_utils.give_back_what_root_left(package) == (1, True)
    assert chowned == left


def test_outside_a_container_it_says_how(tmp_path, monkeypatch, capsys):
    package = _package(tmp_path)
    monkeypatch.setattr(io_utils, "root_owned", lambda root: ["x", "y"])
    monkeypatch.setattr(io_utils.os, "geteuid", lambda: 1000)
    monkeypatch.delenv("SPLENT_CONTAINER", raising=False)

    release.give_back_root_files(str(package))

    out = capsys.readouterr().out
    assert "2 file(s)" in out
    assert f"docker exec -u root splent_cli_container find {package}" in out


def test_the_release_gives_them_back_before_the_version_bump(monkeypatch):
    """Right before the first change, so the build that follows can write."""
    import inspect

    source = inspect.getsource(release.run_release_pipeline)
    assert source.index("give_back_root_files(path)") < source.index(
        "update_version(pyproject, normalized)"
    )
