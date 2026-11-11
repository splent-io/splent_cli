"""feature:rename renames an editable feature at the workspace root.

It used to look for the feature in .splent_cache, where an editable feature
never is, so it always answered 'not found'. It also refused any feature with
a .git, and feature:create makes one by default. These tests scaffold a real
feature and rename it.
"""

import os
import re
import subprocess

import pytest
from click.testing import CliRunner

import splent_cli.commands.feature.feature_rename as rename_module
from splent_cli.commands.feature.feature_create import make_feature
from splent_cli.commands.feature.feature_rename import feature_rename, make_renamer

OLD, NEW = "splent_feature_notepad", "splent_feature_notes"


@pytest.fixture
def feature(product_workspace, monkeypatch):
    monkeypatch.chdir(product_workspace)
    result = CliRunner().invoke(make_feature, [f"splent-io/{OLD}", "--no-git"])
    assert result.exit_code == 0, result.output
    path = product_workspace / OLD
    assert path.is_dir()
    return path


def _snapshot(root):
    out = {}
    for d, _, files in os.walk(root):
        for f in files:
            path = os.path.join(d, f)
            with open(path, "rb") as fh:
                out[os.path.relpath(path, root)] = fh.read()
    return out


def _texts(root):
    for rel, raw in _snapshot(root).items():
        if b"\0" not in raw:
            yield rel, raw.decode("utf-8")


def _link(product_workspace):
    links = product_workspace / "test_app" / "features" / "splent_io"
    links.mkdir(parents=True)
    os.symlink(os.path.relpath(product_workspace / OLD, links), links / OLD)
    pyproject = product_workspace / "test_app" / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        f'[tool.splent]\nfeatures = [\n    "splent-io/{OLD}",  # mine\n]\n'
    )
    return links, pyproject


def test_a_scaffolded_feature_is_renamed_everywhere(feature, product_workspace):
    links, pyproject = _link(product_workspace)

    result = CliRunner().invoke(feature_rename, ["notepad", "notes"])

    assert result.exit_code == 0, result.output
    new = product_workspace / NEW
    assert not feature.exists()
    assert (new / "src" / "splent_io" / NEW / "__init__.py").is_file()
    assert (new / "src" / "splent_io" / NEW / "templates" / "notes").is_dir()
    for rel, text in _texts(new):
        assert not re.search("notepad", rel, re.I), rel
        assert not re.search("notepad", text, re.I), f"{rel}:\n{text}"
    code = "\n".join(text for _, text in _texts(new))
    for spelling in (
        f"splent_io.{NEW}",
        "notes_bp",
        "NotesService",
        "SplentFeatureNotes",
    ):
        assert spelling in code, spelling

    assert not os.path.lexists(links / OLD)
    assert os.path.realpath(links / NEW) == os.path.realpath(new)
    text = pyproject.read_text()
    assert f'"splent-io/{NEW}",  # mine' in text


def test_a_local_repository_is_fine_one_with_a_remote_is_not(feature):
    subprocess.run(["git", "init", "-q", str(feature)], check=True)
    result = CliRunner().invoke(feature_rename, [OLD, NEW])
    assert result.exit_code == 0, result.output

    new = feature.parent / NEW
    subprocess.run(
        ["git", "-C", str(new), "remote", "add", "origin", "https://example.org/x.git"],
        check=True,
    )
    result = CliRunner().invoke(feature_rename, [NEW, "splent_feature_memo"])
    assert result.exit_code == 1
    assert "remote" in result.output
    assert new.is_dir()


def test_names_inside_longer_words_stay():
    rename = make_renamer(OLD, NEW)
    text = (
        f"import {OLD}\nrequires = ['splent_feature_notepad_admin']\n"
        "notepad_bp = 1\nclass NotepadService: ...\nNOTEPAD_PATH = 'x'\n"
        "mynotepad = 2\n"
    )
    assert rename(text) == (
        f"import {NEW}\nrequires = ['splent_feature_notepad_admin']\n"
        "notes_bp = 1\nclass NotesService: ...\nNOTES_PATH = 'x'\n"
        "mynotepad = 2\n"
    )


def test_a_non_utf8_file_aborts_before_any_change(feature):
    (feature / "src" / "splent_io" / OLD / "zz_legacy.js").write_bytes(
        b"var s = '\xe9t\xe9'; // notepad\n"
    )
    before = _snapshot(feature)

    result = CliRunner().invoke(feature_rename, [OLD, NEW])

    assert result.exit_code == 1
    assert "zz_legacy.js" in result.output
    assert not (feature.parent / NEW).exists()
    assert _snapshot(feature) == before


def test_a_failed_write_is_rolled_back_completely(feature, monkeypatch):
    before = _snapshot(feature)
    real_ensure = rename_module._ensure_writable
    seen = []

    def fail_on_third(path):
        seen.append(path)
        if len(seen) == 3:
            raise OSError("disk full")
        real_ensure(path)

    monkeypatch.setattr(rename_module, "_ensure_writable", fail_on_third)

    result = CliRunner().invoke(feature_rename, [OLD, NEW])

    assert result.exit_code == 1
    assert "Nothing was changed" in result.output
    assert not (feature.parent / NEW).exists()
    assert _snapshot(feature) == before


def test_a_failed_move_is_rolled_back_completely(feature, monkeypatch):
    before = _snapshot(feature)
    real_rename = os.rename

    def fail_on_root(src, dst):
        if os.path.basename(dst) == NEW and os.path.dirname(dst) == str(feature.parent):
            raise OSError("busy")
        real_rename(src, dst)

    monkeypatch.setattr(rename_module.os, "rename", fail_on_root)

    result = CliRunner().invoke(feature_rename, [OLD, NEW])

    assert result.exit_code == 1
    assert _snapshot(feature) == before


@pytest.mark.parametrize(
    "args, message",
    [
        (["splent_feature_missing", NEW], "No editable feature"),
        ([OLD, "Bad-Name"], "not a valid feature name"),
        ([f"{OLD}@v1.0.0", NEW], "versioned"),
        ([OLD, OLD], "same"),
    ],
)
def test_refusals_change_nothing(feature, args, message):
    before = _snapshot(feature)
    result = CliRunner().invoke(feature_rename, args)
    assert result.exit_code == 1
    assert message in result.output
    assert _snapshot(feature) == before


def test_an_existing_target_is_refused(feature):
    (feature.parent / NEW).mkdir()
    result = CliRunner().invoke(feature_rename, [OLD, NEW])
    assert result.exit_code == 1
    assert "already exists" in result.output
