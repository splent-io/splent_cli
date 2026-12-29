"""spl:log, spl:diff and spl:blame read the history of a line as git does."""

import pytest
from click.testing import CliRunner

from splent_cli.commands.spl.spl_blame import spl_blame
from splent_cli.commands.spl.spl_diff import spl_diff
from splent_cli.commands.spl.spl_log import spl_log
from splent_cli.services import registry


def _release(version, features, framework="1.46.0"):
    text = (
        f'[line]\nname = "demo_spl"\nversion = "{version}"\ndate = "2026-12-29"\n'
        f'[runtime]\nsplent_framework = "{framework}"\n'
    )
    for name, at in features.items():
        text += (
            f'[features.{name}]\npackage = "splent_io/splent_feature_{name}"\n'
            f'version = "{at}"\n'
        )
    return text


HISTORY = {
    "v1.0.0": _release("1.0.0", {"auth": "v1.0.0", "old": "v0.1.0"}),
    "v1.1.0": _release(
        "1.1.0", {"auth": "v1.1.0", "old": "v0.1.0", "search": "v0.5.0"}
    ),
    "v2.0.0": _release("2.0.0", {"auth": "v1.1.0", "search": "v0.5.1"}),
    "v2.0.1": _release("2.0.1", {"auth": "v1.1.0", "search": "v0.5.1"}, "1.46.1"),
}


@pytest.fixture()
def line(monkeypatch):
    # v0.3.0 is a tag of the model, from before the line had releases.
    monkeypatch.setattr(registry, "list_tags", lambda *a, **k: ["v0.3.0", *HISTORY])
    monkeypatch.setattr(
        registry,
        "fetch_file",
        lambda org, repo, path, ref=None, token=None: HISTORY.get(ref),
    )


def _run(command, *args):
    return CliRunner().invoke(command, ["demo_spl", *args])


def test_log_shows_each_release_and_what_it_changed(line):
    said = _run(spl_log).output
    blocks = said.split("release ")[1:]
    assert [b.split()[0] for b in blocks] == ["2.0.1", "2.0.0", "1.1.0", "1.0.0"]
    assert "on another framework or model" in blocks[0]
    assert "- old" in blocks[1] and "~ search v0.5.0 -> v0.5.1" in blocks[1]
    assert "+ search" in blocks[2]
    assert "First release, 2 features" in blocks[3]


def test_log_oneline(line):
    rows = _run(spl_log, "--oneline").output.splitlines()
    assert rows[2] == "1.1.0  2026-12-29  1 new, 1 upgraded, 0 gone"
    assert len(rows) == 4


def test_diff_adds_up_the_releases_in_between(line):
    said = _run(spl_diff, "1.0.0").output.splitlines()
    assert said == [
        "demo_spl 1.0.0..2.0.1",
        "+ search",
        "- old",
        "~ auth v1.0.0 -> v1.1.0",
        "~ splent_framework 1.46.0 -> 1.46.1",
    ]


def test_diff_of_a_release_with_itself(line):
    assert "Nothing changes." in _run(spl_diff, "1.1.0", "v1.1.0").output


def test_diff_names_the_releases_there_are(line):
    result = _run(spl_diff, "9.9.9")
    assert result.exit_code == 1
    assert "There are 2.0.1, 2.0.0, 1.1.0, 1.0.0." in result.output


def test_blame_says_which_release_brought_each_version(line):
    assert _run(spl_blame).output.splitlines() == [
        "1.1.0  2026-12-29  auth    v1.1.0",
        "2.0.0  2026-12-29  search  v0.5.1",
    ]


def test_blame_of_one_feature_from_an_older_release(line):
    said = _run(spl_blame, "search", "--at", "1.1.0").output
    assert said == "1.1.0  2026-12-29  search  v0.5.0\n"


def test_blame_of_a_feature_that_is_not_there(line):
    result = _run(spl_blame, "old")
    assert result.exit_code == 1
    assert "2.0.1 has no old. It has auth, search." in result.output


@pytest.mark.parametrize("command, args", [(spl_log, ()), (spl_blame, ())])
def test_a_line_without_releases_says_how_to_make_one(monkeypatch, command, args):
    monkeypatch.setattr(registry, "list_tags", lambda *a, **k: [])
    result = _run(command, *args)
    assert result.exit_code == 1
    assert "splent spl:release demo_spl" in result.output
