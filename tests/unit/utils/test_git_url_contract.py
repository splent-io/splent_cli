"""What clone(), scrub_remote_credentials() and build_git_url() ask of git.

git answers through a stand-in for ``run`` that keeps its contract (a clone
carries a timeout, ``check`` raises on failure), and messages are read from a
stand-in for ``click.secho``, so a test sees the exact command, keyword
arguments, text and colour, not only the outcome.
"""

import os
import subprocess

import pytest

from splent_cli.utils import forge, git_url
from splent_cli.utils.proc import CommandTimeout

SSH = "git@git.splent.io:splent-io/splent_feature_auth.git"
HTTPS = "https://git.splent.io/splent-io/splent_feature_auth.git"
CANDIDATES = [(SSH, SSH, "ssh"), (HTTPS, HTTPS, "https")]
HOP = "  SSH could not reach the repo, trying HTTPS..."


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch):
    for name in ("GITHUB_TOKEN", "GITHUB_USER", "SPLENT_FORGE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SPLENT_FORGE_USER", raising=False)


@pytest.fixture
def said(monkeypatch):
    lines = []
    monkeypatch.setattr(git_url.click, "secho", lambda *a, **kw: lines.append((a, kw)))
    return lines


class Git:
    """Answers one clone attempt per entry: a (rc, stdout, stderr) or a raise."""

    def __init__(self, *answers, leaves=None):
        self.answers, self.leaves = list(answers), leaves
        self.calls = []

    def __call__(self, cmd, **kwargs):
        assert kwargs.get("timeout") is not None, "a clone must be bounded"
        self.calls.append((cmd, kwargs))
        if self.leaves:
            self.leaves(cmd[-1])
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        rc, out, err = answer
        if kwargs.get("check") and rc:
            raise AssertionError("check=True on a clone attempt")
        return subprocess.CompletedProcess(cmd, rc, out, err)


@pytest.fixture
def git(monkeypatch):
    monkeypatch.setattr(git_url, "candidate_urls", lambda ns, repo: CANDIDATES)

    def install(*answers, leaves=None):
        fake = Git(*answers, leaves=leaves)
        monkeypatch.setattr(git_url, "run", fake)
        return fake

    return install


def _litter(dest):
    os.makedirs(dest, exist_ok=True)
    with open(os.path.join(dest, "HEAD"), "w") as fh:
        fh.write("ref\n")


class TestTheCloneCommand:
    def test_the_exact_attempt(self, git, tmp_path):
        fake = git((0, "", ""))
        dest = str(tmp_path / "auth")

        outcome = git_url.clone("splent-io", "splent_feature_auth", dest, ref="v1")

        assert outcome == (git_url.CLONE_SUCCESS, SSH, "")
        [(cmd, kwargs)] = fake.calls
        assert cmd == [
            "git",
            "-c",
            "advice.detachedHead=false",
            "-c",
            "http.lowSpeedLimit=1000",
            "-c",
            "http.lowSpeedTime=30",
            "clone",
            "--depth",
            "1",
            "--branch",
            "v1",
            "--quiet",
            SSH,
            dest,
        ]
        assert set(kwargs) == {"check", "capture", "timeout", "env"}
        assert kwargs["check"] is False
        assert kwargs["capture"] is True
        assert kwargs["timeout"] == git_url.CLONE_TIMEOUT
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"

    def test_no_candidate_is_failed_with_no_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr(git_url, "candidate_urls", lambda ns, repo: [])
        assert git_url.clone("splent-io", "x", str(tmp_path / "x")) == (
            git_url.CLONE_FAILED,
            "",
            "",
        )


class TestMovingToHttps:
    def test_an_unknown_ssh_error_tries_https(self, git, tmp_path, said):
        fake = git((128, "", "fatal: something odd happened"), (0, "", ""))

        outcome = git_url.clone("splent-io", "x", str(tmp_path / "x"), ref="v1")

        assert outcome == (git_url.CLONE_SUCCESS, HTTPS, "")
        assert [c[0][-2] for c in fake.calls] == [SSH, HTTPS]
        assert said == [((HOP,), {"fg": "yellow"})]

    def test_a_stalled_ssh_says_so_and_tries_https(self, git, tmp_path, said):
        git(CommandTimeout("git", 600), (0, "", ""))

        outcome = git_url.clone("splent-io", "x", str(tmp_path / "x"))

        assert outcome == (git_url.CLONE_SUCCESS, HTTPS, "")
        assert said == [((HOP,), {"fg": "yellow"})]

    def test_a_stalled_https_says_nothing(self, git, tmp_path, said):
        stall = CommandTimeout("git", 600)
        git((128, "", "fatal: Permission denied"), stall)

        outcome = git_url.clone("splent-io", "x", str(tmp_path / "x"))

        assert outcome == (git_url.CLONE_FAILED, "", stall.message)
        assert said == [((HOP,), {"fg": "yellow"})]

    def test_a_failed_https_says_nothing_more(self, git, tmp_path, said):
        git((128, "", "fatal: Permission denied"), (128, "", "fatal: auth failed"))

        outcome = git_url.clone("splent-io", "x", str(tmp_path / "x"))

        assert outcome == (git_url.CLONE_FAILED, "", "fatal: auth failed")
        assert said == [((HOP,), {"fg": "yellow"})]


class TestWhatGitSaid:
    def test_stdout_stands_in_for_an_empty_stderr(self, git, tmp_path):
        git((128, "x", None), (128, "fatal: on stdout\n", ""))
        assert git_url.clone("splent-io", "x", str(tmp_path / "x"))[2] == (
            "fatal: on stdout"
        )

    def test_silence_is_no_error_text(self, git, tmp_path):
        git((128, "x", ""), (128, None, None))
        assert git_url.clone("splent-io", "x", str(tmp_path / "x"))[2] == ""


class TestCleaningUpAnEmptyDestination:
    @pytest.mark.parametrize(
        "first",
        [CommandTimeout("git", 600), (128, "", "fatal: Permission denied")],
        ids=["stalled", "refused"],
    )
    def test_it_is_emptied_not_removed(self, git, tmp_path, first):
        dest = tmp_path / "auth"
        dest.mkdir()
        attempts = []

        def litter_once(path):
            if not attempts:
                _litter(path)
            attempts.append(path)

        git(first, (0, "", ""), leaves=litter_once)

        assert git_url.clone("splent-io", "x", str(dest))[0] == git_url.CLONE_SUCCESS

        assert dest.is_dir()
        assert list(dest.iterdir()) == []

    def test_what_cannot_be_removed_does_not_stop_it(self, tmp_path, monkeypatch):
        dest = tmp_path / "auth"
        (dest / "objects" / "pack").mkdir(parents=True)
        (dest / "objects" / "pack" / "p.pack").write_text("x")
        (dest / "HEAD").write_text("ref")

        def refuse(*args, **kwargs):
            raise PermissionError("held")

        # A refusal from the system, whoever runs the tests: root ignores modes.
        monkeypatch.setattr(os, "unlink", refuse)
        monkeypatch.setattr(os, "rmdir", refuse)
        git_url._remove_partial_clone(str(dest), True)
        monkeypatch.undo()

        assert (dest / "HEAD").exists()
        assert (dest / "objects" / "pack" / "p.pack").exists()


class TestTheEnvironment:
    def test_git_speaks_plain_english(self):
        env = git_url._non_interactive_env()
        assert env["LC_ALL"] == "C"
        assert env["LANG"] == "C"

    def test_the_ssh_command(self, monkeypatch):
        monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
        assert git_url._non_interactive_env()["GIT_SSH_COMMAND"] == (
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
            " -o ConnectTimeout=10"
        )

    def test_the_credential_is_built_on_that_environment(self, monkeypatch):
        seen = []

        def auth(base=None, forges=None):
            seen.append(dict(base) if base is not None else None)
            return {"GIT_CONFIG_COUNT": "0"}

        monkeypatch.setattr(forge, "git_auth_env", auth)
        env = git_url._non_interactive_env()

        assert env["GIT_CONFIG_COUNT"] == "0"
        assert seen[0]["LC_ALL"] == "C"
        assert seen[0]["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize(
    "stderr",
    [
        "warning: could not find remote branch v9 to clone",
        "fatal: Remote branch v9 not found in upstream origin",
    ],
)
def test_a_missing_ref(stderr):
    assert git_url._is_ref_not_found(stderr.lower()) is True


class Config:
    """git config and git remote, as scrub_remote_credentials uses them."""

    def __init__(self, url, rc=0):
        self.url, self.rc = url, rc
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if cmd[3] == "config":
            return subprocess.CompletedProcess(cmd, self.rc, self.url, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


class TestScrubbing:
    @pytest.fixture
    def checkout(self, tmp_path):
        (tmp_path / ".git").mkdir()
        return str(tmp_path)

    def _scrub(self, monkeypatch, checkout, url, rc=0):
        fake = Config(url, rc)
        monkeypatch.setattr(git_url, "run", fake)
        return git_url.scrub_remote_credentials(checkout, "upstream"), fake.calls

    def test_the_exact_commands(self, monkeypatch, checkout):
        changed, calls = self._scrub(
            monkeypatch, checkout, "https://tok@git.splent.io/splent-io/x.git\n"
        )

        assert changed is True
        assert calls == [
            (
                ["git", "-C", checkout, "config", "--get", "remote.upstream.url"],
                {"check": False, "capture": True},
            ),
            (
                [
                    "git",
                    "-C",
                    checkout,
                    "remote",
                    "set-url",
                    "upstream",
                    "https://git.splent.io/splent-io/x.git",
                ],
                {"check": True, "capture": True},
            ),
        ]
        assert calls[0][1]["check"] is False
        assert calls[1][1]["check"] is True and calls[1][1]["capture"] is True

    def test_plain_http_is_scrubbed_too(self, monkeypatch, checkout):
        changed, calls = self._scrub(
            monkeypatch, checkout, "http://tok@git.splent.io:3000/splent-io/x.git"
        )
        assert changed is True
        assert calls[1][0][-1] == "http://git.splent.io:3000/splent-io/x.git"

    def test_an_at_sign_in_the_password_goes_with_it(self, monkeypatch, checkout):
        _, calls = self._scrub(
            monkeypatch, checkout, "https://oauth2:a@b@git.splent.io/splent-io/x.git"
        )
        assert calls[1][0][-1] == "https://git.splent.io/splent-io/x.git"

    def test_a_failed_read_changes_nothing(self, monkeypatch, checkout):
        changed, calls = self._scrub(
            monkeypatch, checkout, "https://tok@git.splent.io/splent-io/x.git", rc=1
        )
        assert changed is False
        assert len(calls) == 1


class TestBuildGitUrl:
    def _setup(self, monkeypatch, ssh, token):
        f = forge.Forge(
            host="git.splent.io",
            kind="forgejo",
            ssh_host="git.splent.io",
            ssh_port=2223,
            api="https://git.splent.io/api/v1",
            token_envs=("SPLENT_FORGE_TOKEN",),
            user_envs=("SPLENT_FORGE_USER",),
        )
        if token:
            monkeypatch.setenv("SPLENT_FORGE_TOKEN", "t0k")
        asked = []

        def of(*args):
            asked.append(("of", args))
            return f

        def probe(*args):
            asked.append(("probe", args))
            return ssh

        monkeypatch.setattr(git_url.forge, "of", of)
        monkeypatch.setattr(git_url, "_ssh_available", probe)
        monkeypatch.setattr(git_url, "ssh_url", lambda ns, repo: f"ssh:{ns}/{repo}")
        monkeypatch.setattr(
            git_url, "https_url", lambda ns, repo: (f"real:{repo}", f"show:{repo}")
        )
        return f, asked

    def test_ssh_when_the_forge_answers(self, monkeypatch, said):
        f, asked = self._setup(monkeypatch, ssh=True, token=False)

        assert git_url.build_git_url("splent-io", "x") == ("ssh:splent-io/x",) * 2
        assert asked == [("of", ("splent-io", "x")), ("probe", (f,))]
        assert said == []

    def test_https_with_the_token(self, monkeypatch, said):
        self._setup(monkeypatch, ssh=False, token=True)

        assert git_url.build_git_url("splent-io", "x") == ("real:x", "show:x")
        assert said == [
            (
                (
                    "  SSH not available, using HTTPS authenticated with the"
                    " git.splent.io token.",
                ),
                {"fg": "yellow"},
            )
        ]

    def test_https_read_only_without_it(self, monkeypatch, said):
        self._setup(monkeypatch, ssh=False, token=False)

        assert git_url.build_git_url("splent-io", "x") == ("real:x", "show:x")
        assert said == [
            (
                (
                    "  SSH not available and no SPLENT_FORGE_TOKEN found,"
                    " using HTTPS (read-only).",
                ),
                {"fg": "yellow"},
            )
        ]
