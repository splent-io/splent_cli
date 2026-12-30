"""pr:import, on real repositories: the forge, its copy and a fork's commit."""

import io
import json
import subprocess
import urllib.error

import pytest
from click.testing import CliRunner

from splent_cli.commands import pr_import as command
from splent_cli.services import registry, remote
from splent_cli.utils import forge

URL = "https://github.com/splent-io/shop/pull/7"
BRANCH = "github.com/pr-7"


def _git(folder, *args):
    done = subprocess.run(
        ["git", "-C", str(folder), *args], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """The origin, its copy on GitHub, and a working copy, the current folder."""
    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\n\tname = Alice\n\temail = alice@example.com\n"
        "[init]\n\tdefaultBranch = main\n"
        f'[url "{tmp_path}/origin/"]\n\tinsteadOf = https://git.splent.io/splent-io/\n'
        f'[url "{tmp_path}/copy/"]\n\tinsteadOf = https://github.com/splent-io/\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    author = tmp_path / "author"
    author.mkdir()
    _git(author, "init", "-q")
    (author / "a.txt").write_text("one\n")
    _git(author, "add", "-A")
    _git(author, "commit", "-qm", "First")
    for where in ("origin", "copy"):
        (tmp_path / where).mkdir()
        _git(tmp_path, "clone", "-q", "--bare", str(author), f"{where}/shop.git")
    _git(tmp_path, "clone", "-q", "https://git.splent.io/splent-io/shop.git", "mine")
    monkeypatch.chdir(tmp_path / "mine")

    opened = []

    def open_it(self, **said):
        opened.append((self.source, said))
        return "https://git.splent.io/splent-io/shop/pulls/3"

    monkeypatch.setattr(remote.Repository, "open_pull_request", open_it)
    monkeypatch.setattr(
        remote.Repository, "pull_request", lambda self, n: {"title": f"Better {n}"}
    )
    return tmp_path, author, opened


def _propose(root, author, path="a.txt", text="two\n", extra=()):
    target = author / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    _git(author, "add", "-A")
    _git(author, "commit", "-qm", "Better", *extra)
    _git(author, "push", "-qf", str(root / "copy/shop.git"), "HEAD:refs/pull/7/head")
    return _git(author, "rev-parse", "HEAD")


def _run(*args):
    return CliRunner().invoke(command.pr_import, [URL, *args])


def _origin(root, ref):
    return _git(root / "origin/shop.git", "rev-parse", ref)


def test_the_same_commit_arrives_and_its_pull_request_is_open(world):
    root, author, opened = world
    head = _propose(root, author)

    result = _run("--yes")

    assert result.exit_code == 0, result.output
    assert _origin(root, BRANCH) == head
    assert "Alice, Better" in result.output
    [(where, said)] = opened
    assert where == "git.splent.io/splent-io/shop"
    assert (said["title"], said["branch"], said["base"]) == ("Better 7", BRANCH, "main")
    assert URL in said["body"]


def test_it_asks_before_pushing(world):
    root, author, opened = world
    _propose(root, author)

    result = CliRunner().invoke(command.pr_import, [URL], input="n\n")

    assert result.exit_code == 1
    assert opened == []
    assert _git(root / "origin/shop.git", "branch", "--list", BRANCH) == ""


@pytest.mark.parametrize("path", [".forgejo/workflows/ci.yml", ".gitlab-ci.yml"])
def test_a_change_in_the_ci_has_to_be_accepted(world, path):
    root, author, _ = world
    head = _propose(root, author, path, "on: push\n")

    refused = _run("--yes")
    assert refused.exit_code == 1
    assert path in refused.output

    assert _run("--yes", "--allow-ci").exit_code == 0
    assert _origin(root, BRANCH) == head


def test_moving_a_ci_file_away_is_a_change_in_the_ci(world):
    root, author, _ = world
    (author / ".forgejo").mkdir()
    (author / ".forgejo/ci.yml").write_text("on: push\n" * 9)
    _git(author, "add", "-A")
    _git(author, "commit", "-qm", "CI")
    _git(author, "push", "-q", str(root / "origin/shop.git"), "main")
    _git(author, "mv", ".forgejo/ci.yml", "ci.yml")
    _propose(root, author)

    assert "changes what your runner runs" in _run("--yes").output


def test_more_commits_are_added_and_rewritten_ones_need_force(world):
    root, author, _ = world
    _propose(root, author)
    assert _run("--yes").exit_code == 0

    head = _propose(root, author, text="three\n")
    assert _run("--yes").exit_code == 0
    assert _origin(root, BRANCH) == head

    rewritten = _propose(root, author, text="four\n", extra=["--amend"])
    refused = _run("--yes")
    assert refused.exit_code == 1 and "--force" in refused.output
    assert _origin(root, BRANCH) == head
    assert _run("--yes", "--force").exit_code == 0
    assert _origin(root, BRANCH) == rewritten


def test_a_merged_one_has_nothing_to_bring(world):
    root, author, opened = world
    _propose(root, author)
    _git(author, "push", "-q", str(root / "origin/shop.git"), "main")

    result = _run("--yes")

    assert result.exit_code == 0
    assert "already" in result.output and opened == []


def test_a_repository_that_is_no_copy_is_refused(world, tmp_path):
    root, author, _ = world
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    _git(other, "commit", "-q", "--allow-empty", "-m", "Something else")
    _git(other, "push", "-q", str(root / "copy/shop.git"), "HEAD:refs/pull/7/head")

    assert "not a copy" in _run("--yes").output


def test_what_the_author_wrote_does_not_reach_the_terminal_raw(world):
    root, author, _ = world
    _propose(root, author, extra=["-m", "x", "--author", "Eve\x1b[2J <e@example.com>"])

    assert "\x1b" not in _run("--yes").output


def test_without_a_token_it_says_where_to_open_it(world, monkeypatch):
    root, author, _ = world
    head = _propose(root, author)

    def no_token(self, **said):
        raise remote.RemoteError("no token")

    monkeypatch.setattr(remote.Repository, "open_pull_request", no_token)

    result = _run("--yes")

    assert result.exit_code == 1
    assert _origin(root, BRANCH) == head
    assert "/splent-io/shop/compare/main...github.com/pr-7" in result.output


@pytest.mark.parametrize(
    ("address", "source", "number"),
    [
        (URL + "/files", "github.com/splent-io/shop", 7),
        ("https://git.splent.io/a/b/pulls/3", "git.splent.io/a/b", 3),
        ("https://gitlab.com/a/web/b/-/merge_requests/9", "gitlab.com/a/web/b", 9),
    ],
)
def test_the_address_of_each_host(address, source, number):
    found, n = command._where(address)
    assert (found.source, n) == (source, number)


def test_another_address_is_refused(world):
    result = CliRunner().invoke(
        command.pr_import, ["https://github.com/splent-io/shop"]
    )
    assert result.exit_code == 1 and "not the address" in result.output


def test_one_of_the_origin_itself_is_there_already(world):
    result = CliRunner().invoke(
        command.pr_import, ["https://git.splent.io/splent-io/shop/pulls/1"]
    )
    assert result.exit_code == 1 and "already" in result.output


class TestOpening:
    def _answer(self, monkeypatch, answer):
        asked = []

        def urlopen(req, **_):
            asked.append((req.full_url, json.loads(req.data)))
            if isinstance(answer, int):
                raise urllib.error.HTTPError(
                    req.full_url, answer, "", {}, io.BytesIO(b"already exists")
                )
            return io.BytesIO(json.dumps(answer).encode())

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        return asked

    def _open(self, host):
        return registry.create_pull_request(
            "a",
            "b",
            title="t",
            body="x",
            branch="new",
            base="main",
            token="tok",
            f=forge.for_host(host),
        )

    @pytest.mark.parametrize("host", ["git.splent.io", "github.com"])
    def test_on_forgejo_and_github(self, monkeypatch, host):
        asked = self._answer(monkeypatch, {"html_url": "page"})
        assert self._open(host) == "page"
        [(url, fields)] = asked
        assert url.endswith("/repos/a/b/pulls")
        assert fields == {"title": "t", "body": "x", "head": "new", "base": "main"}

    def test_on_gitlab(self, monkeypatch):
        asked = self._answer(monkeypatch, {"web_url": "page"})
        assert self._open("gitlab.com") == "page"
        [(url, fields)] = asked
        assert url.endswith("/projects/a%2Fb/merge_requests")
        assert fields["source_branch"] == "new" and fields["target_branch"] == "main"

    @pytest.mark.parametrize("code", [409, 422])
    def test_one_open_already_is_no_mistake(self, monkeypatch, code):
        self._answer(monkeypatch, code)
        assert self._open("github.com") is None

    def test_a_refusal_is(self, monkeypatch):
        self._answer(monkeypatch, 403)
        with pytest.raises(registry.RegistryError):
            self._open("github.com")
