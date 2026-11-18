"""The SSH probe: the exact command, the banner it trusts, one probe per forge.

A probe that asks the wrong port, waits on a prompt or misreads the banner
does not fail loudly: every caller quietly takes HTTPS instead.
"""

import subprocess

import pytest

from splent_cli.utils import forge, git_url


@pytest.fixture(autouse=True)
def _fresh_cache():
    git_url._ssh_available_cache = None
    yield
    git_url._ssh_available_cache = None


def _forge(ssh_host="git.splent.io", port=2223):
    return forge.Forge(
        host="git.splent.io",
        kind="forgejo",
        ssh_host=ssh_host,
        ssh_port=port,
        api="https://git.splent.io/api/v1",
        token_envs=("SPLENT_FORGE_TOKEN",),
        user_envs=("SPLENT_FORGE_USER",),
    )


class Ssh:
    def __init__(self, stdout="", stderr="", rc=1, raises=None):
        self.stdout, self.stderr, self.rc, self.raises = stdout, stderr, rc, raises
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.rc, self.stdout, self.stderr)


@pytest.fixture
def ssh(monkeypatch):
    def install(**answer):
        fake = Ssh(**answer)
        monkeypatch.setattr(git_url.subprocess, "run", fake)
        return fake

    return install


GREETING = "Hi there! You've successfully authenticated, but there is no shell."


class TestTheCommand:
    def test_a_forge_on_its_own_port(self, ssh):
        fake = ssh(stderr=GREETING)
        assert git_url._ssh_available(_forge()) is True
        assert fake.calls == [
            (
                [
                    "ssh",
                    "-T",
                    "-o",
                    "StrictHostKeyChecking=accept-new",
                    "-o",
                    "ConnectTimeout=5",
                    "-p",
                    "2223",
                    "git@git.splent.io",
                ],
                {"capture_output": True, "text": True, "timeout": 10},
            )
        ]

    def test_the_default_port_adds_no_flag(self, ssh):
        fake = ssh(stderr=GREETING)
        git_url._ssh_available(_forge(ssh_host="ssh.example.org", port=None))
        cmd = fake.calls[0][0]
        assert "-p" not in cmd
        assert cmd[-1] == "git@ssh.example.org"

    def test_without_a_forge_the_default_one(self, ssh, monkeypatch):
        monkeypatch.setattr(forge, "default", lambda: _forge(ssh_host="def.example"))
        fake = ssh(stderr=GREETING)
        assert git_url._ssh_available() is True
        assert fake.calls[0][0][-1] == "git@def.example"


class TestTheBanner:
    @pytest.mark.parametrize(
        "answer",
        [
            {"stderr": GREETING},
            {"stdout": GREETING},
            {"stdout": "Hi! You've SUCCESSFULLY AUTHENTICATED."},
            {"stderr": None, "stdout": GREETING},
        ],
        ids=["on stderr", "on stdout", "in capitals", "no stderr at all"],
    )
    def test_the_greeting_is_access(self, ssh, answer):
        ssh(**answer)
        assert git_url._ssh_available(_forge()) is True

    @pytest.mark.parametrize(
        "answer",
        [
            {"rc": 0},
            {"rc": 0, "stdout": None, "stderr": None},
            {"rc": 255, "stderr": "git@git.splent.io: Permission denied (publickey)."},
        ],
        ids=["silent success", "no output", "refused"],
    )
    def test_anything_else_is_not(self, ssh, answer):
        ssh(**answer)
        assert git_url._ssh_available(_forge()) is False

    @pytest.mark.parametrize(
        "error",
        [
            subprocess.TimeoutExpired("ssh", 10),
            FileNotFoundError(2, "ssh"),
            PermissionError(13, "ssh"),
        ],
    )
    def test_ssh_that_cannot_run_is_not(self, ssh, error):
        ssh(raises=error)
        assert git_url._ssh_available(_forge()) is False


class TestOneProbePerForge:
    def test_each_endpoint_is_asked_once(self, ssh):
        fake = ssh(stderr=GREETING)
        for _ in range(3):
            git_url._ssh_available(_forge(port=2223))
            git_url._ssh_available(_forge(port=None))
            git_url._ssh_available(_forge(ssh_host="other.example", port=2223))
        assert len(fake.calls) == 3

    def test_each_endpoint_keeps_its_own_answer(self, ssh, monkeypatch):
        answers = {
            "git@up.example": GREETING,
            "git@down.example": "Permission denied",
        }

        def run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", answers[cmd[-1]])

        monkeypatch.setattr(git_url.subprocess, "run", run)
        assert git_url._ssh_available(_forge(ssh_host="up.example")) is True
        assert git_url._ssh_available(_forge(ssh_host="down.example")) is False
        assert git_url._ssh_available(_forge(ssh_host="up.example")) is True
        assert git_url._ssh_available_cache == {
            ("up.example", 2223): True,
            ("down.example", 2223): False,
        }
