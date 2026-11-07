"""
Tests for the hardened hot-reload helpers in
``splent_cli.utils.feature_utils``: ``hot_reinstall`` and ``hot_uninstall``.

Hardened behaviors (covered first):
  * A non-zero ``docker exec`` (pip install/uninstall) return code is surfaced
    as ``SystemExit`` with a clean red message — NOT silently ignored.
  * A non-zero ``docker exec`` for the post-install ``touch`` warns (yellow)
    but does not abort.
  * When no compose file is resolved, the helper WARNS and returns (skips)
    instead of touching docker at all.
  * When no main container is found, the helper WARNS and returns (skips)
    instead of touching docker at all.

No real docker/network: the only boundary that shells out is
``splent_cli.utils.proc.subprocess.run`` (feature_utils calls ``proc.run``
with ``check=False``), and ``compose.resolve_file`` / ``find_main_container``
are mocked.
"""

import subprocess
from types import SimpleNamespace

import pytest

from splent_cli.utils import feature_utils


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["docker"], returncode=returncode, stdout=stdout, stderr=stderr
    )


@pytest.fixture(autouse=True)
def workspace_owner(monkeypatch):
    """The workspace belongs to uid 1000, as a developer's does."""
    from splent_cli.services import context

    owner = SimpleNamespace(st_uid=1000, st_gid=1000)
    monkeypatch.setattr(
        context,
        "workspace_in_reach",
        lambda: SimpleNamespace(stat=lambda: owner),
    )
    return owner


@pytest.fixture
def fake_compose(monkeypatch):
    """Patch the compose service so a compose file + container are 'found'.

    feature_utils imports compose lazily (``from splent_cli.services import
    compose``) so patching the attributes on the service module is what the
    function sees at call time.
    """
    from splent_cli.services import compose

    monkeypatch.setattr(
        compose, "resolve_file", lambda *a, **k: "/p/docker/compose.dev.yml"
    )
    monkeypatch.setattr(compose, "project_name", lambda *a, **k: "proj_dev")
    monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: "cid123")
    return compose


# --------------------------------------------------------------------------- #
# Hardened: non-zero docker exec (pip) is surfaced, not swallowed
# --------------------------------------------------------------------------- #


class TestPipFailureSurfaced:
    def test_reinstall_pip_failure_raises_system_exit(
        self, monkeypatch, capsys, fake_compose
    ):
        # First docker exec (pip install) fails.
        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(cmd)
            return _completed(returncode=2, stderr="boom: could not install")

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        with pytest.raises(SystemExit) as exc:
            feature_utils.hot_reinstall("/p", "/workspace/splent_feature_auth", "auth")
        assert exc.value.code == 1

        out = capsys.readouterr().out
        # Failure surfaced with the exit code and the captured detail.
        assert "failed" in out
        assert "exit 2" in out
        assert "boom: could not install" in out
        # No raw traceback / CalledProcessError leaked.
        assert "Traceback" not in out
        assert "CalledProcessError" not in out
        # It must NOT have proceeded to the touch step after pip failed.
        assert len(calls) == 1

    def test_uninstall_pip_failure_raises_system_exit(
        self, monkeypatch, capsys, fake_compose
    ):
        def fake_run(cmd, *args, **kwargs):
            return _completed(returncode=3, stderr="cannot uninstall")

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        with pytest.raises(SystemExit) as exc:
            feature_utils.hot_uninstall("/p", "splent_feature_auth")
        assert exc.value.code == 1

        out = capsys.readouterr().out
        assert "failed" in out
        assert "exit 3" in out
        assert "cannot uninstall" in out
        assert "Traceback" not in out

    def test_reinstall_pip_failure_with_only_stdout_detail(
        self, monkeypatch, capsys, fake_compose
    ):
        # Detail can come from stdout when stderr is empty.
        def fake_run(cmd, *args, **kwargs):
            return _completed(returncode=1, stdout="stdout detail here", stderr="")

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        with pytest.raises(SystemExit):
            feature_utils.hot_reinstall("/p", "/workspace/x", "x")

        out = capsys.readouterr().out
        assert "stdout detail here" in out


# --------------------------------------------------------------------------- #
# Hardened: post-install touch failure warns but does not abort
# --------------------------------------------------------------------------- #


class TestTouchFailureWarnsButContinues:
    def test_reinstall_touch_failure_warns_no_raise(
        self, monkeypatch, capsys, fake_compose
    ):
        # pip ok (rc 0), handing its files back ok, touch fails (rc 1).
        rcs = iter([0, 0, 1])

        def fake_run(cmd, *args, **kwargs):
            return _completed(returncode=next(rcs), stderr="touch: no such file")

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        # Must NOT raise: a touch failure only warns.
        feature_utils.hot_reinstall("/p", "/workspace/x", "x")

        out = capsys.readouterr().out
        assert "could not touch" in out
        assert "restart the web container manually" in out
        assert "Traceback" not in out

    def test_uninstall_touch_failure_warns_no_raise(
        self, monkeypatch, capsys, fake_compose
    ):
        rcs = iter([0, 5])

        def fake_run(cmd, *args, **kwargs):
            return _completed(returncode=next(rcs))

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        feature_utils.hot_uninstall("/p", "splent_feature_auth")

        out = capsys.readouterr().out
        assert "could not touch" in out
        assert "Traceback" not in out


# --------------------------------------------------------------------------- #
# Hardened: missing compose file / container WARN rather than silently return
# --------------------------------------------------------------------------- #


class TestMissingComposeWarns:
    def test_reinstall_no_compose_file_warns_and_skips_docker(
        self, monkeypatch, capsys
    ):
        from splent_cli.services import compose

        monkeypatch.setattr(compose, "resolve_file", lambda *a, **k: None)

        # Guard: docker boundary must never be hit when there is no compose file.
        def boom(*a, **k):  # pragma: no cover - asserts it is not called
            raise AssertionError("subprocess.run should not be called")

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", boom)

        feature_utils.hot_reinstall("/some/myproduct", "/workspace/x", "x")

        out = capsys.readouterr().out
        assert "no compose file" in out
        assert "myproduct" in out
        assert "skipping" in out

    def test_uninstall_no_compose_file_warns_and_skips_docker(
        self, monkeypatch, capsys
    ):
        from splent_cli.services import compose

        monkeypatch.setattr(compose, "resolve_file", lambda *a, **k: None)
        monkeypatch.setattr(
            "splent_cli.utils.proc.subprocess.run",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("docker should not run")
            ),
        )

        feature_utils.hot_uninstall("/some/myproduct", "splent_feature_auth")

        out = capsys.readouterr().out
        assert "no compose file" in out
        assert "skipping" in out


class TestMissingContainerWarns:
    def test_reinstall_no_container_warns_and_skips_docker(self, monkeypatch, capsys):
        from splent_cli.services import compose

        monkeypatch.setattr(
            compose, "resolve_file", lambda *a, **k: "/p/docker/compose.yml"
        )
        monkeypatch.setattr(compose, "project_name", lambda *a, **k: "proj")
        monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)
        monkeypatch.setattr(
            "splent_cli.utils.proc.subprocess.run",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("docker should not run")
            ),
        )

        feature_utils.hot_reinstall("/some/myproduct", "/workspace/x", "x")

        out = capsys.readouterr().out
        assert "not running" in out
        assert "skipping" in out

    def test_uninstall_no_container_warns_and_skips_docker(self, monkeypatch, capsys):
        from splent_cli.services import compose

        monkeypatch.setattr(
            compose, "resolve_file", lambda *a, **k: "/p/docker/compose.yml"
        )
        monkeypatch.setattr(compose, "project_name", lambda *a, **k: "proj")
        monkeypatch.setattr(compose, "find_main_container", lambda *a, **k: None)
        monkeypatch.setattr(
            "splent_cli.utils.proc.subprocess.run",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("docker should not run")
            ),
        )

        feature_utils.hot_uninstall("/some/myproduct", "splent_feature_auth")

        out = capsys.readouterr().out
        assert "not running" in out
        assert "skipping" in out


# --------------------------------------------------------------------------- #
# Happy paths
# --------------------------------------------------------------------------- #


class TestHappyPath:
    def test_reinstall_success_runs_pip_then_touch(
        self, monkeypatch, capsys, fake_compose
    ):
        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(cmd)
            return _completed(returncode=0)

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        feature_utils.hot_reinstall(
            "/some/myproduct", "/workspace/splent_feature_auth", "auth"
        )

        # Three docker exec invocations: pip install, handing what it wrote
        # back to the workspace's owner, then touch.
        assert len(calls) == 3
        pip_call, owner_call, touch_call = calls
        assert pip_call[:5] == ["docker", "exec", "cid123", "pip", "install"]
        assert pip_call[-2:] == ["-e", "/workspace/splent_feature_auth"]
        assert owner_call == [
            "docker",
            "exec",
            "cid123",
            "find",
            "-H",
            "/workspace/splent_feature_auth",
            "-user",
            "0",
            "-exec",
            "chown",
            "-h",
            "1000:1000",
            "{}",
            "+",
        ]
        # touch targets the product's __init__.py to trigger reload.
        assert touch_call == [
            "docker",
            "exec",
            "cid123",
            "touch",
            "/workspace/myproduct/src/myproduct/__init__.py",
        ]

        out = capsys.readouterr().out
        assert "reinstalling in web container" in out
        assert "Traceback" not in out

    def test_uninstall_success_runs_pip_uninstall_then_touch(
        self, monkeypatch, capsys, fake_compose
    ):
        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(cmd)
            return _completed(returncode=0)

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)

        feature_utils.hot_uninstall("/some/myproduct", "splent_feature_auth")

        assert len(calls) == 2
        pip_call, touch_call = calls
        assert pip_call[3:5] == ["pip", "uninstall"]
        assert pip_call[-1] == "splent_feature_auth"
        assert touch_call[3] == "touch"

        out = capsys.readouterr().out
        assert "uninstalling from web container" in out
        assert "Traceback" not in out


# --------------------------------------------------------------------------- #
# What pip writes into the source is the workspace owner's
# --------------------------------------------------------------------------- #


class TestPipWritesAreHandedBack:
    """pip install -e writes the egg-info into the snapshot or working copy
    it installs from, as root, the image's user, and the owner then could
    not release the feature or remove the snapshot. pip stays root (the
    image's site-packages are root's), what it wrote is handed back."""

    def _run(self, monkeypatch, rcs, mounts="", stderr="chown: denied"):
        calls = []
        codes = iter(rcs)

        def fake_run(cmd, *args, **kwargs):
            calls.append(cmd)
            if cmd[-1] == "/proc/mounts":
                return _completed(stdout=mounts)
            return _completed(returncode=next(codes), stderr=stderr)

        monkeypatch.setattr("splent_cli.utils.proc.subprocess.run", fake_run)
        feature_utils.hot_reinstall("/p", "/workspace/x", "x")
        return calls

    def test_pip_itself_still_runs_as_the_images_user(self, monkeypatch, fake_compose):
        calls = self._run(monkeypatch, [0, 0, 0])

        assert "-u" not in calls[0]

    def test_a_failure_to_hand_back_only_warns(self, monkeypatch, capsys, fake_compose):
        calls = self._run(monkeypatch, [0, 1, 0])

        assert len(calls) == 4  # pip, chown, the mounts, touch
        out = capsys.readouterr().out
        assert "stay root's" in out
        assert "chown: denied" in out

    def test_a_long_refusal_is_summed_up(self, monkeypatch, capsys, fake_compose):
        many = "\n".join(f"chown: f{i}: denied" for i in range(4405))
        self._run(monkeypatch, [0, 1, 0], stderr=many)

        out = capsys.readouterr().out
        assert "chown: f0: denied" in out
        assert "f1:" not in out
        assert "4404 more like it" in out

    def test_a_mount_the_host_owns_stays_quiet(self, monkeypatch, capsys, fake_compose):
        mounts = (
            "overlay / overlay rw 0 0\n"
            "/run/host_mark/Users /workspace fakeowner rw,fakeowner 0 0\n"
        )
        self._run(monkeypatch, [0, 1, 0], mounts=mounts)

        assert "stay root's" not in capsys.readouterr().out

    def test_the_deepest_mount_decides(self, monkeypatch):
        mounts = (
            "/run/host_mark/Users /workspace fakeowner rw 0 0\n"
            "/dev/vda1 /workspace/x ext4 rw 0 0\n"
            "/dev/vda2 /workspace/xy ext4 rw 0 0\n"
        )
        monkeypatch.setattr(
            "splent_cli.utils.proc.subprocess.run",
            lambda cmd, *a, **k: _completed(stdout=mounts),
        )
        assert feature_utils._mount_type("c", "/workspace/x/src") == "ext4"
        assert feature_utils._mount_type("c", "/workspace/xz") == "fakeowner"

    def test_a_workspace_root_owns_is_left_alone(
        self, monkeypatch, fake_compose, workspace_owner
    ):
        monkeypatch.setattr(workspace_owner, "st_uid", 0)

        calls = self._run(monkeypatch, [0, 0])

        assert [c[3] for c in calls] == ["pip", "touch"]
