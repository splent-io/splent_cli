"""The deploy files product:build and product:deploy write belong to the user.

The CLI runs as root in its container, and the deploy bundle's .env,
.env.example and docker-compose.yml used to come out owned by root in the
user's product, where they could not be edited from the host.
"""

import subprocess
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from splent_cli.commands.product import product_build as build_module
from splent_cli.commands.product import product_deploy as deploy_module
from splent_cli.utils import io_utils


def _recording(monkeypatch, module):
    calls = []
    real = io_utils.atomic_write

    def record(path, content, **kwargs):
        calls.append((Path(path).name, kwargs.get("dir_owner")))
        return real(path, content, **kwargs)

    monkeypatch.setattr(module, "atomic_write", record)
    return calls


def test_build_writes_its_files_as_the_directory_owner(product_workspace, monkeypatch):
    calls = _recording(monkeypatch, build_module)
    docker_dir = product_workspace / "test_app" / "docker"
    (docker_dir / ".env.prod.example").write_text("A=1\n")
    result = CliRunner().invoke(build_module.product_build, ["--skip-preflight"])
    assert result.exit_code == 0, result.output
    assert (".env.example", True) in calls
    assert ("docker-compose.yml", True) in calls
    # pyproject.toml keeps the owner it has: it is edited, not regenerated.
    assert ("pyproject.toml", None) in calls


def test_deploy_writes_env_files_as_the_directory_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    docker_dir = tmp_path / "test_app" / "docker"
    docker_dir.mkdir(parents=True)
    (docker_dir.parent / "deploy").mkdir(exist_ok=True)
    (docker_dir.parent / "deploy" / ".env.example").write_text("FLASK_APP=app\n")
    (docker_dir / ".env").write_text("SPLENT_ENV=dev\n")
    (docker_dir.parent / "deploy" / "docker-compose.yml").write_text(
        'services:\n  web:\n    image: test\n    ports:\n      - "8080:5000"\n'
    )
    calls = _recording(monkeypatch, deploy_module)
    error = subprocess.CalledProcessError(1, ["docker", "compose", "up"])
    error.stderr, error.stdout = "stop here", ""
    with (
        patch.object(deploy_module, "require_docker"),
        patch(
            "splent_cli.commands.product.product_derive._extract_host_ports",
            return_value=[],
        ),
        patch(
            "splent_cli.commands.product.product_derive._containers_using_port",
            return_value=[],
        ),
        patch.object(deploy_module.subprocess, "run", side_effect=error),
    ):
        CliRunner().invoke(deploy_module.product_deploy, [])
    assert (".env", True) in calls
    assert (".env.base", True) in calls


def test_dir_owner_wins_over_a_root_owned_file(tmp_path, monkeypatch):
    """A file an earlier run left owned by root goes back to the user."""
    target = tmp_path / ".env.deploy"
    target.write_text("old")
    Stat = namedtuple("Stat", "st_mode st_uid st_gid")
    real_stat = Path.stat

    def fake_stat(self, *a, **k):
        st = real_stat(self, *a, **k)
        if self == target:
            return Stat(st.st_mode, 0, 0)
        if self == tmp_path:
            return Stat(st.st_mode, 4242, 4243)
        return st

    calls = []
    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
    monkeypatch.setattr(io_utils.os, "fchown", lambda fd, u, g: calls.append((u, g)))
    io_utils.atomic_write(target, "new", dir_owner=True)
    assert calls == [(4242, 4243)]


def test_without_dir_owner_the_existing_owner_is_kept(tmp_path, monkeypatch):
    target = tmp_path / "f"
    target.write_text("old")
    st = target.stat()
    calls = []
    monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
    monkeypatch.setattr(io_utils.os, "fchown", lambda fd, u, g: calls.append((u, g)))
    io_utils.atomic_write(target, "new")
    assert calls == [(st.st_uid, st.st_gid)]
