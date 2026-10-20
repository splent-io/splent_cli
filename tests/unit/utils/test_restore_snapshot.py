"""A cached release is put back to its tag when it drifted.

nginx 1.2.0's entrypoint script lost its exec bit in the cache and nginx
restarted in a loop, while product:resolve kept reporting the release as
cached and fine.
"""

import os
import stat
import subprocess

from splent_cli.utils.cache_utils import restore_snapshot


def _git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _snapshot(tmp_path):
    path = tmp_path / "splent_feature_nginx@v1.2.0"
    (path / "docker").mkdir(parents=True)
    script = path / "docker" / "15-trusted-proxies.sh"
    script.write_text("#!/bin/sh\necho ok\n")
    script.chmod(0o755)
    (path / "README.md").write_text("nginx\n")
    _git(path, "init", "-q")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "v1.2.0")
    return path, script


def test_a_lost_exec_bit_is_restored_read_only(tmp_path):
    path, script = _snapshot(tmp_path)
    script.chmod(0o644)

    assert restore_snapshot(str(path)) == ["docker/15-trusted-proxies.sh"]

    mode = stat.S_IMODE(os.stat(script).st_mode)
    assert mode & stat.S_IXUSR
    assert not mode & stat.S_IWUSR


def test_edited_content_is_restored(tmp_path):
    path, _ = _snapshot(tmp_path)
    (path / "README.md").write_text("changed\n")

    restore_snapshot(str(path))

    assert (path / "README.md").read_text() == "nginx\n"


def test_a_generated_env_is_left_alone(tmp_path):
    path, _ = _snapshot(tmp_path)
    env = path / "docker" / ".env"
    env.write_text("PORT=8080\n")

    assert restore_snapshot(str(path)) == []
    assert env.read_text() == "PORT=8080\n"
    assert os.stat(env).st_mode & stat.S_IWUSR


def test_a_clean_snapshot_is_untouched(tmp_path):
    path, _ = _snapshot(tmp_path)

    assert restore_snapshot(str(path)) == []


def test_a_folder_without_git_is_untouched(tmp_path):
    assert restore_snapshot(str(tmp_path)) == []
