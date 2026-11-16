"""A test run in the product's container runs as the workspace's owner.

feature:test, product:test and the release gate run pytest with a docker
exec into <product>_web, and an exec runs as the image's user: root, in a
development image. The bytecode, the .pytest_cache and whatever the tests
left in the working copies stayed root's, and the next release of the
feature (recaptcha, cloudflare) could not rewrite them.
"""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from splent_cli.commands.feature import feature_test
from splent_cli.services import web_container

needs_bash = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
needs_flock = pytest.mark.skipif(
    not shutil.which("flock"), reason="needs flock, which the containers have"
)


@pytest.fixture
def owned(monkeypatch):
    """A workspace uid 1000 owns, and the getent answers asked."""
    monkeypatch.setattr(feature_test.context, "require_app", lambda: "app")
    # workspace_user lives in services/web_container.py, which the commands
    # that delegate to the product's container share.
    monkeypatch.setattr(web_container, "_workspace_owner", lambda: (1000, 1000))
    answers = {}
    asked = []

    def fake_run(cmd, **kwargs):
        asked.append(cmd)
        if cmd[-3:-1] == ["getent", "passwd"]:
            rc, out = answers.get("getent", (2, ""))
            return SimpleNamespace(returncode=rc, stdout=out)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(feature_test, "run", fake_run)
    monkeypatch.setattr(web_container, "run", fake_run)
    return SimpleNamespace(answers=answers, asked=asked)


def test_an_account_of_the_image_is_used_with_its_home(owned):
    owned.answers["getent"] = (0, "splent:x:1000:1000::/home/splent:/bin/bash\n")

    assert feature_test.workspace_user("app_web") == ["-u", "1000:1000"]
    assert owned.asked == [["docker", "exec", "app_web", "getent", "passwd", "1000"]]


def test_a_uid_the_image_has_no_account_for_gets_a_name_and_a_home(owned, monkeypatch):
    """getpass.getuser(), which pymysql asks, fails on a uid without an
    account unless USER or LOGNAME names it."""
    monkeypatch.setattr(web_container, "_account_name", lambda uid: "splent")

    assert feature_test.workspace_user("app_web") == [
        "-u",
        "1000:1000",
        "-e",
        "HOME=/tmp/splent-home-1000",
        "-e",
        "USER=splent",
        "-e",
        "LOGNAME=splent",
    ]


def test_a_uid_this_machine_has_no_name_for_is_splent():
    assert feature_test._account_name(987654) == "splent"


def test_a_container_that_cannot_answer_keeps_its_user(owned):
    owned.answers["getent"] = (126, "")

    assert feature_test.workspace_user("app_web") == []


def test_a_workspace_root_owns_runs_as_root(owned, monkeypatch):
    monkeypatch.setattr(web_container, "_workspace_owner", lambda: (0, 0))

    assert feature_test.workspace_user("app_web") == []
    assert owned.asked == []


def test_the_owner_is_the_workspace_directorys(workspace):
    st = workspace.stat()

    assert feature_test._workspace_owner() == (st.st_uid, st.st_gid)


def test_the_test_exec_runs_as_the_owner(owned, monkeypatch):
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)

    assert feature_test.run_tests_in_web_container("app", ["feature:test"]) == 0

    cmd = owned.asked[-1]
    assert cmd[:4] == ["docker", "exec", "-i", "-u"]
    assert cmd[4] == "1000:1000"
    assert cmd[cmd.index("app_web") - 4 : cmd.index("app_web")] == [
        "-e",
        "SPLENT_APP=app",
        "-e",
        "SPLENT_APP_DIR=app",
    ]


def _run_tied(script):
    """Run ``script`` the way the CLI does: with its stdin open until it ends.

    A closed stdin is how the script learns the CLI went, so passing
    input="" stopped the run with TERM (143) whenever the machine was slow
    enough for the watcher to beat the command, as under a release gate.
    """
    proc = subprocess.Popen(["bash", "-c", script], stdin=subprocess.PIPE, text=True)
    try:
        return proc.wait(timeout=60)
    finally:
        proc.stdin.close()


@needs_bash
def test_a_lock_another_user_created_is_still_shared(tmp_path):
    """The lock a run as root left (0644, root's) is opened for reading."""
    lock = tmp_path / "lock"
    lock.write_text("")
    lock.chmod(0o444)
    marker = tmp_path / "ran"

    script = feature_test._tied_to_the_cli(f"touch {marker}", lock=str(lock))
    rc = _run_tied(script)

    assert rc == 0
    assert marker.exists()
    assert os.stat(lock).st_mode & 0o777 == 0o444


@needs_bash
@needs_flock
def test_the_lock_is_created_when_missing(tmp_path):
    lock = tmp_path / "lock"
    marker = tmp_path / "ran"

    script = feature_test._tied_to_the_cli(f"touch {marker}", lock=str(lock))
    rc = _run_tied(script)

    assert rc == 0
    assert lock.exists() and marker.exists()
