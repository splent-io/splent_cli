"""clone() and its helpers against real git, with no network.

The forge is a folder of bare repositories. git reaches it through
``url.insteadOf`` under the URLs clone() really builds, so these tests read
what git did (the commits it fetched, the branch it checked out, what it left
on disk) instead of the argv a mock was handed.
"""

import os
import subprocess

import pytest

from splent_cli.utils import git_url

SSH = "git@github.com:"
HTTPS = "https://github.com/"


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def forge(tmp_path, monkeypatch):
    """A forge with splent-io/notes (three commits, tag v1.0.0 on the first).

    Returns a function that points one transport somewhere else, so a test
    can make SSH or HTTPS unreachable.
    """
    root = tmp_path / "forge"
    work = tmp_path / "notes"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@splent.io")
    _git(work, "config", "user.name", "T")
    for n in range(3):
        (work / "f.txt").write_text(f"{n}\n")
        _git(work, "add", ".")
        _git(work, "commit", "-qm", f"c{n}")
        if n == 0:
            _git(work, "tag", "v1.0.0")
    bare = root / "splent-io" / "notes.git"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))

    gitconfig = tmp_path / "gitconfig"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv(git_url.CLONE_TRANSPORT_ENV, raising=False)

    def route(ssh: str | None = f"file://{root}/", https: str | None = None):
        https = https if https is not None else f"file://{root}/"
        lines = []
        for prefix, target in ((SSH, ssh), (HTTPS, https)):
            if target:
                lines.append(f'[url "{target}"]\n\tinsteadOf = {prefix}\n')
        gitconfig.write_text("".join(lines))

    route()
    route.root = root
    route.nowhere = f"file://{tmp_path}/nowhere/"
    return route


def _commits(dest):
    return int(_git(dest, "rev-list", "--count", "HEAD"))


class TestClone:
    def test_a_shallow_clone_by_default(self, forge, tmp_path):
        dest = tmp_path / "out"
        outcome, shown, err = git_url.clone("splent-io", "notes", str(dest))
        assert (outcome, shown, err) == (
            git_url.CLONE_SUCCESS,
            f"{SSH}splent-io/notes.git",
            "",
        )
        assert _commits(dest) == 1
        assert (dest / "f.txt").read_text() == "2\n"

    def test_depth_none_brings_the_whole_history(self, forge, tmp_path):
        dest = tmp_path / "out"
        git_url.clone("splent-io", "notes", str(dest), depth=None)
        assert _commits(dest) == 3

    def test_a_ref_is_checked_out(self, forge, tmp_path):
        dest = tmp_path / "out"
        outcome, _, _ = git_url.clone("splent-io", "notes", str(dest), ref="v1.0.0")
        assert outcome == git_url.CLONE_SUCCESS
        assert (dest / "f.txt").read_text() == "0\n"

    def test_a_missing_ref_stops_at_the_first_transport(self, forge, tmp_path, capsys):
        dest = tmp_path / "out"
        outcome, shown, err = git_url.clone(
            "splent-io", "notes", str(dest), ref="v9.9.9"
        )
        assert outcome == git_url.CLONE_REF_NOT_FOUND
        assert shown == f"{SSH}splent-io/notes.git"
        assert "v9.9.9" in err
        assert not dest.exists()
        assert "trying HTTPS" not in capsys.readouterr().out

    def test_https_takes_over_when_ssh_cannot_reach(self, forge, tmp_path, capsys):
        forge(ssh=forge.nowhere)
        dest = tmp_path / "out"
        outcome, shown, _ = git_url.clone("splent-io", "notes", str(dest))
        assert (outcome, shown) == (
            git_url.CLONE_SUCCESS,
            f"{HTTPS}splent-io/notes.git",
        )
        assert capsys.readouterr().out.count("SSH could not reach the repo") == 1

    def test_the_python_namespace_finds_the_hyphenated_org(self, forge, tmp_path):
        dest = tmp_path / "out"
        outcome, shown, _ = git_url.clone("splent_io", "notes", str(dest))
        assert (outcome, shown) == (
            git_url.CLONE_SUCCESS,
            f"{SSH}splent-io/notes.git",
        )

    def test_nothing_reachable_is_failed_with_the_last_error(self, forge, tmp_path):
        forge(ssh=forge.nowhere, https=forge.nowhere)
        dest = tmp_path / "out"
        outcome, shown, err = git_url.clone("splent-io", "notes", str(dest))
        assert (outcome, shown) == (git_url.CLONE_FAILED, "")
        assert "nowhere" in err
        assert not dest.exists()

    def test_an_empty_directory_is_cloned_into(self, forge, tmp_path):
        dest = tmp_path / "out"
        dest.mkdir()
        outcome, _, _ = git_url.clone("splent-io", "notes", str(dest))
        assert outcome == git_url.CLONE_SUCCESS
        assert (dest / "f.txt").exists()

    def test_an_empty_directory_stays_after_a_failure(self, forge, tmp_path):
        forge(ssh=forge.nowhere, https=forge.nowhere)
        dest = tmp_path / "out"
        dest.mkdir()
        outcome, _, _ = git_url.clone("splent-io", "notes", str(dest))
        assert outcome == git_url.CLONE_FAILED
        assert dest.is_dir() and os.listdir(dest) == []

    def test_a_non_empty_directory_is_refused_and_kept(self, forge, tmp_path):
        dest = tmp_path / "out"
        dest.mkdir()
        (dest / "mine.txt").write_text("keep")
        outcome, shown, err = git_url.clone("splent-io", "notes", str(dest))
        assert (outcome, shown) == (git_url.CLONE_FAILED, "")
        assert err == f"destination path '{dest}' already exists"
        assert os.listdir(dest) == ["mine.txt"]

    def test_a_file_is_refused_and_kept(self, forge, tmp_path):
        dest = tmp_path / "out"
        dest.write_text("keep")
        outcome, _, _ = git_url.clone("splent-io", "notes", str(dest))
        assert outcome == git_url.CLONE_FAILED
        assert dest.read_text() == "keep"

    def test_a_link_to_an_empty_directory_is_refused(self, forge, tmp_path):
        target = tmp_path / "elsewhere"
        target.mkdir()
        dest = tmp_path / "out"
        dest.symlink_to(target)
        outcome, _, _ = git_url.clone("splent-io", "notes", str(dest))
        assert outcome == git_url.CLONE_FAILED
        assert dest.is_symlink() and os.listdir(target) == []


class TestRemovePartialClone:
    def test_a_new_destination_goes_entirely(self, tmp_path):
        dest = tmp_path / "out"
        (dest / "sub").mkdir(parents=True)
        (dest / "sub" / "f").write_text("x")
        git_url._remove_partial_clone(str(dest), existed_before=False)
        assert not dest.exists()

    def test_a_link_is_never_followed(self, tmp_path):
        target = tmp_path / "elsewhere"
        target.mkdir()
        (target / "f").write_text("x")
        dest = tmp_path / "out"
        dest.symlink_to(target)
        for existed in (False, True):
            git_url._remove_partial_clone(str(dest), existed_before=existed)
        assert dest.is_symlink() and (target / "f").exists()

    def test_a_directory_that_was_there_is_emptied_not_removed(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        dest = tmp_path / "out"
        (dest / ".git" / "objects").mkdir(parents=True)
        (dest / "f.txt").write_text("x")
        (dest / "link").symlink_to(outside)
        git_url._remove_partial_clone(str(dest), existed_before=True)
        assert dest.is_dir() and os.listdir(dest) == []
        assert (outside / "keep").exists()

    def test_something_that_is_no_longer_a_directory_is_left(self, tmp_path):
        dest = tmp_path / "out"
        dest.write_text("x")
        git_url._remove_partial_clone(str(dest), existed_before=True)
        assert dest.read_text() == "x"


class TestScrubOnlyItsOwnCheckout:
    def test_a_folder_inside_another_checkout_is_left_alone(self, tmp_path):
        # git -C would find the enclosing repository and rewrite its remote.
        _git(tmp_path, "init", "-q")
        tokened = "https://tok@github.com/splent-io/x.git"
        _git(tmp_path, "remote", "add", "origin", tokened)
        inner = tmp_path / "inner"
        inner.mkdir()
        assert git_url.scrub_remote_credentials(str(inner)) is False
        assert _git(tmp_path, "config", "--get", "remote.origin.url") == tokened

    def test_a_checkout_without_the_remote(self, tmp_path):
        _git(tmp_path, "init", "-q")
        assert git_url.scrub_remote_credentials(str(tmp_path)) is False

    def test_another_remote_is_scrubbed_by_name(self, tmp_path):
        _git(tmp_path, "init", "-q")
        _git(tmp_path, "remote", "add", "origin", "https://github.com/a/x.git")
        _git(tmp_path, "remote", "add", "up", "https://t@github.com/b/x.git")
        assert git_url.scrub_remote_credentials(str(tmp_path), "up") is True
        assert _git(tmp_path, "config", "--get", "remote.up.url") == (
            "https://github.com/b/x.git"
        )

    def test_a_url_of_no_known_forge_shape_is_left(self, tmp_path):
        _git(tmp_path, "init", "-q")
        odd = "https://tok@example.org/"
        _git(tmp_path, "remote", "add", "origin", odd)
        assert git_url.scrub_remote_credentials(str(tmp_path)) is False
        assert _git(tmp_path, "config", "--get", "remote.origin.url") == odd


# What git really prints, per transport. A ref that is missing must not read
# as an unreachable repository, or clone() would try every other candidate.
ACCESS = [
    "fatal: Authentication failed for 'https://github.com/a/b.git/'",
    "git@github.com: Permission denied (publickey).",
    "fatal: Could not read from remote repository.",
    "remote: Repository not found.",
    "ssh: Could not resolve hostname github.com: nodename nor servname",
    "fatal: unable to access 'https://x/': Could not resolve host: x",
    "ssh: connect to host github.com port 22: Connection timed out",
    "ssh: connect to host github.com port 22: Connection refused",
    "ssh: connect to host x port 22: Network is unreachable",
    "fatal: unable to access 'https://x/': Failed to connect to x port 443",
    "fatal: unable to access 'https://x/': SSL certificate problem",
    "fatal: unable to access 'https://x/': gnutls_handshake() failed: TLS",
]
REF_MISSING = [
    "warning: Could not find remote branch v9 to clone.\n"
    "fatal: Remote branch v9 not found in upstream origin",
    "fatal: Remote branch v9 not found in upstream origin",
]


@pytest.mark.parametrize("stderr", ACCESS)
def test_access_and_network_errors(stderr):
    lc = stderr.lower()
    assert git_url._is_access_or_network(lc)
    assert not git_url._is_ref_not_found(lc)


@pytest.mark.parametrize("stderr", REF_MISSING)
def test_missing_ref_errors(stderr):
    lc = stderr.lower()
    assert git_url._is_ref_not_found(lc)
    assert not git_url._is_access_or_network(lc)


@pytest.mark.parametrize(
    "stderr", ["fatal: remote branch is fine", "branch not found", "all good"]
)
def test_other_errors_are_neither(stderr):
    assert not git_url._is_ref_not_found(stderr)
    assert not git_url._is_access_or_network(stderr)
