"""feature:release refuses a breaking parameter change without the bump
that says so (01 §5.2 P6).

A product that sets a parameter breaks when a release removes the key,
changes its type, narrows its choices or range, or makes it required. The
release compares [tool.splent.config_schema] with the one of its latest
tag and refuses a version that keeps the major (the minor below 1.0.0),
before anything is bumped, committed or tagged.
"""

import subprocess

import pytest

from splent_cli.commands.feature.feature_release import _refuse_breaking_params

NAME = "splent_feature_media"


def _repo(tmp_path, schema, tag):
    root = tmp_path / NAME
    root.mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\n\n[tool.splent.config_schema]\n{schema}'
    )
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["commit", "-q", "-m", "x"],
        ["tag", tag],
    ):
        subprocess.run(git + args, cwd=root, check=True, capture_output=True)
    return root


def _change(root, schema):
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\n\n[tool.splent.config_schema]\n{schema}'
    )


def test_a_removed_key_without_a_major_is_refused(tmp_path, capsys):
    root = _repo(tmp_path, 'A = { type = "int" }\nB = { type = "bool" }\n', "v1.4.0")
    _change(root, 'A = { type = "int" }\n')

    with pytest.raises(SystemExit) as raised:
        _refuse_breaking_params(str(root), NAME, "v1.5.0")

    assert raised.value.code == 1
    out = capsys.readouterr().out
    assert "since v1.4.0 the parameters of splent_feature_media changed" in out
    assert "B was removed" in out
    assert "--bump major" in out
    assert "Nothing was changed" in out


def test_the_major_bump_goes_through(tmp_path):
    root = _repo(tmp_path, 'A = { type = "int" }\nB = { type = "bool" }\n', "v1.4.0")
    _change(root, 'A = { type = "int" }\n')
    _refuse_breaking_params(str(root), NAME, "v2.0.0")


def test_below_one_the_minor_goes_through(tmp_path, capsys):
    root = _repo(tmp_path, 'A = { type = "enum", choices = ["a", "b"] }\n', "v0.10.0")
    _change(root, 'A = { type = "enum", choices = ["a"] }\n')

    with pytest.raises(SystemExit):
        _refuse_breaking_params(str(root), NAME, "v0.10.1")
    assert "--bump minor (or major)" in capsys.readouterr().out
    _refuse_breaking_params(str(root), NAME, "v0.11.0")


def test_a_compatible_change_needs_nothing(tmp_path):
    root = _repo(tmp_path, 'A = { type = "int", max = 5 }\n', "v1.4.0")
    _change(root, 'A = { type = "int", max = 50 }\nC = { type = "bool" }\n')
    _refuse_breaking_params(str(root), NAME, "v1.4.1")
