"""A host whose SSH refuses the key is told once, and skipped for the rest of the run.

A workspace:sync that clones 47 repositories on a machine whose key the forge
does not know printed "SSH could not reach the repo, trying HTTPS..." 47
times, and asked SSH 47 times for the same refusal. A key the host accepts but
that cannot read one repository is a different answer, and stays per repo.
"""

import subprocess

import pytest

from splent_cli.utils import git_url

REFUSED = (
    "git@github.com: Permission denied (publickey).\n"
    "fatal: Could not read from remote repository."
)
NOT_THIS_REPO = (
    "ERROR: Repository not found.\nfatal: Could not read from remote repository."
)


class Git:
    """Answer every clone: SSH with *ssh_error*, HTTPS with success."""

    def __init__(self, ssh_error):
        self.ssh_error = ssh_error
        self.urls: list[str] = []

    def __call__(self, cmd, **kwargs):
        url = cmd[-2]
        self.urls.append(url)
        if url.startswith("git@") or url.startswith("ssh://"):
            return subprocess.CompletedProcess(cmd, 128, "", self.ssh_error)
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def git(monkeypatch):
    monkeypatch.delenv(git_url.CLONE_TRANSPORT_ENV, raising=False)

    def install(ssh_error):
        fake = Git(ssh_error)
        monkeypatch.setattr(git_url, "run", fake)
        return fake

    return install


def _clone(tmp_path, repo):
    return git_url.clone("splent-io", repo, str(tmp_path / repo), depth=None)


def _ssh_tries(fake):
    return [u for u in fake.urls if u.startswith("git@")]


def test_a_refused_key_is_said_once_and_ssh_is_not_asked_again(git, tmp_path, capsys):
    fake = git(REFUSED)

    first = _clone(tmp_path, "splent_feature_notes")
    second = _clone(tmp_path, "splent_feature_tags")

    assert first[0] == second[0] == git_url.CLONE_SUCCESS
    assert len(_ssh_tries(fake)) == 1
    out = capsys.readouterr().out
    assert out.count("SSH to github.com refused this machine's key") == 1
    assert "SPLENT_CLONE_TRANSPORT=https" in out
    assert "trying HTTPS" not in out


def test_a_repo_the_key_cannot_read_keeps_trying_ssh_per_repo(git, tmp_path, capsys):
    fake = git(NOT_THIS_REPO)

    _clone(tmp_path, "splent_feature_notes")
    _clone(tmp_path, "splent_feature_tags")

    assert len(_ssh_tries(fake)) == 2
    assert capsys.readouterr().out.count("SSH could not reach the repo") == 2


def test_with_ssh_only_a_refusal_is_not_remembered(git, tmp_path, capsys, monkeypatch):
    fake = git(REFUSED)
    monkeypatch.setenv(git_url.CLONE_TRANSPORT_ENV, "ssh")

    first = _clone(tmp_path, "splent_feature_notes")
    _clone(tmp_path, "splent_feature_tags")

    assert first[0] == git_url.CLONE_FAILED
    assert "Permission denied (publickey)" in first[2]
    assert len(_ssh_tries(fake)) == 2
    out = capsys.readouterr().out
    assert "HTTPS" not in out


def test_forgetting_the_hosts_tries_ssh_again(git, tmp_path):
    fake = git(REFUSED)

    _clone(tmp_path, "splent_feature_notes")
    git_url.forget_ssh_hosts()
    _clone(tmp_path, "splent_feature_tags")

    assert len(_ssh_tries(fake)) == 2


@pytest.mark.parametrize(
    "url, host",
    [
        ("git@github.com:splent-io/splent_feature_notes.git", "github.com"),
        (
            "ssh://git@git.splent.io:2223/splent-io/splent_feature_notes.git",
            "git.splent.io:2223",
        ),
    ],
)
def test_the_host_of_either_ssh_spelling(url, host):
    assert git_url._ssh_host(url) == host


@pytest.mark.parametrize(
    "stderr, whole_host",
    [
        (REFUSED, True),
        ("ssh: connect to host git.splent.io port 2223: Connection refused", True),
        ("ssh: Could not resolve hostname git.splent.io: Name or service", True),
        (NOT_THIS_REPO, False),
        ("fatal: Could not read from remote repository.", False),
    ],
)
def test_which_ssh_failures_belong_to_the_whole_host(stderr, whole_host):
    assert git_url._ssh_refused_by_host(stderr.lower()) is whole_host
