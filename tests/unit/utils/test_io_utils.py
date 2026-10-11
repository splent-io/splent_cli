"""
Tests for splent_cli.utils.io_utils — safe filesystem helpers.

Covers the hardened behaviors:
  * load_toml / load_json raise a clean ClickException naming the file on
    missing / malformed input, and return a dict on valid input.
  * atomic_write writes content, leaves no temp file behind on success, and on
    a mid-write failure (os.replace raising) preserves the original file and
    removes the temp file.
  * backup_file returns None when the source is absent and produces a
    byte-identical ``.bak`` copy when present.

No docker / git / network / db: pure filesystem against pytest tmp_path.
"""

import os
import stat

import click
import pytest

from splent_cli.utils import io_utils
from splent_cli.utils.io_utils import (
    atomic_write,
    backup_file,
    load_json,
    load_toml,
)


# --------------------------------------------------------------------------- #
# load_toml
# --------------------------------------------------------------------------- #
class TestLoadToml:
    def test_missing_file_raises_clickexception_naming_file(self, tmp_path):
        missing = tmp_path / "pyproject.toml"
        with pytest.raises(click.ClickException) as exc:
            load_toml(missing)
        assert str(missing) in exc.value.message
        assert "Traceback" not in exc.value.message

    def test_invalid_toml_raises_clickexception_naming_file(self, tmp_path):
        bad = tmp_path / "bad.toml"
        bad.write_text("this is = not valid = toml ][", encoding="utf-8")
        with pytest.raises(click.ClickException) as exc:
            load_toml(bad)
        assert str(bad) in exc.value.message
        assert "not valid TOML" in exc.value.message

    def test_valid_toml_returns_dict(self, tmp_path):
        good = tmp_path / "ok.toml"
        good.write_text('[tool]\nname = "splent"\nport = 8080\n', encoding="utf-8")
        result = load_toml(good)
        assert isinstance(result, dict)
        assert result["tool"]["name"] == "splent"
        assert result["tool"]["port"] == 8080

    def test_what_label_used_in_error(self, tmp_path):
        missing = tmp_path / "pyproject.toml"
        with pytest.raises(click.ClickException) as exc:
            load_toml(missing, what="pyproject")
        assert "pyproject" in exc.value.message


# --------------------------------------------------------------------------- #
# load_json
# --------------------------------------------------------------------------- #
class TestLoadJson:
    def test_missing_file_raises_clickexception_naming_file(self, tmp_path):
        missing = tmp_path / "config.json"
        with pytest.raises(click.ClickException) as exc:
            load_json(missing)
        assert str(missing) in exc.value.message

    def test_invalid_json_raises_clickexception_naming_file(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{ not: valid json, }", encoding="utf-8")
        with pytest.raises(click.ClickException) as exc:
            load_json(bad)
        assert str(bad) in exc.value.message
        assert "not valid JSON" in exc.value.message

    def test_valid_json_returns_dict(self, tmp_path):
        good = tmp_path / "ok.json"
        good.write_text('{"name": "splent", "count": 3}', encoding="utf-8")
        result = load_json(good)
        assert isinstance(result, dict)
        assert result == {"name": "splent", "count": 3}


# --------------------------------------------------------------------------- #
# atomic_write
# --------------------------------------------------------------------------- #
class TestAtomicWrite:
    def test_writes_content(self, tmp_path):
        target = tmp_path / "out.txt"
        atomic_write(target, "hello world")
        assert target.read_text(encoding="utf-8") == "hello world"

    def test_creates_parent_dirs(self, tmp_path):
        target = tmp_path / "nested" / "deep" / "out.txt"
        atomic_write(target, "content")
        assert target.read_text(encoding="utf-8") == "content"

    def test_no_temp_file_left_on_success(self, tmp_path):
        target = tmp_path / "out.txt"
        atomic_write(target, "data")
        leftovers = [p.name for p in tmp_path.iterdir() if p.name != "out.txt"]
        assert leftovers == []

    def test_keeps_the_mode_of_the_file_it_replaces(self, tmp_path):
        # mkstemp makes 0600 files; renaming one over pyproject.toml left the
        # user's product file unreadable from the host.
        target = tmp_path / "pyproject.toml"
        target.write_text("old", encoding="utf-8")
        target.chmod(0o664)
        atomic_write(target, "new")
        assert stat.S_IMODE(target.stat().st_mode) == 0o664

    def test_new_file_follows_the_umask_not_0600(self, tmp_path):
        old = os.umask(0o022)
        try:
            atomic_write(tmp_path / "fresh.toml", "x")
        finally:
            os.umask(old)
        assert stat.S_IMODE((tmp_path / "fresh.toml").stat().st_mode) == 0o644

    def test_as_root_keeps_the_owner_of_the_file_it_replaces(
        self, tmp_path, monkeypatch
    ):
        target = tmp_path / "pyproject.toml"
        target.write_text("old", encoding="utf-8")
        st = target.stat()
        calls = []
        monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            io_utils.os, "fchown", lambda fd, uid, gid: calls.append((uid, gid))
        )
        atomic_write(target, "new")
        assert calls == [(st.st_uid, st.st_gid)]

    def test_not_root_does_not_chown(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(io_utils.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(io_utils.os, "fchown", lambda *a: calls.append(a))
        atomic_write(tmp_path / "f.txt", "new")
        assert calls == []

    def test_overwrites_existing_atomically(self, tmp_path):
        target = tmp_path / "out.txt"
        target.write_text("old", encoding="utf-8")
        atomic_write(target, "new")
        assert target.read_text(encoding="utf-8") == "new"
        leftovers = [p.name for p in tmp_path.iterdir() if p.name != "out.txt"]
        assert leftovers == []

    def test_failure_mid_write_preserves_original(self, tmp_path, monkeypatch):
        target = tmp_path / "out.txt"
        target.write_text("ORIGINAL", encoding="utf-8")

        def boom(src, dst):
            raise OSError("simulated replace failure")

        monkeypatch.setattr(io_utils.os, "replace", boom)

        with pytest.raises(OSError):
            atomic_write(target, "NEWCONTENT")

        # Original file untouched.
        assert target.read_text(encoding="utf-8") == "ORIGINAL"

    def test_failure_mid_write_leaves_no_temp_file(self, tmp_path, monkeypatch):
        target = tmp_path / "out.txt"
        target.write_text("ORIGINAL", encoding="utf-8")

        def boom(src, dst):
            raise OSError("simulated replace failure")

        monkeypatch.setattr(io_utils.os, "replace", boom)

        with pytest.raises(OSError):
            atomic_write(target, "NEWCONTENT")

        leftovers = [p.name for p in tmp_path.iterdir() if p.name != "out.txt"]
        assert leftovers == []


# --------------------------------------------------------------------------- #
# backup_file
# --------------------------------------------------------------------------- #
class TestBackupFile:
    def test_returns_none_when_source_absent(self, tmp_path):
        missing = tmp_path / "nope.env"
        assert backup_file(missing) is None
        assert not (tmp_path / "nope.env.bak").exists()

    def test_creates_byte_identical_backup(self, tmp_path):
        src = tmp_path / ".env"
        payload = b"TOKEN=secret\nbinary\x00\xff\n"
        src.write_bytes(payload)
        bak = backup_file(src)
        assert bak == tmp_path / ".env.bak"
        assert bak.read_bytes() == payload

    def test_custom_suffix(self, tmp_path):
        src = tmp_path / "pyproject.toml"
        src.write_text("data", encoding="utf-8")
        bak = backup_file(src, suffix=".orig")
        assert bak == tmp_path / "pyproject.toml.orig"
        assert bak.read_text(encoding="utf-8") == "data"


class TestGiveTreeToItsOwner:
    def test_as_root_hands_foreign_entries_to_the_root_dirs_owner(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "templates" / "hooks").mkdir(parents=True)
        (tmp_path / "templates" / "hooks" / "a.html").write_text("x")
        calls = []

        # The root directory is the user's, whoever runs the tests. Run as
        # root (the CLI container, the release gate) tmp_path is root's, and
        # the function rightly does nothing with a tree root already owns.
        real_stat = os.stat
        user = (1000, 1000)

        def users_root_dir(p, *a, **kw):
            r = real_stat(p, *a, **kw)
            if os.path.abspath(p) != str(tmp_path):
                return r
            return os.stat_result(
                (r.st_mode, r.st_ino, r.st_dev, r.st_nlink, *user)
                + (r.st_size, r.st_atime, r.st_mtime, r.st_ctime)
            )

        real_lstat = os.lstat

        def root_owned(p, *a, **kw):
            # Everything looks root's, as the CLI container leaves it.
            r = real_lstat(p, *a, **kw)
            return os.stat_result(
                (r.st_mode, r.st_ino, r.st_dev, r.st_nlink, 0, r.st_gid)
                + (r.st_size, r.st_atime, r.st_mtime, r.st_ctime)
            )

        monkeypatch.setattr(io_utils.os, "stat", users_root_dir)
        monkeypatch.setattr(io_utils.os, "lstat", root_owned)
        monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            io_utils.os, "lchown", lambda p, u, g: calls.append((p, u, g))
        )
        io_utils.give_tree_to_its_owner(tmp_path)
        changed = {os.path.relpath(p, tmp_path) for p, _, _ in calls}
        assert changed == {
            "templates",
            os.path.join("templates", "hooks"),
            os.path.join("templates", "hooks", "a.html"),
        }
        assert all((u, g) == user for _, u, g in calls)

    def test_does_nothing_when_not_root(self, tmp_path, monkeypatch):
        (tmp_path / "f").write_text("x")
        calls = []
        monkeypatch.setattr(io_utils.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(io_utils.os, "lchown", lambda *a: calls.append(a))
        io_utils.give_tree_to_its_owner(tmp_path)
        assert calls == []


class TestBackupFileOwner:
    def test_backup_gets_the_owner_of_the_file_it_backs_up(self, tmp_path, monkeypatch):
        target = tmp_path / "model.uvl"
        target.write_text("x")
        st = target.stat()
        calls = []
        monkeypatch.setattr(io_utils.os, "geteuid", lambda: 0)
        monkeypatch.setattr(io_utils.os, "chown", lambda p, u, g: calls.append((u, g)))
        bak = io_utils.backup_file(target)
        assert bak.read_text() == "x"
        assert calls == [(st.st_uid, st.st_gid)]
