"""create_versioned_snapshot only ever removes what its own clone created.

A failed clone used to rmtree the snapshot path with a permission-forcing
handler even when the directory was there before, which on a retried release
could delete the pinned copy a running product links to.
"""

import subprocess

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_release as fr

NAME = "splent_feature_notes"


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def snapshot_dir(tmp_path):
    path = tmp_path / ".splent_cache" / "features" / "splent_io" / f"{NAME}@v1.0.0"
    return path


@pytest.fixture
def no_readonly(monkeypatch):
    marked = []
    monkeypatch.setattr(
        "splent_cli.utils.cache_utils.make_feature_readonly", marked.append
    )
    return marked


def _failing_clone(calls):
    def run(cmd, **kw):
        calls.append(cmd)
        raise click.ClickException("fatal: clone failed")

    return run


class TestFailedClone:
    def test_snapshot_failure_keeps_preexisting_dir(
        self, tmp_path, snapshot_dir, monkeypatch, no_readonly
    ):
        snapshot_dir.mkdir(parents=True)
        (snapshot_dir / "pyproject.toml").write_text("[project]\n")
        calls = []
        monkeypatch.setattr(fr, "run", _failing_clone(calls))

        with pytest.raises(SystemExit):
            fr.create_versioned_snapshot("splent_io", NAME, "v1.0.0", str(tmp_path))

        assert (snapshot_dir / "pyproject.toml").exists()

    def test_partial_clone_of_this_call_is_removed(
        self, tmp_path, snapshot_dir, monkeypatch, no_readonly
    ):
        def run(cmd, **kw):
            # git left a partial directory behind before failing.
            snapshot_dir.mkdir(parents=True)
            (snapshot_dir / "half").write_text("")
            raise click.ClickException("fatal: early EOF")

        monkeypatch.setattr(fr, "run", run)

        with pytest.raises(SystemExit):
            fr.create_versioned_snapshot("splent_io", NAME, "v1.0.0", str(tmp_path))

        assert not snapshot_dir.exists()


class TestExistingSnapshot:
    def test_an_existing_clone_of_the_tag_is_reused(
        self, tmp_path, snapshot_dir, monkeypatch, no_readonly
    ):
        snapshot_dir.mkdir(parents=True)
        _git(snapshot_dir, "init", "-q")
        (snapshot_dir / "pyproject.toml").write_text("[project]\n")
        _git(snapshot_dir, "add", "-A")
        _git(
            snapshot_dir,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            "release",
        )
        _git(snapshot_dir, "tag", "v1.0.0")
        clones = []
        real_run = fr.run

        def run(cmd, **kw):
            if cmd[:2] == ["git", "clone"]:
                clones.append(cmd)
                raise AssertionError("must not clone over an existing snapshot")
            return real_run(cmd, **kw)

        monkeypatch.setattr(fr, "run", run)

        result = CliRunner().invoke(
            click.Command(
                "x",
                callback=lambda: fr.create_versioned_snapshot(
                    "splent_io", NAME, "v1.0.0", str(tmp_path)
                ),
            )
        )

        assert result.exit_code == 0, result.output
        assert clones == []
        assert "already" in result.output
        assert (snapshot_dir / "pyproject.toml").exists()

    def test_an_existing_dir_that_is_not_the_tag_stops_and_is_kept(
        self, tmp_path, snapshot_dir, monkeypatch, no_readonly
    ):
        snapshot_dir.mkdir(parents=True)
        (snapshot_dir / "mine.txt").write_text("keep me")
        calls = []
        monkeypatch.setattr(fr, "run", _failing_clone(calls))

        result = CliRunner().invoke(
            click.Command(
                "x",
                callback=lambda: fr.create_versioned_snapshot(
                    "splent_io", NAME, "v1.0.0", str(tmp_path)
                ),
            )
        )

        assert result.exit_code == 1
        assert [c for c in calls if c[:2] == ["git", "clone"]] == []
        assert (snapshot_dir / "mine.txt").read_text() == "keep me"
        assert "is not a clone of v1.0.0" in result.output


class TestContainment:
    def test_a_version_that_leaves_the_cache_is_refused(
        self, tmp_path, monkeypatch, no_readonly
    ):
        victim = tmp_path / "outside"
        victim.mkdir()
        (victim / "data").write_text("")
        calls = []
        monkeypatch.setattr(fr, "run", _failing_clone(calls))

        with pytest.raises((SystemExit, click.ClickException)):
            fr.create_versioned_snapshot(
                "splent_io", NAME, "v1/../../../../outside", str(tmp_path)
            )

        assert calls == []
        assert (victim / "data").exists()

    @pytest.mark.parametrize(
        "version", ["v1/../precious", "v1/..", "v1/../../precious"]
    )
    def test_a_version_that_normalises_onto_a_sibling_is_refused(
        self, tmp_path, monkeypatch, no_readonly, version
    ):
        """'notes@v1/../precious' normalises to <cache>/precious, a sibling.

        git would create notes@v1, fail because precious exists, and the
        cleanup would then remove <cache>/precious.
        """
        cache = tmp_path / ".splent_cache" / "features" / "splent_io"
        cache.mkdir(parents=True)
        precious = cache / "precious"
        precious.mkdir()
        (precious / "pyproject.toml").write_text("[project]\n")
        calls = []

        def git_like_clone(cmd, **kw):
            calls.append(cmd)
            # git creates the leading directories before it notices the
            # target exists.
            (cache / f"{NAME}@v1").mkdir(exist_ok=True)
            raise click.ClickException("fatal: destination path exists")

        monkeypatch.setattr(fr, "run", git_like_clone)

        with pytest.raises((SystemExit, click.ClickException)):
            fr.create_versioned_snapshot("splent_io", NAME, version, str(tmp_path))

        assert calls == []
        assert (precious / "pyproject.toml").exists()
