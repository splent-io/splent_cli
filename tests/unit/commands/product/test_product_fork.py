"""product:fork leaves a fork that cannot publish over the original."""

import subprocess

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_fork import product_fork
from splent_cli.services import registry, remote

APP = "shop_app"
HOST = "git.splent.io"


def git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def ws(tmp_path, monkeypatch):
    for name in ("GITHUB_TOKEN", "GITHUB_USER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPLENT_FORGE_HOST", HOST)
    monkeypatch.setattr("splent_cli.services.forking.time.sleep", lambda *_: None)
    source = tmp_path / "source"
    (source / "deploy").mkdir(parents=True)
    image = f"{HOST}/splent-io/{APP}:stable"
    (source / "deploy/docker-compose.yml").write_text(
        f"image: ${{SPLENT_IMAGE:-{image}}}\n"
        f"other: {HOST}/splent-io/splent_gateway:stable\n"
    )
    (source / "deploy/.env.example").write_text(f"SPLENT_IMAGE={image}\n")
    (source / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n[tool.splent]\nfeatures = []\n\n'
        '[tool.splent.release]\nchannels = ["forge", "docker"]\n\n'
        "[tool.splent.release.source_mirror]\n"
        'url = "https://github.com/lab/shop"\nbranches = ["main"]\n'
    )
    git(source, "init", "-q", "-b", "main")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "one")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("WORKING_DIR", str(workspace))
    monkeypatch.setattr(
        registry, "create_fork", lambda *a, **k: {"owner": {"login": "Ana"}}
    )
    monkeypatch.setattr(registry, "fetch_repo", lambda *a, **k: {"name": APP})
    monkeypatch.setattr(remote.Account, "token", property(lambda self: "tok"))
    monkeypatch.setattr(remote.Account, "user", property(lambda self: "Ana"))

    def clone(self, dest, rev=None, depth=1):
        assert depth is None, "the fork needs the history to merge the original"
        git(workspace, "clone", "-q", str(source), dest)
        return remote.CLONE_SUCCESS, "", ""

    monkeypatch.setattr(remote.Repository, "clone", clone)
    return workspace


def run(*args):
    result = CliRunner(mix_stderr=False).invoke(product_fork, list(args))
    return result.exit_code, result.output + (result.stderr or "")


def test_the_fork_runs_and_publishes_its_own_images(ws):
    code, out = run(APP)

    assert code == 0, out
    compose = (ws / APP / "deploy/docker-compose.yml").read_text()
    assert f"{HOST}/ana/{APP}:stable" in compose
    assert f"splent-io/{APP}" not in compose
    assert f"{HOST}/splent-io/splent_gateway:stable" in compose
    assert (
        ws / APP / "deploy/.env.example"
    ).read_text() == f"SPLENT_IMAGE={HOST}/ana/{APP}:stable\n"
    pyproject = (ws / APP / "pyproject.toml").read_text()
    assert "source_mirror" not in pyproject
    assert 'channels = ["forge", "docker"]' in pyproject


def test_a_fork_of_a_copy_on_another_host_runs_its_own_images(ws):
    # The files of a copy on GitHub name the images of the forge it is copied
    # from. The fork kept them, and its server ran the original's releases.
    code, out = run(f"github.com/splent-io/{APP}")

    assert code == 0, out
    compose = (ws / APP / "deploy/docker-compose.yml").read_text()
    assert f":-ghcr.io/ana/{APP}:stable" in compose
    assert f"{HOST}/splent-io/splent_gateway:stable" in compose
    assert (
        ws / APP / "deploy/.env.example"
    ).read_text() == f"SPLENT_IMAGE=ghcr.io/ana/{APP}:stable\n"


def test_an_organization_receives_the_fork(ws, monkeypatch):
    asked = {}

    def create_fork(*args, **kwargs):
        asked.update(kwargs)
        return {"owner": {"login": kwargs["into"]}}

    monkeypatch.setattr(registry, "create_fork", create_fork)

    code, out = run(f"github.com/splent-io/{APP}", "--org", "my-team")

    assert code == 0, out
    assert asked == {"into": "my-team"}
    assert (
        f"ghcr.io/my-team/{APP}:stable"
        in (ws / APP / "deploy/.env.example").read_text()
    )


def test_it_says_the_branch_the_original_uses(ws, tmp_path):
    git(tmp_path / "source", "branch", "-m", "main", "master")

    code, out = run(APP)

    assert code == 0, out
    assert "git merge upstream/master" in out


def test_the_original_is_a_remote(ws):
    run(APP)

    url = subprocess.run(
        ["git", "remote", "get-url", "upstream"],
        cwd=ws / APP,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert url == f"https://{HOST}/splent-io/{APP}.git"


def test_it_never_clones_over_a_folder(ws, monkeypatch):
    (ws / APP).mkdir()
    monkeypatch.setattr(
        registry, "create_fork", lambda *a, **k: pytest.fail("forked anyway")
    )

    code, out = run(APP)

    assert code == 1
    assert "--as" in out


def test_another_folder(ws):
    code, out = run(f"other-lab/{APP}", "--as", "mine")

    assert code == 0, out
    assert (ws / "mine/pyproject.toml").is_file()


def test_a_folder_is_not_a_path(ws):
    assert run(APP, "--as", "../out")[0] == 1


def test_it_waits_until_the_fork_has_the_code(ws, monkeypatch):
    # GitLab answers for the fork at once and copies the code after, so the
    # clone found no repository.
    states = ["scheduled", "started", "finished"]
    monkeypatch.setattr(
        registry,
        "fetch_repo",
        lambda *a, **k: {"name": APP, "import_status": states.pop(0)},
    )
    monkeypatch.setattr("splent_cli.services.forking.time.sleep", lambda s: None)

    code, out = run(APP)

    assert code == 0, out
    assert states == []


def test_the_fork_of_an_earlier_run_is_used(ws, monkeypatch):
    def refuse(*args, **kwargs):
        raise registry.RegistryError("refused the fork (HTTP 409)", status=409)

    monkeypatch.setattr(registry, "create_fork", refuse)

    code, out = run(APP, "--org", "my-team")

    assert code == 0, out
    assert "already" in out
    assert (
        f"{HOST}/my-team/{APP}:stable"
        in (ws / APP / "deploy/docker-compose.yml").read_text()
    )
