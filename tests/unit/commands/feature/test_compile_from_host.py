"""feature:compile and the compile step of feature:release, run from the host.

feature:release run on the host printed "compile skipped: No running
container found for <product> (dev)" while <product>_web was running. The
lookup asked ``docker compose -f <compose file> ps``, and the product's
compose file is written for the CLI container: it mounts
``${SPLENT_HOST_PROJECT_DIR}``, unset on the host, and reads env files under
/workspace, so compose refused to load it ("invalid spec: :/workspace") and
the lookup answered "not running". feature:test never had the problem, it
looks the container up by name.

docker is faked at subprocess.run. Its compose answers the way it answers on
the host, and the web container mounts the workspace at /workspace.
"""

import subprocess
import sys
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_compile as fc
from splent_cli.commands.feature import feature_release as fr
from splent_cli.commands.feature import feature_test

FEATURE = "splent_feature_editions"
SERVICE_FMT = '{{ index .Config.Labels "com.docker.compose.service" }}'


class FakeDocker:
    """docker as the host sees it: compose cannot load the product's file."""

    def __init__(self, *, compose_works=False, web="web1", mount_source=None):
        self.compose_works = compose_works
        self.web = web
        self.mount_source = mount_source
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        if cmd[:2] == ["docker", "compose"]:
            if not self.compose_works:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    "",
                    "invalid spec: :/workspace: empty section between colons",
                )
            return ok(f"{self.web}\n" if self.web else "")
        if cmd[:2] == ["docker", "ps"]:
            assert "label=com.docker.compose.project=test_app_dev" in cmd
            return ok(f"db1\n{self.web}\n" if self.web else "")
        if cmd[:2] == ["docker", "inspect"]:
            cid, fmt = cmd[-1], cmd[cmd.index("-f") + 1]
            if fmt == SERVICE_FMT:
                return ok("test_app_web\n" if cid == self.web else "test_app_db\n")
            return ok(f"{self.mount_source}\t/workspace\n")
        if cmd[:2] == ["docker", "exec"]:
            return ok()
        raise AssertionError(f"unexpected command {cmd}")

    @property
    def execs(self):
        return [c for c in self.calls if c[:2] == ["docker", "exec"]]


@pytest.fixture
def ws(product_workspace, monkeypatch):
    """An editable feature with a webpack config, compiled from the host."""
    js = product_workspace / FEATURE / "src" / "splent_io" / FEATURE / "assets" / "js"
    js.mkdir(parents=True)
    (js / "webpack.config.js").write_text("module.exports = {};\n")
    monkeypatch.delenv("SPLENT_CONTAINER", raising=False)
    monkeypatch.delenv("FLASK_ENV", raising=False)
    monkeypatch.setattr(fc, "_on_host", lambda: True)
    monkeypatch.setattr(fc, "_is_product_container", lambda: False)
    # Who the exec runs as is TestTheExecUser's; these are about paths.
    monkeypatch.setattr(feature_test, "workspace_user", lambda container: [])
    return product_workspace


def _compile(monkeypatch, docker):
    monkeypatch.setattr(subprocess, "run", docker)
    return CliRunner(mix_stderr=False).invoke(fc.feature_compile, [FEATURE])


class TestFromTheHost:
    def test_the_web_container_is_found_by_its_compose_labels(self, ws, monkeypatch):
        docker = FakeDocker(mount_source=str(ws))

        result = _compile(monkeypatch, docker)

        assert result.exit_code == 0, result.output + result.stderr
        assert len(docker.execs) == 1
        exec_cmd = docker.execs[0]
        assert exec_cmd[:5] == ["docker", "exec", "web1", "bash", "-c"]
        # Paths are the container's, not the host's.
        assert exec_cmd[5].startswith("cd /workspace/test_app && npx webpack --config ")
        assert (
            f"/workspace/{FEATURE}/src/splent_io/{FEATURE}/assets/js/webpack.config.js"
            in exec_cmd[5]
        )
        assert str(ws) not in exec_cmd[5]

    def test_docker_desktop_host_mnt_sources_are_this_workspace(self, ws, monkeypatch):
        """Docker Desktop on macOS reports bind sources as /host_mnt/Users/..."""
        docker = FakeDocker(mount_source=f"/host_mnt{ws}")

        result = _compile(monkeypatch, docker)

        assert result.exit_code == 0, result.output + result.stderr
        assert docker.execs[0][5].startswith("cd /workspace/test_app && ")

    def test_a_host_mnt_path_that_is_not_here_is_still_another_workspace(
        self, ws, monkeypatch
    ):
        docker = FakeDocker(mount_source="/host_mnt/Users/someone/e2e/splent_workspace")

        result = _compile(monkeypatch, docker)

        assert result.exit_code != 0
        message = result.output + result.stderr
        assert "/host_mnt/Users/someone/e2e/splent_workspace" in message
        assert docker.execs == []

    def test_a_container_running_another_workspace_is_refused(self, ws, monkeypatch):
        """The tutorial e2e runs my_first_app_web on a workspace of its own."""
        docker = FakeDocker(mount_source="/Users/someone/e2e/splent_workspace")

        result = _compile(monkeypatch, docker)

        assert result.exit_code != 0
        message = result.output + result.stderr
        assert "/Users/someone/e2e/splent_workspace" in message
        assert docker.execs == []

    def test_no_web_container_is_still_reported(self, ws, monkeypatch):
        docker = FakeDocker(web=None)

        result = _compile(monkeypatch, docker)

        assert result.exit_code != 0
        assert "No running container found for test_app (dev)" in (
            result.output + result.stderr
        )

    def test_inside_the_cli_container_nothing_changes(self, ws, monkeypatch):
        """There compose loads the file, and both containers mount the
        workspace at the same path, so paths are used as they are."""
        monkeypatch.setattr(fc, "_on_host", lambda: False)
        docker = FakeDocker(compose_works=True, mount_source="/elsewhere")

        result = _compile(monkeypatch, docker)

        assert result.exit_code == 0, result.output + result.stderr
        assert docker.execs[0][5].startswith(f"cd {ws}/test_app && ")
        assert not [c for c in docker.calls if c[:2] == ["docker", "ps"]]


class TestTheExecUser:
    def test_webpack_runs_as_the_workspaces_owner(self, ws, monkeypatch):
        """An exec runs as root in a development image, and the files
        webpack created in assets/dist (a release's .LICENSE.txt) stayed
        root's in the working copy."""
        monkeypatch.setattr(fc, "_on_host", lambda: False)
        seen = []
        monkeypatch.setattr(
            feature_test,
            "workspace_user",
            lambda container: seen.append(container) or ["-u", "1000:1000"],
        )
        docker = FakeDocker(compose_works=True, mount_source="/elsewhere")

        result = _compile(monkeypatch, docker)

        assert result.exit_code == 0, result.output + result.stderr
        assert seen == ["web1"]
        assert docker.execs[0][:6] == [
            "docker",
            "exec",
            "-u",
            "1000:1000",
            "web1",
            "bash",
        ]


def _release_ws(tmp_path, monkeypatch, *, webpack=True, tracked=()):
    """A product and a git working copy of FEATURE, assets/dist gitignored
    as the feature template ignores it, with *tracked* files in it."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    feat = tmp_path / FEATURE
    assets = feat / "src" / "splent_io" / FEATURE / "assets"
    (assets / "dist").mkdir(parents=True)
    if webpack:
        (assets / "js").mkdir()
        (assets / "js" / "webpack.config.js").write_text("module.exports = {};\n")
    (feat / "pyproject.toml").write_text(
        f'[project]\nname = "{FEATURE}"\nversion = "0.0.1"\n[tool.splent.contract]\n'
    )
    (feat / ".gitignore").write_text("src/*/*/assets/dist/\n")
    for name in tracked:
        (assets / "dist" / name).write_text(f"old {name}\n")
    for key, value in (
        ("GIT_AUTHOR_NAME", "t"),
        ("GIT_AUTHOR_EMAIL", "t@example.com"),
        ("GIT_COMMITTER_NAME", "t"),
        ("GIT_COMMITTER_EMAIL", "t@example.com"),
        ("GIT_CONFIG_COUNT", "1"),
        ("GIT_CONFIG_KEY_0", "commit.gpgsign"),
        ("GIT_CONFIG_VALUE_0", "false"),
    ):
        monkeypatch.setenv(key, value)
    subprocess.run(["git", "init", "-q"], cwd=feat, check=True)
    subprocess.run(["git", "add", "-A"], cwd=feat, check=True)
    for name in tracked:
        subprocess.run(
            ["git", "add", "-f", str(assets / "dist" / name)], cwd=feat, check=True
        )
    subprocess.run(["git", "commit", "-q", "-m", "start"], cwd=feat, check=True)
    return feat, assets / "dist"


def _compiled(writes=None, returncode=0, stdout="", stderr=""):
    """subprocess.run standing in for feature:compile --release: it writes
    *writes* into assets/dist (emptied first, as --output-clean does)."""
    seen = []

    def fake_run(cmd, **kwargs):
        if cmd[:3] != [sys.executable, "-m", "splent_cli"]:
            return real_run(cmd, **kwargs)
        seen.append(cmd)
        if writes is not None:
            dist, files = writes
            for old in dist.iterdir():
                old.unlink()
            for name, text in files.items():
                (dist / name).write_text(text)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    return fake_run, seen


real_run = subprocess.run


class TestReleaseBundleStep:
    def test_it_runs_this_same_cli_with_the_release_build(self, tmp_path, monkeypatch):
        feat, dist = _release_ws(tmp_path, monkeypatch)
        fake_run, seen = _compiled((dist, {"editions.bundle.js": "built\n"}))
        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        built = fr._build_bundle(str(feat), "splent_io", FEATURE)

        assert seen == [
            [
                sys.executable,
                "-m",
                "splent_cli",
                "feature:compile",
                f"splent_io/{FEATURE}",
                "--release",
            ]
        ]
        path = f"src/splent_io/{FEATURE}/assets/dist/editions.bundle.js"
        assert list(built) == [path]

    def test_a_feature_without_webpack_has_no_bundle(self, tmp_path, monkeypatch):
        feat, _ = _release_ws(tmp_path, monkeypatch, webpack=False)
        fake_run, seen = _compiled()
        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        assert fr._build_bundle(str(feat), "splent_io", FEATURE) is None
        assert seen == []

    @pytest.mark.parametrize(
        "outcome, said",
        [
            (
                dict(returncode=1, stdout="ERROR in ./scripts.js"),
                "ERROR in ./scripts.js",
            ),
            (dict(returncode=0), "webpack wrote no bundle"),
        ],
    )
    def test_a_build_that_fails_or_writes_nothing_stops_the_release(
        self, tmp_path, monkeypatch, capsys, outcome, said
    ):
        """It used to be a skip, and the package shipped whatever bundle the
        working tree had."""
        feat, dist = _release_ws(tmp_path, monkeypatch, tracked=["stale.bundle.js"])
        fake_run, _ = _compiled((dist, {}), **outcome)
        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc:
            fr._build_bundle(str(feat), "splent_io", FEATURE)

        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert said in out
        assert "No version bump, no commit, no tag, no release." in out

    def test_a_cli_that_cannot_start_stops_the_release(
        self, tmp_path, monkeypatch, capsys
    ):
        feat, _ = _release_ws(tmp_path, monkeypatch)

        def fake_run(cmd, **kwargs):
            raise OSError("no such interpreter")

        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        with pytest.raises(SystemExit):
            fr._build_bundle(str(feat), "splent_io", FEATURE)

        assert "no such interpreter" in capsys.readouterr().out

    def _release(self, feat, monkeypatch, between=None):
        """feature:release with a pipeline that runs the hooks in the real
        order and commits locally as the real one does."""
        from splent_cli.commands.feature import feature_contract
        from splent_cli.services import release

        order = []

        def pipeline(name, path, version, **kw):
            kw["build_hook"](path, version.lstrip("v"))
            order.append("tests")
            if between:
                between()
            kw["pre_commit_hook"](path, version.lstrip("v"))
            release.commit_locally(path, version, subject=f"release {name}")
            order.append("commit")

        monkeypatch.setattr(release, "run_release_pipeline", pipeline)
        monkeypatch.setattr(release, "confirm_single_channel", lambda *a, **k: None)
        monkeypatch.setattr(release, "get_repo_from_path", lambda path: None)
        monkeypatch.setattr(fr, "_origin_or", lambda path, org, repo: (org, repo))
        monkeypatch.setattr(feature_contract, "update_contract", lambda *a: None)
        monkeypatch.setattr(fr, "create_versioned_snapshot", lambda *a, **k: None)
        result = CliRunner(mix_stderr=False).invoke(
            fr.feature_release, [FEATURE, "v1.0.0"]
        )
        return result, order

    def _committed(self, feat):
        return real_run(
            ["git", "ls-tree", "-r", "--name-only", "HEAD"],
            cwd=feat,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()

    def test_the_release_commit_carries_the_bundle_built(self, tmp_path, monkeypatch):
        """assets/dist is gitignored, so the tags carried no bundle, and a
        snapshot or a git+ install of them had none to serve. A file the
        build no longer writes leaves the commit with it."""
        feat, dist = _release_ws(
            tmp_path, monkeypatch, tracked=["editions.bundle.js", "editions.js.map"]
        )
        fake_run, _ = _compiled(
            (
                dist,
                {
                    "editions.bundle.js": "production bundle\n",
                    "editions.bundle.js.LICENSE.txt": "MIT\n",
                },
            )
        )
        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        result, order = self._release(feat, monkeypatch)

        assert result.exit_code == 0, result.output + result.stderr
        prefix = f"src/splent_io/{FEATURE}/assets/dist/"
        committed = [p for p in self._committed(feat) if p.startswith(prefix)]
        assert committed == [
            prefix + "editions.bundle.js",
            prefix + "editions.bundle.js.LICENSE.txt",
        ]
        shown = real_run(
            ["git", "show", f"HEAD:{prefix}editions.bundle.js"],
            cwd=feat,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert shown == "production bundle\n"
        assert order == ["tests", "commit"]

    def test_a_bundle_rewritten_after_the_build_stops_the_commit(
        self, tmp_path, monkeypatch
    ):
        feat, dist = _release_ws(tmp_path, monkeypatch)
        fake_run, _ = _compiled((dist, {"editions.bundle.js": "production\n"}))
        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        def watch_build():
            (dist / "editions.bundle.js").write_text("development\n")

        result, order = self._release(feat, monkeypatch, between=watch_build)

        assert result.exit_code == 1
        assert "assets/dist changed after the release built it" in result.output
        assert order == ["tests"]
        prefix = f"src/splent_io/{FEATURE}/assets/dist/"
        assert not [p for p in self._committed(feat) if p.startswith(prefix)]


class TestReleaseRehearsal:
    """feature:release --dry-run says when the real run would stop for want
    of a bundle, and builds nothing (the build rewrites assets/dist)."""

    def _check(self, tmp_path, monkeypatch, *, webpack=True, product="test_app"):
        from splent_cli.services import release_dry_run

        feat, _ = _release_ws(tmp_path, monkeypatch, webpack=webpack)
        r = release_dry_run.Rehearsal()
        builds = release_dry_run._check_bundle(
            r,
            feature_path=str(feat),
            namespace="splent_io",
            feature_name=FEATURE,
            workspace=str(tmp_path),
            product=product,
        )
        return builds, r

    def test_a_feature_without_webpack_has_nothing_to_rehearse(
        self, tmp_path, monkeypatch
    ):
        builds, r = self._check(tmp_path, monkeypatch, webpack=False)

        assert builds is False
        assert r.blockers == []

    def test_a_running_web_container_is_enough(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(
            fc, "webpack_container", lambda product, env, ws: ("web1", ws)
        )

        builds, r = self._check(tmp_path, monkeypatch)

        assert builds is True
        assert r.blockers == []
        assert "can build it in production mode" in capsys.readouterr().out

    def test_no_container_to_build_in_blocks_the_release(
        self, tmp_path, monkeypatch, capsys
    ):
        import click

        def nowhere(product, env, ws):
            raise click.ClickException("No running container found for test_app (dev).")

        monkeypatch.setattr(fc, "webpack_container", nowhere)

        builds, r = self._check(tmp_path, monkeypatch)

        assert builds is True
        assert r.blockers == [
            "the frontend bundle cannot be built, and the release ships it"
        ]
        assert "No running container found" in capsys.readouterr().out

    def test_no_product_blocks_the_release(self, tmp_path, monkeypatch):
        builds, r = self._check(tmp_path, monkeypatch, product=None)

        assert builds is True
        assert len(r.blockers) == 1
