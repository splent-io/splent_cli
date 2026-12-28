"""feature:release --dry-run rehearses everything and changes nothing.

The feature here is a real git repository with a real origin URL. The network
facing pieces (the channel gate, the version lookup on the forge) and the
lint/test runners are stubbed; the package build is replaced by one that
writes a wheel with real metadata. Everything that would mutate something,
locally or remotely, is replaced by a trap that fails the test if reached.
"""

import hashlib
import os
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_release as fr
from splent_cli.services import (
    index_refresh,
    pypi_quota,
    registry,
    release,
    release_dry_run,
    release_gate,
)


PYPROJECT = """[build-system]
requires = ["setuptools>=80.3.1", "wheel"]
build-backend = "setuptools.build_meta"

[project]
name = "{name}"
version = "0.0.1"
readme = "README.md"
requires-python = ">=3.13"
dependencies = []

[tool.splent]
cli_version = "1.25.0"

[tool.splent.contract]
"""


def _git(cwd, *args):
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def feature_ws(product_workspace, monkeypatch):
    """A product workspace with an editable, committed notes feature."""
    ws = product_workspace
    feat = ws / "splent_feature_notes"
    pkg = feat / "src" / "splent_io" / "splent_feature_notes"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "routes.py").write_text("")
    (feat / "README.md").write_text("# notes\n")
    (feat / "pyproject.toml").write_text(PYPROJECT.format(name="splent_feature_notes"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    _git(feat, "init", "-q", "-b", "main")
    # A commit leaves `git maintenance` running in the background, which takes
    # its lock in .git/objects while a test compares the tree before and after.
    _git(feat, "config", "maintenance.auto", "false")
    _git(feat, "add", "-A")
    _git(feat, "commit", "-q", "-m", "initial")
    _git(
        feat,
        "remote",
        "add",
        "origin",
        "ssh://git@git.splent.io:2223/someone/splent_feature_notes.git",
    )
    return ws


def _tree_fingerprint(root: Path) -> str:
    """Every path, size, mtime and content under root, .git included."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames) + sorted(dirnames):
            p = Path(dirpath) / name
            st = p.lstat()
            h.update(f"{p.relative_to(root)}|{st.st_size}|{st.st_mtime_ns}".encode())
            if p.is_file() and not p.is_symlink():
                h.update(p.read_bytes())
    return h.hexdigest()


def _git_state(feat: Path) -> tuple:
    return (
        _git(feat, "rev-parse", "HEAD"),
        _git(feat, "tag"),
        _git(feat, "status", "--porcelain"),
        _git(feat, "for-each-ref"),
    )


def _report(ok=True):
    forge_st = release_gate.ChannelStatus(release_gate.FORGE, ok=ok)
    forge_st.summary = (
        "ready, someone/splent_feature_notes accepts push" if ok else "blocked, no"
    )
    pypi_st = release_gate.ChannelStatus(release_gate.PYPI, ok=True, new_project=True)
    pypi_st.summary = "ready, credentials accepted"
    return release_gate.GateReport(statuses=[forge_st, pypi_st])


def _fake_build(real_run):
    """`python -m build --outdir X SRC` writes a wheel whose metadata is SRC's."""

    def run(cmd, *args, **kwargs):
        if len(cmd) > 2 and cmd[1:3] == ["-m", "build"]:
            out = cmd[cmd.index("--outdir") + 1]
            src = cmd[-1]
            import tomllib

            data = tomllib.loads(Path(src, "pyproject.toml").read_text())
            name, version = data["project"]["name"], data["project"]["version"]
            os.makedirs(out, exist_ok=True)
            whl = Path(out, f"{name}-{version}-py3-none-any.whl")
            with zipfile.ZipFile(whl, "w") as zf:
                zf.writestr(
                    f"{name}-{version}.dist-info/METADATA",
                    f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n\n",
                )
            Path(out, f"{name}-{version}.tar.gz").write_bytes(b"sdist")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if len(cmd) > 2 and cmd[1:3] == ["-m", "twine"]:
            return subprocess.CompletedProcess(cmd, 0, "PASSED", "")
        return real_run(cmd, *args, **kwargs)

    return run


def _trap(name):
    def boom(*a, **k):
        raise AssertionError(f"a dry run reached {name}")

    return boom


@pytest.fixture
def stubs(monkeypatch):
    """Stub the network and the runners; trap everything that mutates."""
    gate = MagicMock(return_value=_report(ok=True))
    monkeypatch.setattr(release_gate, "run_gate", gate)
    monkeypatch.setattr(release, "fetch_latest_tag", lambda *a, **k: None)
    monkeypatch.setattr(release, "_lint_path", lambda path: True)
    monkeypatch.setattr(release, "_test_entity", lambda *a, **k: True)
    monkeypatch.setattr(registry, "pypi_project_exists", lambda *a, **k: False)
    monkeypatch.setattr(registry, "fetch_repo", lambda *a, **k: None)
    monkeypatch.setattr(
        release_dry_run.subprocess, "run", _fake_build(subprocess.run), raising=True
    )
    for target, name in [
        (release, "update_version"),
        (release, "commit_locally"),
        (release, "build_and_upload_pypi"),
        (release, "_twine_upload"),
        (release, "push_main"),
        (release, "create_and_push_tag"),
        (release, "create_forge_release"),
        (release, "run_release_pipeline"),
        (release, "semver_wizard"),
        (release, "confirm_single_channel"),
        (fr, "create_versioned_snapshot"),
        (index_refresh, "request_rebuild"),
        (pypi_quota, "record_creation"),
        (pypi_quota, "record_refusal"),
    ]:
        monkeypatch.setattr(target, name, _trap(f"{target.__name__}.{name}"))
    # The contract is refreshed in the temporary copy only. Record where.
    from splent_cli.commands.feature import feature_contract

    real_update = feature_contract.update_contract
    written_to = []

    def update_contract(path, ns, name):
        written_to.append(path)
        return real_update(path, ns, name)

    monkeypatch.setattr(feature_contract, "update_contract", update_contract)
    monkeypatch.setattr(fr, "_default_service_map", lambda: {})
    monkeypatch.setattr(fr, "_default_table_map", lambda: {})
    return {"gate": gate, "contract_paths": written_to}


def _invoke(args):
    return CliRunner(mix_stderr=False).invoke(
        fr.feature_release, args, catch_exceptions=False
    )


def test_neutral_reaches_the_tests_of_the_rehearsal(feature_ws, stubs, monkeypatch):
    seen = []
    monkeypatch.setattr(release, "_test_entity", lambda *a, **k: seen.append(k) or True)

    result = _invoke(
        ["splent-io/splent_feature_notes", "--dry-run", "--bump", "patch", "--neutral"]
    )

    assert result.exit_code == 0, result.output
    assert seen == [{"neutral": True}]


def _with_an_invalid_specifier(ws):
    """The notes feature, committed, with a floor that is not PEP 440."""
    feat = ws / "splent_feature_notes"
    with open(feat / "pyproject.toml", "a") as f:
        f.write('\n[tool.splent.contract.requires]\nfeatures_manual = ["auth>=soon"]\n')
    _git(feat, "commit", "-q", "-am", "a floor")
    return feat


class TestNothingChanges:
    def test_dry_run_writes_nothing_and_prints_the_plan(self, feature_ws, stubs):
        feat = feature_ws / "splent_feature_notes"
        product_py = feature_ws / "test_app" / "pyproject.toml"
        before = (_tree_fingerprint(feat), _git_state(feat), product_py.read_bytes())

        result = _invoke(
            ["splent-io/splent_feature_notes", "--dry-run", "--bump", "major"]
        )

        after = (_tree_fingerprint(feat), _git_state(feat), product_py.read_bytes())
        assert before == after
        assert result.exit_code == 0, result.output
        out = result.output
        assert "0.0.1 -> 1.0.0" in out
        assert "create v1.0.0 and push it to origin" in out
        assert "upload splent_feature_notes 1.0.0 to PyPI" in out
        assert "splent_feature_notes-1.0.0-py3-none-any.whl" in out
        # The origin lives on git.splent.io, so the plan names that host.
        assert "push main to https://git.splent.io/someone/splent_feature_notes" in out
        assert "create the release v1.0.0 on git.splent.io" in out
        assert "Nothing was changed" in out
        assert "Ready." in out
        # The contract was refreshed in a temporary copy, never in place.
        assert stubs["contract_paths"]
        assert all(str(feat) != p for p in stubs["contract_paths"])
        # The gate was asked about the repository origin names.
        assert stubs["gate"].call_args.kwargs["repo"] == "someone/splent_feature_notes"
        assert stubs["gate"].call_args.kwargs["version"] == "1.0.0"

    def test_a_custom_pypi_name_is_what_would_be_uploaded(self, feature_ws, stubs):
        feat = feature_ws / "splent_feature_notes"
        (feat / "pyproject.toml").write_text(
            PYPROJECT.format(name="splent-feature-notes-someone")
        )
        result = _invoke(["splent_feature_notes", "--dry-run", "v1.0.0"])
        assert result.exit_code == 0, result.output
        assert "upload splent-feature-notes-someone 1.0.0 to PyPI" in result.output
        assert stubs["gate"].call_args.kwargs["package"] == (
            "splent-feature-notes-someone"
        )

    def test_a_refusal_is_listed_and_exits_non_zero(self, feature_ws, stubs):
        stubs["gate"].return_value = _report(ok=False)
        feat = feature_ws / "splent_feature_notes"
        before = _tree_fingerprint(feat)
        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "patch"])
        assert _tree_fingerprint(feat) == before
        assert result.exit_code == 1
        assert "would be refused right now" in result.output
        assert "forge: no" in result.output

    def test_an_invalid_specifier_is_a_blocker(self, feature_ws, stubs):
        """The rehearsal reports it in its contract step, as before."""
        feat = _with_an_invalid_specifier(feature_ws)
        before = (_tree_fingerprint(feat), _git_state(feat))

        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "patch"])

        assert (_tree_fingerprint(feat), _git_state(feat)) == before
        assert result.exit_code == 1
        assert "contract could not be inferred" in result.output
        assert "'auth>=soon' carries '>=soon'" in result.output
        assert "- the contract could not be inferred from the source" in result.output

    def test_a_real_release_refuses_it_before_the_version_bump(self, feature_ws, stubs):
        """write_contract refused it only in the pre-commit hook, after the
        version in pyproject.toml was bumped. Every step that changes
        something is a trap here, so reaching one fails the test."""
        feat = _with_an_invalid_specifier(feature_ws)
        before = (_tree_fingerprint(feat), _git_state(feat))

        result = _invoke(["splent_feature_notes", "v0.0.2"])

        assert (_tree_fingerprint(feat), _git_state(feat)) == before
        assert result.exit_code == 1
        assert "release did not start" in result.output
        assert (
            "requires.features_manual: 'auth>=soon' carries '>=soon'" in result.output
        )
        assert "Nothing was changed." in result.output
        stubs["gate"].assert_not_called()

    def test_failing_lint_and_tests_are_both_reported(
        self, feature_ws, stubs, monkeypatch
    ):
        monkeypatch.setattr(release, "_lint_path", lambda path: False)
        monkeypatch.setattr(release, "_test_entity", lambda *a, **k: False)
        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "patch"])
        assert result.exit_code == 1
        assert "- lint failed" in result.output
        assert "- tests failed" in result.output

    def test_not_a_git_repository_is_a_blocker(self, feature_ws, stubs):
        import shutil

        shutil.rmtree(feature_ws / "splent_feature_notes" / ".git")
        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "patch"])
        assert result.exit_code == 1
        assert "not a git repository" in result.output
        # Without origin the repository is the one the reference names.
        assert (
            stubs["gate"].call_args.kwargs["repo"] == "splent-io/splent_feature_notes"
        )

    def test_uncommitted_changes_are_reported_not_committed(self, feature_ws, stubs):
        feat = feature_ws / "splent_feature_notes"
        (feat / "NEW.txt").write_text("x")
        before = _git_state(feat)
        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "patch"])
        assert _git_state(feat) == before
        assert "1 uncommitted change(s)" in result.output

    def test_wheel_with_the_wrong_name_is_a_blocker(
        self, feature_ws, stubs, monkeypatch
    ):
        def build(cmd, *a, **k):
            if cmd[1:3] == ["-m", "build"]:
                out = cmd[cmd.index("--outdir") + 1]
                os.makedirs(out, exist_ok=True)
                with zipfile.ZipFile(
                    Path(out, "other-9.9.9-py3-none-any.whl"), "w"
                ) as z:
                    z.writestr(
                        "other-9.9.9.dist-info/METADATA",
                        "Name: other\nVersion: 9.9.9\n\n",
                    )
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(release_dry_run.subprocess, "run", build)
        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "patch"])
        assert result.exit_code == 1
        assert (
            "expected name/version" in result.output
            or "the wheel says" in result.output
        )


class TestVersionChoice:
    def test_version_and_bump_together_are_refused(self, feature_ws, stubs):
        result = CliRunner(mix_stderr=False).invoke(
            fr.feature_release,
            ["splent_feature_notes", "v1.0.0", "--bump", "patch", "--dry-run"],
        )
        assert result.exit_code == 2
        assert "not both" in result.stderr

    def test_no_version_and_nobody_to_ask_is_a_usage_error(self, feature_ws, stubs):
        result = CliRunner(mix_stderr=False).invoke(
            fr.feature_release, ["splent_feature_notes", "--dry-run"]
        )
        assert result.exit_code == 2
        assert "--bump" in result.stderr

    def test_bump_reads_the_highest_known_version(self, feature_ws, stubs, monkeypatch):
        monkeypatch.setattr(release, "fetch_latest_tag", lambda *a, **k: "v1.4.2")
        result = _invoke(["splent_feature_notes", "--dry-run", "--bump", "minor"])
        assert "v1.5.0" in result.output
        assert stubs["gate"].call_args.kwargs["version"] == "1.5.0"


class TestNextVersion:
    def test_next_version_bumps_without_asking(self, monkeypatch, tmp_path):
        monkeypatch.setattr(release, "fetch_latest_tag", lambda *a, **k: "v0.2.0")
        monkeypatch.setattr(release, "guard_incomplete_release", lambda *a, **k: None)
        assert release.next_version("o", "r", "patch", path=str(tmp_path)) == "v0.2.1"

    def test_unknown_bump_is_refused(self):
        import click

        with pytest.raises(click.ClickException):
            release.next_version("o", "r", "huge")


class TestRealRunReadsTagsFromOrigin:
    def test_bump_reads_the_tags_of_origin_not_of_the_reference(
        self, feature_ws, monkeypatch
    ):
        asked = []

        def next_version(org, repo, bump, *a, **k):
            asked.append((org, repo))
            raise SystemExit(0)

        monkeypatch.setattr(release, "next_version", next_version)
        monkeypatch.setattr(release, "confirm_single_channel", lambda *a, **k: None)
        CliRunner(mix_stderr=False).invoke(
            fr.feature_release, ["splent-io/splent_feature_notes", "--bump", "patch"]
        )
        assert asked == [("someone", "splent_feature_notes")]
