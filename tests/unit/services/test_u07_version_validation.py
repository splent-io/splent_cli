"""An explicit VERSION is validated before anything is checked or changed.

'Doubt counts as blocked': a version the gate cannot compare with the newest
tag is refused, and a malformed one never reaches the version bump, the commit
or PyPI.
"""

from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.release import release_core
from splent_cli.services import registry, release, release_gate


def _pyproject(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_demo"\nversion = "0.1.0"\n'
    )
    return tmp_path


def _run_pipeline(tmp_path, version):
    with (
        patch.object(release, "validate_release_env") as env,
        patch.object(release, "get_repo_from_path", return_value="org/repo"),
        patch.object(release_gate, "run_gate") as gate,
        patch.object(release, "run_pre_release_checks"),
        patch.object(release, "update_version") as upd,
        patch.object(release, "commit_locally") as commit,
        patch.object(release, "build_and_upload_pypi") as pypi,
        patch.object(release, "push_main") as push,
        patch.object(release, "create_and_push_tag") as tag,
    ):

        @click.command()
        def cmd():
            release.run_release_pipeline(
                "demo",
                str(tmp_path),
                version,
                kind="feature",
                channels=(release_gate.FORGE, release_gate.PYPI),
            )

        result = CliRunner(mix_stderr=False).invoke(cmd)
    mocks = dict(
        env=env, gate=gate, upd=upd, commit=commit, pypi=pypi, push=push, tag=tag
    )
    return result, mocks


@pytest.mark.parametrize(
    "version", ["1.11", "v2", "abc", "latest", "1.2.3rc1", "1.2.3.4", "1.2.3abc", ""]
)
def test_malformed_version_is_refused_before_any_mutation(tmp_path, version):
    _pyproject(tmp_path)
    result, mocks = _run_pipeline(tmp_path, version)
    assert result.exit_code == 1
    assert "MAJOR.MINOR.PATCH" in result.output
    for name in ("env", "gate", "upd", "commit", "pypi", "push", "tag"):
        mocks[name].assert_not_called()


@pytest.mark.parametrize("version", ["1.2.3", "v1.2.3", "10.0.12"])
def test_semver_versions_reach_the_gate(tmp_path, version):
    _pyproject(tmp_path)
    _, mocks = _run_pipeline(tmp_path, version)
    mocks["gate"].assert_called()


def test_is_older_blocks_an_unparseable_candidate_when_a_tag_exists():
    assert release_gate._is_older("v1.9", "v2.3.0") is True
    assert release_gate._is_older("abc", "v2.3.0") is True
    assert release_gate._is_older("v1.9", None) is False
    assert release_gate._is_older("v2.4.0", "v2.3.0") is False


def test_gate_blocks_unparseable_version_below_latest(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(registry, "github_rate_limit", lambda token=None, **kw: None)
    monkeypatch.setattr(registry, "github_user", lambda token, **kw: {"login": "owner"})
    monkeypatch.setattr(
        registry,
        "fetch_repo",
        lambda org, name, token=None, **kw: {"permissions": {"push": True}},
    )
    monkeypatch.setattr(
        registry, "github_tag_exists", lambda org, name, tag, token=None: False
    )
    monkeypatch.setattr(
        registry,
        "latest_semver_tag",
        lambda org, name, token=None, strict=False: "v2.3.0",
    )
    st = release_gate.check_forge("org/repo", "v1.9")
    assert st.blocked is True
    assert "v1.9" in st.summary
    assert "v2.3.0" in st.summary


@pytest.mark.parametrize("command", ["release_cli", "release_framework"])
def test_core_release_refuses_a_malformed_version_first(tmp_path, command):
    with (
        patch.object(release_core.context, "workspace", return_value=tmp_path),
        patch.object(release, "resolve_channels") as channels,
        patch.object(release, "run_release_pipeline") as pipeline,
    ):
        result = CliRunner(mix_stderr=False).invoke(
            getattr(release_core, command), ["1.11"]
        )
    assert result.exit_code == 1
    assert "MAJOR.MINOR.PATCH" in result.output
    channels.assert_not_called()
    pipeline.assert_not_called()


def _rehearse(tmp_path, version):
    from splent_cli.services import release_dry_run

    _pyproject(tmp_path)
    with (
        patch.object(release_dry_run, "_check_git"),
        patch.object(release_dry_run, "_check_channels"),
        patch.object(release_dry_run, "_build_in_copy"),
    ):
        return release_dry_run.rehearse_feature_release(
            feature_path=str(tmp_path),
            namespace="splent_io",
            feature_name="splent_feature_demo",
            version=version,
            repo="splent-io/splent_feature_demo",
            git_state=release_dry_run.GitState(is_repo=True),
            channels=(),
            skip_checks=True,
            workspace=str(tmp_path),
            product=None,
            attach=False,
        )


@pytest.mark.parametrize("version", ["1.11", "latest", "1.2.3rc1"])
def test_rehearsal_blocks_a_malformed_version_like_the_real_run(tmp_path, version):
    r = _rehearse(tmp_path, version)
    assert any(
        f"'{version}' is not a release version" in b and "MAJOR.MINOR.PATCH" in b
        for b in r.blockers
    ), r.blockers


def test_rehearsal_accepts_a_semver_version(tmp_path):
    r = _rehearse(tmp_path, "v1.2.3")
    assert not any("not a release version" in b for b in r.blockers)
