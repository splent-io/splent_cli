"""A stalled forge cannot hang clone().

Only SSH had a connect timeout. Over HTTPS a server that accepts the
connection and then goes silent kept git waiting forever, and the next
candidate URL was never tried. clone() now asks git to give up on a transfer
slower than 1000 bytes/s for 30 s and bounds each attempt with a timeout; a
timed-out attempt counts as an unreachable transport.
"""

import os
from unittest.mock import MagicMock

import pytest

from splent_cli.utils import git_url, proc


@pytest.fixture(autouse=True)
def no_workspace_credentials(monkeypatch):
    for name in (
        "GITHUB_TOKEN",
        "GITHUB_USER",
        "SPLENT_FORGE_TOKEN",
        "SPLENT_FORGE_USER",
    ):
        monkeypatch.delenv(name, raising=False)


def test_clone_passes_low_speed_limits_and_timeout(monkeypatch, tmp_path):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_url, "run", fake_run)
    git_url.clone("splent-io", "x", str(tmp_path / "d"))

    cmd, kwargs = seen[0]
    joined = " ".join(cmd)
    assert "-c http.lowSpeedLimit=1000" in joined
    assert "-c http.lowSpeedTime=30" in joined
    # The options belong to git, before the subcommand.
    assert cmd.index("http.lowSpeedLimit=1000") < cmd.index("clone")
    assert kwargs["timeout"] == git_url.CLONE_TIMEOUT
    assert git_url.CLONE_TIMEOUT == 600


def test_a_timed_out_attempt_falls_through_to_the_next_candidate(monkeypatch, tmp_path):
    dest = tmp_path / "d"
    attempts = []

    def fake_run(cmd, **kwargs):
        attempts.append(cmd[-2])
        if len(attempts) == 1:
            # git got far enough to create the checkout, then stalled.
            os.makedirs(cmd[-1])
            (dest / "partial").write_text("x")
            raise proc.CommandTimeout("git", kwargs["timeout"])
        assert not dest.exists(), "partial checkout left behind"
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(git_url, "run", fake_run)
    outcome, used, _ = git_url.clone("splent-io", "x", str(dest))

    assert outcome == git_url.CLONE_SUCCESS
    assert len(attempts) == 2
    assert used == attempts[1]


def test_every_attempt_timing_out_is_clone_failed(monkeypatch, tmp_path):
    dest = tmp_path / "d"

    def fake_run(cmd, **kwargs):
        os.makedirs(cmd[-1], exist_ok=True)
        raise proc.CommandTimeout("git", kwargs["timeout"])

    monkeypatch.setattr(git_url, "run", fake_run)
    outcome, used, stderr = git_url.clone("splent-io", "x", str(dest))

    assert outcome == git_url.CLONE_FAILED
    assert used == ""
    assert "timed out" in stderr
    assert not dest.exists()


def test_a_destination_that_existed_before_is_never_removed(monkeypatch, tmp_path):
    """git refuses to clone into a non-empty directory; that is not ours."""
    dest = tmp_path / "d"
    dest.mkdir()
    (dest / "precious.txt").write_text("keep me")

    def fake_run(cmd, **kwargs):
        return MagicMock(
            returncode=128,
            stdout="",
            stderr="fatal: destination path 'd' already exists and is not an "
            "empty directory.",
        )

    monkeypatch.setattr(git_url, "run", fake_run)
    outcome, _, _ = git_url.clone("splent-io", "x", str(dest))

    assert outcome == git_url.CLONE_FAILED
    assert (dest / "precious.txt").read_text() == "keep me"


def test_proc_run_timeout_is_a_click_exception_subclass():
    """Callers that catch ClickException keep working."""
    import click
    import subprocess
    from unittest.mock import patch

    with patch(
        "splent_cli.utils.proc.subprocess.run",
        side_effect=subprocess.TimeoutExpired(["git"], 5),
    ):
        with pytest.raises(proc.CommandTimeout) as info:
            proc.run(["git", "clone", "x"], timeout=5)
    assert isinstance(info.value, click.ClickException)
    assert "'git' timed out after 5s and was aborted." in info.value.message
