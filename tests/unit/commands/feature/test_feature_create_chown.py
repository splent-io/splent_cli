"""feature:create gives the new feature to whoever owns the workspace.

Root runs it in the CLI's container, and the developer edits the feature
from the host. It used to go to uid 1000 whatever the workspace's owner was,
so on a host whose user is not 1000 the developer could not edit it, and git
refused the repository as "dubious ownership".
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_create import make_feature
from splent_cli.utils import io_utils

NAME = "splent_feature_notes"


@pytest.fixture
def chowns(product_workspace, monkeypatch):
    """Run as root over a workspace owned by ``owner``; record every lchown."""
    calls = {}
    real_stat = os.stat

    def run(owner, euid=0):
        def stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if os.fspath(path) == str(product_workspace):
                fields = list(st)
                fields[4], fields[5] = owner
                return os.stat_result(fields)
            return st

        monkeypatch.chdir(product_workspace)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(io_utils.os, "geteuid", lambda: euid)
            mp.setattr(io_utils.os, "stat", stat)
            mp.setattr(
                io_utils.os, "lchown", lambda p, u, g: calls.__setitem__(p, (u, g))
            )
            result = CliRunner().invoke(make_feature, [f"splent-io/{NAME}"])
        assert result.exit_code == 0, result.output
        return product_workspace / NAME, calls

    return run


def _tree(root):
    paths = {str(root)}
    for dirpath, dirnames, filenames in os.walk(root):
        paths.update(os.path.join(dirpath, n) for n in dirnames + filenames)
    return paths


def test_root_gives_the_whole_feature_to_the_workspace_owner(chowns):
    feature, calls = chowns(owner=(1234, 1235))
    assert (feature / ".git").is_dir()
    assert set(calls) == _tree(feature)
    assert set(calls.values()) == {(1234, 1235)}


def test_a_plain_user_changes_no_owner(chowns):
    _, calls = chowns(owner=(1234, 1235), euid=1234)
    assert calls == {}


def test_a_workspace_root_owns_leaves_the_feature_to_root(chowns):
    _, calls = chowns(owner=(0, 0))
    assert calls == {}
