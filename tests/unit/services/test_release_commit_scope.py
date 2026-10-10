"""The release commit holds what the release changed, not what lay around.

The marketplace's first release ran `git add -A` and committed a derive log,
the staged UVL model and the contracts snapshot. The server then refused to
update over its own untracked copies of them.
"""

import subprocess

from splent_cli.services.release import commit_locally, untracked_files


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.org")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "pyproject.toml").write_text('version = "0.1.0"\n')
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def test_files_untracked_before_the_release_stay_out(tmp_path):
    repo = _repo(tmp_path)
    (repo / "derive.log").write_text("noise\n")
    left_alone = untracked_files(str(repo))
    (repo / "pyproject.toml").write_text('version = "0.2.0"\n')
    (repo / "dist_asset.js").write_text("built by the release\n")

    commit_locally(str(repo), "v0.2.0", subject="release x", leave_out=left_alone)

    committed = _git(repo, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(committed) == ["dist_asset.js", "pyproject.toml"]
    assert "derive.log" in untracked_files(str(repo))


def test_nothing_the_release_changed_means_no_commit(tmp_path):
    repo = _repo(tmp_path)
    (repo / "derive.log").write_text("noise\n")
    head = _git(repo, "rev-parse", "HEAD")
    commit_locally(str(repo), "v0.1.0", leave_out=untracked_files(str(repo)))
    assert _git(repo, "rev-parse", "HEAD") == head
