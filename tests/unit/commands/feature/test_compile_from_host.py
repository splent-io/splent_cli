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


class TestReleaseCompileStep:
    def test_it_runs_this_same_cli_and_reports_a_skip(self, monkeypatch):
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: boom")

        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        fr._compile_before_release(FEATURE)

        assert seen["cmd"] == [
            sys.executable,
            "-m",
            "splent_cli",
            "feature:compile",
            FEATURE,
        ]

    def test_a_cli_that_cannot_start_is_a_skip_not_a_crash(self, monkeypatch, capsys):
        def fake_run(cmd, **kwargs):
            raise OSError("no such interpreter")

        monkeypatch.setattr(fr.subprocess, "run", fake_run)

        fr._compile_before_release(FEATURE)

        assert "compile  skipped" in capsys.readouterr().out

    def test_assets_are_compiled_before_the_package_is_built(
        self, tmp_path, monkeypatch
    ):
        """The wheel ships assets/dist, so compiling after the upload left the
        published package with whatever bundle the working tree had."""
        from splent_cli.commands.feature import feature_contract
        from splent_cli.services import release

        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        (tmp_path / "test_app").mkdir()
        feat = tmp_path / FEATURE
        feat.mkdir()
        (feat / "pyproject.toml").write_text(
            f'[project]\nname = "{FEATURE}"\nversion = "0.0.1"\n'
        )
        order: list[str] = []

        def pipeline(name, path, version, **kw):
            kw["pre_commit_hook"](path, version.lstrip("v"))
            order.append("build and upload")
            kw["post_pypi_hook"](path, version.lstrip("v"))

        monkeypatch.setattr(release, "run_release_pipeline", pipeline)
        monkeypatch.setattr(release, "confirm_single_channel", lambda *a, **k: None)
        monkeypatch.setattr(release, "get_repo_from_path", lambda path: None)
        monkeypatch.setattr(fr, "_origin_or", lambda path, org, repo: (org, repo))
        monkeypatch.setattr(feature_contract, "update_contract", lambda *a: None)
        monkeypatch.setattr(
            fr, "_compile_before_release", lambda name: order.append("compile")
        )
        monkeypatch.setattr(fr, "create_versioned_snapshot", lambda *a, **k: None)

        result = CliRunner(mix_stderr=False).invoke(
            fr.feature_release, [FEATURE, "v1.0.0"]
        )

        assert result.exit_code == 0, result.output + result.stderr
        assert order == ["compile", "build and upload"]

    def test_a_tracked_bundle_goes_into_the_release_commit(self, tmp_path, monkeypatch):
        """auth tracks assets/dist in git. The compile now runs before the
        local release commit, which stages everything, so the commit carries
        the bundle just built, the same one the wheel ships."""
        from splent_cli.commands.feature import feature_contract
        from splent_cli.services import release

        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        (tmp_path / "test_app").mkdir()
        feat = tmp_path / FEATURE
        dist = feat / "src" / "splent_io" / FEATURE / "assets" / "dist"
        dist.mkdir(parents=True)
        bundle = dist / "editions.bundle.js"
        bundle.write_text("old bundle\n")
        (feat / "pyproject.toml").write_text(
            f'[project]\nname = "{FEATURE}"\nversion = "0.0.1"\n'
        )
        git = [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
        ]
        subprocess.run([*git, "init", "-q"], cwd=feat, check=True)
        subprocess.run([*git, "add", "-A"], cwd=feat, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "start"], cwd=feat, check=True)
        monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
        monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
        monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
        monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")

        def pipeline(name, path, version, **kw):
            kw["pre_commit_hook"](path, version.lstrip("v"))
            release.commit_locally(path, version, subject=f"release {name}")

        monkeypatch.setattr(release, "run_release_pipeline", pipeline)
        monkeypatch.setattr(release, "confirm_single_channel", lambda *a, **k: None)
        monkeypatch.setattr(release, "get_repo_from_path", lambda path: None)
        monkeypatch.setattr(fr, "_origin_or", lambda path, org, repo: (org, repo))
        monkeypatch.setattr(feature_contract, "update_contract", lambda *a: None)
        monkeypatch.setattr(
            fr,
            "_compile_before_release",
            lambda name: bundle.write_text("fresh bundle\n"),
        )

        result = CliRunner(mix_stderr=False).invoke(
            fr.feature_release, [FEATURE, "v1.0.0"]
        )

        assert result.exit_code == 0, result.output + result.stderr
        committed = subprocess.run(
            ["git", "show", f"HEAD:{bundle.relative_to(feat).as_posix()}"],
            cwd=feat,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert committed == "fresh bundle\n"
