"""A copy is whole or is not there, and a restore loses nothing on the way."""

import tarfile

import click
import pytest

from splent_cli.utils import backups

ABOUT = {"product": "app", "instance": "2026"}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    """A storage, and a database that is a word: ``loaded`` is what it got."""
    root = tmp_path / "storage"
    (root / "files" / "1").mkdir(parents=True)
    (root / "files" / "1" / "a.pdf").write_text("one")
    (root / "instances" / "2025").mkdir(parents=True)
    (root / "instances" / "2025" / "b.pdf").write_text("of another")
    monkeypatch.setattr(
        backups, "dump_database", lambda uri, path: path.write_text(uri)
    )
    return root


@pytest.fixture
def loaded(monkeypatch):
    got = []
    monkeypatch.setattr(
        backups, "load_database", lambda uri, path: got.append(path.read_text())
    )
    return got


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "copies"
    path.mkdir()
    return path


def test_it_has_the_database_and_the_files_and_not_those_of_others(storage, folder):
    path = backups.write(folder, "app_2026", "db", storage, ABOUT)
    with tarfile.open(path) as tar:
        assert tar.getnames() == [
            "manifest.json",
            "database.sql",
            "storage/files/1/a.pdf",
        ]
    assert backups.check(path)["instance"] == "2026"
    assert backups.about(path)["product"] == "app"
    assert list(folder.iterdir()) == [path]


def test_one_that_fails_leaves_nothing(storage, folder, monkeypatch):
    def cut(uri, path):
        path.write_text("half")
        raise click.ClickException("cut short")

    monkeypatch.setattr(backups, "dump_database", cut)
    with pytest.raises(click.ClickException):
        backups.write(folder, "app_2026", "db", storage, ABOUT)
    assert list(folder.iterdir()) == []


def test_a_damaged_one_is_said(storage, folder):
    path = backups.write(folder, "app_2026", "db", storage, ABOUT)
    path.write_bytes(path.read_bytes()[:-20])
    with pytest.raises(click.ClickException, match="cannot be read"):
        backups.check(path)


def test_only_the_old_ones_of_that_name_are_deleted(folder):
    names = [f"app_2026_2027010{day}_030000.tar.gz" for day in (1, 2, 3)]
    others = ["app_2027_20270101_030000.tar.gz", "app_2026_notes.tar.gz", "x"]
    for name in names + others:
        (folder / name).touch()
    assert backups.prune(folder, "app_2026", 0) == []
    assert [one.name for one in backups.prune(folder, "app_2026", 2)] == names[:1]
    assert {one.name for one in folder.iterdir()} == {*names[1:], *others}


def test_a_restore_takes_the_place_of_what_there_was(storage, folder, loaded):
    path = backups.write(folder, "app_2026", "db", storage, ABOUT)
    (storage / "files" / "1" / "a.pdf").write_text("changed")
    (storage / "files" / "late.pdf").write_text("late")
    backups.restore(path, "db", storage)
    assert loaded == ["db"]
    assert (storage / "files" / "1" / "a.pdf").read_text() == "one"
    assert not (storage / "files" / "late.pdf").exists()
    assert (storage / "instances" / "2025" / "b.pdf").exists()
    assert {one.name for one in storage.iterdir()} == {"files", "instances"}


def test_a_restore_that_fails_keeps_the_files(storage, folder, monkeypatch):
    path = backups.write(folder, "app_2026", "db", storage, ABOUT)
    (storage / "files" / "1" / "a.pdf").write_text("changed")
    monkeypatch.setattr(backups, "load_database", lambda uri, path: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        backups.restore(path, "db", storage)
    assert (storage / "files" / "1" / "a.pdf").read_text() == "changed"
    assert {one.name for one in storage.iterdir()} == {"files", "instances"}


def test_the_files_of_one_that_did_not_finish_are_not_lost(storage, folder, loaded):
    path = backups.write(folder, "app_2026", "db", storage, ABOUT)
    (storage / backups.BEFORE).mkdir()
    with pytest.raises(click.ClickException, match="did not finish"):
        backups.restore(path, "db", storage)
    assert loaded == []
