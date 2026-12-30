"""ecosystem:release, over real repositories with an origin of their own."""

import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from splent_cli.commands.ecosystem import ecosystem_release as command

PROJECT = """[project]
name = "splent_feature_{name}"
version = "1.0.0"
dependencies = [
    "splent_framework>={floor}",
]

[tool.splent.contract]
"""


@dataclass
class CI:
    """A CI file whose current text is "new"."""

    path: Path
    text = "new"

    @property
    def edited(self):
        return self.path.read_text() == "mine"

    def write(self):
        self.path.write_text(self.text)


def _git(where, *args):
    return subprocess.run(
        ["git", *args], cwd=where, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def lab(tmp_path, monkeypatch):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "x")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "x@example.com")
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setenv("WORKING_DIR", str(root))
    monkeypatch.setattr(command, "newest", lambda package: "1.47.0")
    monkeypatch.setattr(command.context, "is_detached", lambda: False)
    monkeypatch.setattr(command, "ci_file", lambda root, name: CI(root / "ci.yml"))
    asked = []

    def add(name, floor, ci="new"):
        origin = tmp_path / f"{name}.git"
        _git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(origin))
        path = root / f"splent_feature_{name}"
        _git(root, "clone", "--quiet", str(origin), path.name)
        _git(path, "switch", "--quiet", "-c", "main")
        package = path / "src" / "splent_io" / path.name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (path / "ci.yml").write_text(ci)
        (path / "pyproject.toml").write_text(PROJECT.format(name=name, floor=floor))
        _git(path, "add", "-A")
        _git(path, "commit", "-qm", "first")
        _git(path, "tag", "v1.0.0")
        _git(path, "push", "-q", "origin", "main", "v1.0.0")
        return path

    def run(cmd, **_):
        name = cmd[4].rsplit("_", 1)[-1]
        asked.append((name, cmd[6]))
        path = root / f"splent_feature_{name}"
        if name in halfway:
            _git(path, "commit", "-qm", "release", "--allow-empty")
        return SimpleNamespace(returncode=int(name in failing or name in halfway))

    failing, halfway = set(), set()
    monkeypatch.setattr(command, "run", run)

    def splent(*args):
        return CliRunner().invoke(command.ecosystem_release, args)

    return SimpleNamespace(
        add=add, run=splent, asked=asked, failing=failing, halfway=halfway
    )


def _commit(path, subject, file="code.py"):
    (path / file).parent.mkdir(exist_ok=True)
    (path / file).write_text(subject)
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", subject)
    _git(path, "push", "-q", "origin", "main")


def test_the_plan_changes_nothing(lab):
    mail = lab.add("mail", "1.40.0")
    lab.add("notes", "1.47.0")
    before = _git(mail, "rev-parse", "HEAD")
    result = lab.run()
    assert result.exit_code == 0, result.output
    assert "framework 1.40.0 -> 1.47.0" in result.output
    assert "1 of 2 are up to date" in result.output
    assert lab.asked == [] and _git(mail, "rev-parse", "HEAD") == before


def test_what_passes_is_released_and_what_fails_stays_as_it_was(lab):
    mail, notes = lab.add("mail", "1.40.0"), lab.add("notes", "1.41.0")
    lab.failing.add("mail")
    before = _git(mail, "rev-parse", "HEAD")
    result = lab.run("--yes")
    assert result.exit_code == 1
    assert lab.asked == [("mail", "patch"), ("notes", "patch")]
    assert _git(mail, "rev-parse", "HEAD") == before
    assert _git(mail, "status", "--porcelain") == ""
    assert '"splent_framework>=1.47.0"' in (notes / "pyproject.toml").read_text()
    assert (
        _git(notes, "log", "-1", "--format=%s") == "chore: use splent_framework 1.47.0"
    )


def test_a_release_that_stopped_halfway_is_not_undone(lab):
    mail = lab.add("mail", "1.40.0")
    lab.halfway.add("mail")
    result = lab.run("--yes")
    assert "release:resume splent_feature_mail" in result.output
    assert _git(mail, "log", "-1", "--format=%s") == "release"


def test_unreleased_commits_ask_for_their_own_bump(lab):
    _commit(lab.add("mail", "1.47.0"), "fix: a date")
    _commit(lab.add("notes", "1.47.0"), "feat(ui): a button")
    assert lab.run("--yes").exit_code == 0
    assert lab.asked == [("mail", "patch"), ("notes", "minor")]


def test_a_copy_with_work_in_it_is_left_alone(lab, tmp_path):
    mail, notes = lab.add("mail", "1.40.0"), lab.add("notes", "1.40.0")
    tools = lab.add("tools", "1.40.0")
    (mail / "new.txt").write_text("mine")
    _git(notes, "switch", "-qc", "trial")
    _commit(tools, "fix: from another computer")
    _git(tools, "reset", "-q", "--hard", "HEAD~1")
    _git(tools, "commit", "-qm", "fix: from this one", "--allow-empty")
    output = lab.run("--yes").output
    assert "changes without a commit" in output
    assert "not on main" in output
    assert "different commits" in output
    assert lab.asked == [] and (mail / "new.txt").read_text() == "mine"


def test_only_the_features_named(lab):
    lab.add("mail", "1.40.0")
    lab.add("notes", "1.40.0")
    assert lab.run("notes", "--yes").exit_code == 0
    assert lab.asked == [("notes", "patch")]
    assert lab.run("nothing").exit_code == 1


def test_a_clean_copy_behind_its_origin_is_brought_up_first(lab):
    mail = lab.add("mail", "1.47.0")
    old = _git(mail, "rev-parse", "HEAD")
    _commit(mail, "feat: from another computer")
    new = _git(mail, "rev-parse", "HEAD")
    _git(mail, "reset", "-q", "--hard", old)
    output = lab.run().output
    assert "minor  pull origin/main; 1 unreleased commit(s)" in output
    assert _git(mail, "rev-parse", "HEAD") == old
    assert len(_git(mail, "worktree", "list").splitlines()) == 1
    assert lab.run("--yes").exit_code == 0
    assert _git(mail, "rev-parse", "HEAD") == new
    assert lab.asked == [("mail", "minor")]


def test_the_ci_file_is_renewed_unless_somebody_edited_it(lab):
    old, edited = lab.add("mail", "1.46.0", "old"), lab.add("notes", "1.46.0", "mine")
    assert lab.run("--yes").exit_code == 0
    assert (old / "ci.yml").read_text() == "new"
    assert (edited / "ci.yml").read_text() == "mine"


def test_what_does_not_reach_a_product_is_no_reason_to_release(lab):
    _commit(lab.add("mail", "1.47.0", "old"), "ci: on its own", ".forgejo/ci.yml")
    assert "1 of 1 are up to date" in lab.run("--yes").output
    assert lab.asked == []
