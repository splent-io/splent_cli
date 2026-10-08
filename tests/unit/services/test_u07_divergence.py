"""Any failure after the first publication is reported as a divergence.

Once PyPI (or, with --no-pypi, the forge) holds the version, a failed push, a
rejected tag, a Docker step that dies or a git command that hangs leaves the
channels out of step. The run must say so in those words and print the
release:resume command that finishes it, instead of a bare git error.

The git tests run real git against local bare repositories; nothing touches
the network.
"""

import os
import stat
import subprocess
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.services import release, release_gate


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SPLENT_PYPI_LEDGER", str(tmp_path / "pypi_creations.json"))
    for key in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{key}_NAME", "Test")
        monkeypatch.setenv(f"{key}_EMAIL", "test@example.org")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


PYPROJECT = '[project]\nname = "splent_feature_demo"\nversion = "0.1.0"\n'


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _report():
    return release_gate.GateReport(
        statuses=[
            release_gate.ChannelStatus(release_gate.FORGE, ok=True, summary="ok"),
            release_gate.ChannelStatus(release_gate.PYPI, ok=True, summary="ok"),
        ]
    )


def _origin_and_clone(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "checkout", "-B", "main")
    (work / "pyproject.toml").write_text(PYPROJECT)
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "origin", "HEAD:main")
    return origin, work


def _invoke(path, *, version="1.0.0", channels=None, kind="feature", **kwargs):
    channels = channels or (release_gate.FORGE, release_gate.PYPI)

    @click.command()
    def cmd():
        release.run_release_pipeline(
            "demo",
            str(path),
            version,
            kind=kind,
            channels=channels,
            resume_target=kwargs.pop("resume_target", "demo"),
            **kwargs,
        )

    return CliRunner(mix_stderr=False).invoke(cmd)


def _common_patches(**overrides):
    """Everything before the first publication, plus the network calls."""
    targets = {
        "validate_release_env": None,
        "get_repo_from_path": "org/repo",
        "run_pre_release_checks": None,
        "build_and_upload_pypi": None,
        "create_github_release": None,
    }
    targets.update(overrides)
    patches = [
        patch.object(release, name, return_value=value)
        for name, value in targets.items()
    ]
    patches.append(patch.object(release_gate, "run_gate", return_value=_report()))
    patches.append(patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"))
    patches.append(patch("splent_cli.services.index_refresh.request_rebuild"))
    return patches


def _run_with(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def _assert_diverged(result, command="splent release:resume demo"):
    assert result.exit_code == 1, result.output
    assert "DIVERGED" in result.output
    assert command in result.output
    assert "b'" not in result.output and 'b"' not in result.output


# ── Real git: a rejected push or tag after the upload ─────────────────


def test_push_failure_after_upload_prints_resume(tmp_path):
    origin, work = _origin_and_clone(tmp_path)
    # Someone else pushes to main while the release runs its tests.
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(origin), str(other))
    (other / "README").write_text("x")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "someone else")
    _git(other, "push", "origin", "HEAD:main")

    result = _run_with(_common_patches(), lambda: _invoke(work))

    _assert_diverged(result)
    assert "could not push to origin/main" in result.output
    assert "rejected" in result.output


def test_rejected_tag_after_upload_prints_resume(tmp_path):
    origin, work = _origin_and_clone(tmp_path)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        "while read old new ref; do\n"
        '  case "$ref" in refs/tags/*) echo "tags are frozen" >&2; exit 1;; esac\n'
        "done\n"
    )
    hook.chmod(hook.stat().st_mode | stat.S_IEXEC)

    result = _run_with(_common_patches(), lambda: _invoke(work))

    _assert_diverged(result)
    assert "tags are frozen" in result.output


# ── Mocked steps: every kind of failure takes the same path ───────────


def _pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    return tmp_path


def _mocked_git(**side_effects):
    return [
        patch.object(release, "update_version"),
        patch.object(release, "commit_locally"),
        patch.object(release, "push_main", side_effect=side_effects.get("push")),
        patch.object(
            release, "create_and_push_tag", side_effect=side_effects.get("tag")
        ),
    ]


def test_docker_hook_click_exception_is_a_divergence(tmp_path):
    _pyproject(tmp_path)

    def _hook(path, version):
        raise click.ClickException("docker push failed")

    result = _run_with(
        _common_patches() + _mocked_git(),
        lambda: _invoke(tmp_path, post_pypi_hook=_hook),
    )
    _assert_diverged(result)
    assert "docker push failed" in result.output


def test_hook_os_error_is_a_divergence(tmp_path):
    _pyproject(tmp_path)

    def _hook(path, version):
        raise FileNotFoundError(2, "No such file or directory", "splent")

    result = _run_with(
        _common_patches() + _mocked_git(),
        lambda: _invoke(tmp_path, post_pypi_hook=_hook),
    )
    _assert_diverged(result)


def test_a_git_timeout_after_upload_is_a_divergence(tmp_path):
    _pyproject(tmp_path)
    timeout = subprocess.TimeoutExpired(["git", "push"], 600)
    result = _run_with(
        _common_patches() + _mocked_git(tag=timeout), lambda: _invoke(tmp_path)
    )
    _assert_diverged(result)


def test_a_failed_upload_keeps_the_clean_exit(tmp_path):
    _pyproject(tmp_path)
    patches = _common_patches() + _mocked_git()
    with patch.object(release, "build_and_upload_pypi", side_effect=SystemExit(1)):
        result = _run_with(patches[:3] + patches[4:], lambda: _invoke(tmp_path))
    assert result.exit_code == 1
    assert "DIVERGED" not in result.output


def test_no_pypi_tag_failure_after_pushed_main_is_a_divergence(tmp_path):
    _pyproject(tmp_path)
    result = _run_with(
        _common_patches() + _mocked_git(tag=SystemExit(1)),
        lambda: _invoke(tmp_path, channels=(release_gate.FORGE,)),
    )
    _assert_diverged(result, "splent release:resume demo --no-pypi")


def test_no_pypi_push_failure_publishes_nothing_and_is_not_diverged(tmp_path):
    _pyproject(tmp_path)
    result = _run_with(
        _common_patches() + _mocked_git(push=SystemExit(1)),
        lambda: _invoke(tmp_path, channels=(release_gate.FORGE,)),
    )
    assert result.exit_code == 1
    assert "DIVERGED" not in result.output


def test_no_forge_resume_hint_matches_the_run(tmp_path):
    _pyproject(tmp_path)
    result = _run_with(
        _common_patches() + _mocked_git(tag=SystemExit(1)),
        lambda: _invoke(tmp_path, channels=(release_gate.PYPI,)),
    )
    _assert_diverged(result, "splent release:resume demo --no-forge")


def test_product_without_docker_hint_adds_no_docker(tmp_path):
    _pyproject(tmp_path)
    result = _run_with(
        _common_patches() + _mocked_git(tag=SystemExit(1)),
        lambda: _invoke(tmp_path, kind="product", resume_target="product:demo_app"),
    )
    _assert_diverged(result, "splent release:resume product:demo_app --no-docker")


@pytest.mark.parametrize(
    "channels",
    [
        (release_gate.FORGE, release_gate.PYPI),
        (release_gate.PYPI,),
    ],
)
def test_resume_flags_already_in_the_target_are_not_repeated(tmp_path, channels):
    # product:release passes its own --no-docker in resume_target, and the
    # pipeline must not append it a second time.
    _pyproject(tmp_path)

    def _hook(path, version):
        raise click.ClickException("snapshot failed")

    result = _run_with(
        _common_patches() + _mocked_git(),
        lambda: _invoke(
            tmp_path,
            kind="product",
            channels=channels,
            resume_target="product:demo_app --no-docker",
            post_pypi_hook=_hook,
        ),
    )
    _assert_diverged(result, "splent release:resume product:demo_app --no-docker")
    line = next(
        ln for ln in result.output.splitlines() if "splent release:resume" in ln
    )
    assert line.count("--no-docker") == 1, line
    if release_gate.FORGE not in channels:
        assert line.count("--no-forge") == 1, line


def test_keyboard_interrupt_is_never_swallowed(tmp_path):
    _pyproject(tmp_path)
    patches = _common_patches() + _mocked_git(push=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _run_with(
            patches,
            lambda: release.run_release_pipeline(
                "demo",
                str(tmp_path),
                "1.0.0",
                kind="feature",
                channels=(release_gate.FORGE, release_gate.PYPI),
                resume_target="demo",
            ),
        )


# ── The git calls after the upload never wait for input ───────────────


def test_push_main_is_non_interactive_and_bounded(tmp_path):
    seen = []

    def _run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch.object(release.subprocess, "run", side_effect=_run):
        release.push_main(str(tmp_path))
    network = [kw for cmd, kw in seen if cmd[1] in ("push", "fetch")]
    assert network
    for kw in network:
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert "BatchMode=yes" in kw["env"]["GIT_SSH_COMMAND"]
        assert kw["timeout"] >= 60


def test_push_main_times_out_cleanly(tmp_path, capsys):
    def _run(cmd, **kwargs):
        if cmd[1] == "push":
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch.object(release.subprocess, "run", side_effect=_run):
        with pytest.raises(SystemExit) as exc:
            release.push_main(str(tmp_path))
    assert exc.value.code == 1
    assert "did not finish" in capsys.readouterr().out


def test_tag_push_is_non_interactive_and_bounded(tmp_path):
    seen = []

    def _run(cmd, **kwargs):
        seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with (
        patch.object(release.subprocess, "run", side_effect=_run),
        patch.object(release, "head_is_at_tag", return_value=False),
    ):
        release.create_and_push_tag(str(tmp_path), "1.0.0")
    network = [kw for cmd, kw in seen if cmd[1] in ("push", "fetch")]
    assert len(network) == 2
    for kw in network:
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kw["timeout"] >= 60


# ── --no-forge: the forge is never needed for the local tag ───────────


def test_local_tag_created_without_reachable_origin(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    (work / "pyproject.toml").write_text(PYPROJECT)
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    _git(work, "remote", "add", "origin", str(tmp_path / "nonexistent.git"))

    tag = release.create_and_push_tag(str(work), "1.0.1", push=False)

    assert tag == "v1.0.1"
    assert release.local_tag_exists(str(work), "v1.0.1")
