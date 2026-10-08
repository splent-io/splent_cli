"""feature:create refuses names it cannot turn into a working feature.

Only the '/' used to be checked: a hyphen produced uncompilable imports,
'..' wrote outside the workspace, and a name without the splent_feature_
prefix or with '@' was ignored by the rest of the tooling.
"""

import os

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_create import make_feature

_CHOWN = "splent_cli.commands.feature.feature_create.os.chown"


def _tree(root):
    return sorted(
        os.path.relpath(os.path.join(d, f), root)
        for d, dirs, files in os.walk(root)
        for f in dirs + files
    )


@pytest.mark.parametrize(
    "full_name",
    [
        "ns/splent_feature_my-notes",
        "ns/notes",
        "ns/splent_feature_x@v1",
        "ns/../x",
        "ns/../splent_feature_x",
        "a/b/c",
        "ns/splent_feature_a/b",
        "ns/",
        "../ns/splent_feature_x",
        "-ns/splent_feature_x",
        "my.org/splent_feature_x",
        "ns/splent_feature_Notes",
    ],
)
def test_invalid_names_are_refused_before_writing(workspace, monkeypatch, full_name):
    monkeypatch.setattr(_CHOWN, lambda *a, **k: None)
    parent_before = sorted(os.listdir(workspace.parent))
    before = _tree(workspace)

    result = CliRunner().invoke(make_feature, ["--", full_name])

    assert result.exit_code == 1
    assert "Invalid" in result.output
    assert _tree(workspace) == before
    assert sorted(os.listdir(workspace.parent)) == parent_before


def test_a_valid_name_is_scaffolded(workspace, monkeypatch):
    monkeypatch.setattr(_CHOWN, lambda *a, **k: None)

    result = CliRunner().invoke(
        make_feature, ["splent-io/splent_feature_notes_tags", "--type", "light"]
    )

    assert result.exit_code == 0, result.output
    assert (workspace / "splent_feature_notes_tags" / "src" / "splent_io").is_dir()
