"""atomic_write can give a file a private mode (P11-23).

.env.deploy holds the production database passwords and the SECRET_KEY. It
used to come out with the umask's mode (0644), readable by every account on
a shared host. atomic_write now takes an optional mode: a new file gets it,
and with force_mode an existing file is tightened too. The owner rules
(dir_owner) are unchanged.
"""

import os
import stat

from splent_cli.utils import io_utils
from splent_cli.utils.io_utils import atomic_write, backup_file


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_new_file_gets_the_requested_mode(tmp_path):
    target = tmp_path / ".env.deploy"
    atomic_write(target, "A=1\n", mode=0o600)
    assert _mode(target) == 0o600
    assert target.read_text() == "A=1\n"


def test_existing_file_keeps_its_mode_unless_forced(tmp_path):
    target = tmp_path / "f"
    target.write_text("old")
    os.chmod(target, 0o640)
    atomic_write(target, "new", mode=0o600)
    assert _mode(target) == 0o640


def test_force_mode_tightens_an_existing_file(tmp_path):
    target = tmp_path / ".env.deploy"
    target.write_text("old")
    os.chmod(target, 0o644)
    atomic_write(target, "new", mode=0o600, force_mode=True, dir_owner=True)
    assert _mode(target) == 0o600
    assert target.read_text() == "new"


def test_mode_does_not_change_the_owner_rule(tmp_path, monkeypatch):
    """dir_owner still decides the owner when a mode is given."""
    target = tmp_path / ".env.deploy"
    target.write_text("old")
    calls = []
    monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
    monkeypatch.setattr(io_utils.os, "fchown", lambda fd, u, g: calls.append((u, g)))
    atomic_write(target, "new", mode=0o600, force_mode=True, dir_owner=True)
    st = tmp_path.stat()
    assert calls == [(st.st_uid, st.st_gid)]


def test_without_mode_a_new_file_still_follows_the_umask(tmp_path):
    target = tmp_path / "plain"
    atomic_write(target, "x")
    umask = os.umask(0)
    os.umask(umask)
    assert _mode(target) == 0o666 & ~umask


def test_backup_keeps_the_mode_of_the_file_it_backs_up(tmp_path):
    """A backup of a private file must not be more readable than the file."""
    target = tmp_path / ".env.deploy"
    target.write_text("SECRET=1\n")
    os.chmod(target, 0o600)
    bak = backup_file(target)
    assert _mode(bak) == 0o600


def test_backup_mode_caps_a_world_readable_source(tmp_path):
    target = tmp_path / ".env.deploy"
    target.write_text("SECRET=1\n")
    os.chmod(target, 0o644)
    bak = backup_file(target, mode=0o600)
    assert _mode(bak) == 0o600
    assert bak.read_text() == "SECRET=1\n"


def test_backup_mode_tightens_an_existing_world_readable_backup(tmp_path):
    target = tmp_path / ".env.deploy"
    target.write_text("SECRET=2\n")
    os.chmod(target, 0o600)
    old = tmp_path / ".env.deploy.bak"
    old.write_text("SECRET=1\n")
    os.chmod(old, 0o644)
    bak = backup_file(target, mode=0o600)
    assert _mode(bak) == 0o600
    assert bak.read_text() == "SECRET=2\n"


def test_backup_does_not_write_through_a_symlinked_backup(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    target = tmp_path / ".env.deploy"
    target.write_text("SECRET=1\n")
    os.symlink(outside, tmp_path / ".env.deploy.bak")
    bak = backup_file(target, mode=0o600)
    assert outside.read_text() == "keep me"
    assert not bak.is_symlink()
    assert bak.read_text() == "SECRET=1\n"


def test_tree_goes_to_the_owner_of_another_path(tmp_path, monkeypatch):
    """A tree root has just recreated is root's own, so its owner cannot be
    the reference: owner_of names the directory whose owner gets it."""
    from splent_cli.utils import io_utils

    parent = tmp_path / "docker"
    tree = parent / "features"
    (tree / "nginx").mkdir(parents=True)
    (tree / "nginx" / "a.conf").write_text("x")
    real_stat, real_lstat = os.stat, os.lstat

    def as_owner(st, uid):
        return os.stat_result(
            (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, uid, uid) + tuple(st)[6:10]
        )

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        os,
        "stat",
        lambda p, *a, **k: as_owner(real_stat(p, *a, **k), 1234)
        if os.fspath(p) == str(parent)
        else real_stat(p, *a, **k),
    )
    monkeypatch.setattr(
        os, "lstat", lambda p, *a, **k: as_owner(real_lstat(p, *a, **k), 0)
    )
    chowned = []
    monkeypatch.setattr(os, "lchown", lambda p, u, g: chowned.append((p, u, g)))

    io_utils.give_tree_to_its_owner(tree, owner_of=parent)

    paths = {os.fspath(p) for p, u, g in chowned if (u, g) == (1234, 1234)}
    assert paths == {
        str(tree),
        str(tree / "nginx"),
        str(tree / "nginx" / "a.conf"),
    }
