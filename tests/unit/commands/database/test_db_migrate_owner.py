"""A migration db:migrate generates belongs to whoever owns its directory.

The CLI runs as root in its container; left as root:root, the blank migration
Tutorial 6 asks the reader to edit could not be saved from the host.
"""

import os

from splent_cli.commands.database import db_migrate as mod


def test_chowns_to_the_directory_owner_when_root(tmp_path, monkeypatch):
    versions = tmp_path / "versions"
    versions.mkdir()
    f = versions / "abc_add_tags.py"
    f.write_text("x")
    calls = []
    monkeypatch.setattr(mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(mod.os, "chown", lambda p, u, g: calls.append((p, u, g)))
    mod._hand_to_directory_owner(str(f))
    st = os.stat(versions)
    assert calls == [(str(f), st.st_uid, st.st_gid)]


def test_leaves_ownership_alone_when_not_root(tmp_path, monkeypatch):
    f = tmp_path / "m.py"
    f.write_text("x")
    calls = []
    monkeypatch.setattr(mod.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(mod.os, "chown", lambda *a: calls.append(a))
    mod._hand_to_directory_owner(str(f))
    assert calls == []
