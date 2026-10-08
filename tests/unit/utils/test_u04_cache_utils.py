"""Regression tests for the cache permission helpers and rmtree_force.

make_feature_readonly / make_feature_writable must never follow a symlink
out of the feature tree, must keep exec bits, and rmtree_force must remove
a symlink itself without touching its target.
"""

import os
import stat

import pytest

from splent_cli.utils.cache_utils import (
    make_feature_readonly,
    make_feature_writable,
    rmtree_force,
)


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def outside(tmp_path):
    """A directory outside the feature tree holding a 0600 secret file."""
    out = tmp_path / "outside"
    out.mkdir()
    os.chmod(out, 0o750)
    secret = out / "secret.env"
    secret.write_text("TOKEN=1")
    os.chmod(secret, 0o600)
    return out


@pytest.fixture
def feature(tmp_path, outside):
    """A feature tree with file and dir symlinks pointing outside it."""
    feat = tmp_path / "cache" / "splent_feature_x@v1.0.0"
    src = feat / "src"
    src.mkdir(parents=True)
    (src / "module.py").write_text("x = 1")
    (src / "link.env").symlink_to(outside / "secret.env")
    (src / "linkdir").symlink_to(outside)
    (src / "dangling").symlink_to(outside / "missing")
    return feat


class TestPermissionHelpersDoNotFollowSymlinks:
    def test_readonly_leaves_symlink_targets_alone(self, feature, outside):
        make_feature_readonly(str(feature))
        assert _mode(outside / "secret.env") == 0o600
        assert _mode(outside) == 0o750
        # The real file inside the tree is still locked.
        assert not _mode(feature / "src" / "module.py") & 0o222

    def test_writable_leaves_symlink_targets_alone(self, feature, outside):
        os.chmod(outside / "secret.env", 0o400)
        make_feature_writable(str(feature))
        assert _mode(outside / "secret.env") == 0o400
        assert _mode(outside) == 0o750

    def test_top_level_symlink_is_not_followed(self, tmp_path, outside):
        link = tmp_path / "splent_feature_link"
        link.symlink_to(outside)
        make_feature_readonly(str(link))
        make_feature_writable(str(link))
        assert _mode(outside / "secret.env") == 0o600
        assert _mode(outside) == 0o750


class TestExecBitsSurvive:
    def test_exec_bit_kept_through_lock_and_unlock(self, tmp_path):
        feat = tmp_path / "feat"
        feat.mkdir()
        script = feat / "entrypoint.sh"
        script.write_text("#!/bin/sh\n")
        os.chmod(script, 0o755)
        plain = feat / "module.py"
        plain.write_text("x = 1")
        os.chmod(plain, 0o644)

        make_feature_readonly(str(feat))
        assert _mode(script) == 0o555
        assert _mode(plain) == 0o444

        make_feature_writable(str(feat))
        assert _mode(script) == 0o755
        assert _mode(plain) == 0o644

    def test_writable_keeps_directory_group_bits(self, tmp_path):
        feat = tmp_path / "feat"
        sub = feat / "sub"
        sub.mkdir(parents=True)
        os.chmod(sub, 0o555)
        make_feature_writable(str(feat))
        assert _mode(sub) == 0o755


class TestRmtreeForce:
    def test_symlink_is_unlinked_and_target_untouched(self, tmp_path, outside):
        link = tmp_path / "splent_feature_link"
        link.symlink_to(outside)
        rmtree_force(link)
        assert not os.path.lexists(link)
        assert (outside / "secret.env").exists()
        assert _mode(outside / "secret.env") == 0o600
        assert _mode(outside) == 0o750

    def test_dangling_symlink_is_unlinked(self, tmp_path):
        link = tmp_path / "dangling"
        link.symlink_to(tmp_path / "missing")
        rmtree_force(link)
        assert not os.path.lexists(link)

    def test_readonly_tree_is_removed(self, tmp_path):
        feat = tmp_path / "feat"
        sub = feat / "sub"
        sub.mkdir(parents=True)
        (sub / "a.py").write_text("x")
        os.chmod(sub / "a.py", 0o444)
        os.chmod(sub, 0o555)
        os.chmod(feat, 0o555)
        rmtree_force(feat)
        assert not feat.exists()

    def test_tree_with_inner_symlinks_removed_targets_untouched(self, feature, outside):
        make_feature_readonly(str(feature))
        rmtree_force(feature)
        assert not feature.exists()
        assert (outside / "secret.env").exists()
        assert _mode(outside / "secret.env") == 0o600
        assert _mode(outside) == 0o750

    def test_missing_path_is_noop(self, tmp_path):
        rmtree_force(tmp_path / "missing")  # must not raise
