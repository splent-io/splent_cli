"""P03-13: credentials.save only tightens directories it owns.

The 0700 mode and the '*' .gitignore are for the default .splent store or a
directory the call itself created, never for a SPLENT_CREDENTIALS override
pointing into a directory that already existed (/tmp, a repo root).
"""

import os
import stat

import pytest

from splent_cli.services import credentials

PROD = "https://marketplace.splent.io"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(credentials.TOKEN_ENV, raising=False)
    monkeypatch.delenv(credentials.CREDENTIALS_ENV, raising=False)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_save_does_not_chmod_existing_override_parent(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    monkeypatch.setenv(credentials.CREDENTIALS_ENV, str(shared / "creds.json"))

    credentials.save(PROD, token="tok")

    assert _mode(shared) == 0o755
    assert not (shared / ".gitignore").exists()
    assert _mode(shared / "creds.json") == 0o600


def test_relative_override_resolves_and_leaves_cwd_alone(tmp_path, monkeypatch):
    repo = tmp_path / "cwdrepo"
    repo.mkdir()
    repo.chmod(0o755)
    monkeypatch.chdir(repo)
    monkeypatch.setenv(credentials.CREDENTIALS_ENV, "creds.json")

    assert credentials.store_path() == repo / "creds.json"
    assert credentials.store_path().is_absolute()

    path = credentials.save(PROD, token="tok")

    assert path == repo / "creds.json"
    assert _mode(repo) == 0o755
    assert not (repo / ".gitignore").exists()
    assert _mode(path) == 0o600


def test_override_into_new_directory_is_tightened(tmp_path, monkeypatch):
    target = tmp_path / "fresh" / "creds.json"
    monkeypatch.setenv(credentials.CREDENTIALS_ENV, str(target))

    credentials.save(PROD, token="tok")

    assert _mode(target.parent) == 0o700
    assert (target.parent / ".gitignore").read_text() == "*\n"


def test_default_store_dir_is_tightened_even_if_it_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    store_dir = tmp_path / ".splent"
    store_dir.mkdir()
    store_dir.chmod(0o755)

    credentials.save(PROD, token="tok")

    assert _mode(store_dir) == 0o700
    assert (store_dir / ".gitignore").read_text() == "*\n"
    assert _mode(store_dir / "credentials.json") == 0o600


def test_existing_override_file_mode_is_still_0600(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    target = shared / "creds.json"
    target.write_text("")
    os.chmod(target, 0o644)
    monkeypatch.setenv(credentials.CREDENTIALS_ENV, str(target))

    credentials.save(PROD, token="tok")

    assert _mode(target) == 0o600
