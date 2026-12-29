"""A product lives where its own repository is, whatever host that is.

Its image, the account that pushes it and what a server follows come from
origin. They came from the forge of the workspace, so a fork on GitHub
published its image to git.splent.io, and a team that added the original as
a second remote was told to publish there.
"""

import subprocess

import pytest

from splent_cli.commands.product import product_build, product_release
from splent_cli.services import release

FORGE = "https://git.splent.io/acme/hub.git"
MIRROR = """
[tool.splent.release.source_mirror]
url = "https://github.com/acme/hub"
"""
PYPROJECT = """\
[project]
name = "hub"
version = "1.0.0"

[tool.splent.release]
channels = ["forge", "docker"]
registries = ["forge"]
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    monkeypatch.setenv("SPLENT_FORGE_USER", "bot")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "forge-token")
    monkeypatch.setenv("SPLENT_USER_github_com", "alice")
    monkeypatch.setenv("SPLENT_TOKEN_github_com", "github-token")
    monkeypatch.setenv("SPLENT_USER_gitlab_com", "ana")
    monkeypatch.setenv("SPLENT_TOKEN_gitlab_com", "gitlab-token")
    path = tmp_path / "hub"
    path.mkdir()
    (path / "pyproject.toml").write_text(PYPROJECT)
    _git(path, "init", "-q", "-b", "main")
    return path


def _git(path, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
        cwd=path,
        check=True,
        capture_output=True,
    )


def _remote(path, name, url):
    _git(path, "remote", "add", name, url)


def _deploys(path, image):
    (path / "deploy").mkdir()
    (path / "deploy/docker-compose.yml").write_text(
        f"services:\n  web:\n    image: ${{SPLENT_IMAGE:-{image}}}\n"
    )
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "one")


@pytest.mark.parametrize(
    ("origin", "image", "credentials"),
    [
        (FORGE, "git.splent.io/acme/hub", ("bot", "forge-token")),
        (
            "ssh://git@git.splent.io:443/acme/hub.git",
            "git.splent.io/acme/hub",
            ("bot", "forge-token"),
        ),
        (
            "git@github.com:My-Team/hub.git",
            "ghcr.io/my-team/hub",
            ("alice", "github-token"),
        ),
        (
            "https://gitlab.com/my-team/hub.git",
            "registry.gitlab.com/my-team/hub",
            ("ana", "gitlab-token"),
        ),
        # GitLab files an image under its project, never beside it.
        (
            "https://gitlab.com/my-team/conference.git",
            "registry.gitlab.com/my-team/conference/hub",
            ("ana", "gitlab-token"),
        ),
    ],
)
def test_the_image_goes_where_the_product_lives(product, origin, image, credentials):
    _remote(product, "origin", origin)
    _remote(product, "upstream", "https://git.splent.io/splent-io/hub.git")

    org = release.home(str(product)).namespace
    (target,) = product_release.release_targets("hub", "1.0.0", str(product), org)

    assert target.repository == image
    assert target.credentials() == credentials
    assert (
        product_build._published_image("hub", str(product), True) == f"{image}:stable"
    )


def test_the_same_name_on_two_hosts(product):
    _remote(product, "origin", "https://github.com/acme/hub.git")
    _remote(product, "upstream", FORGE)

    assert release.home(str(product)).source == "github.com/acme/hub"


def test_a_clone_of_the_mirror_belongs_to_the_other_repository(product):
    (product / "pyproject.toml").write_text(PYPROJECT + MIRROR)
    _remote(product, "origin", "git@github.com:acme/hub.git")
    assert release.home(str(product)) is None

    _remote(product, "forge", FORGE)
    assert release.home(str(product)).source == "git.splent.io/acme/hub"


def test_a_build_in_a_clone_of_the_mirror_keeps_the_image(product):
    (product / "pyproject.toml").write_text(PYPROJECT + MIRROR)
    _remote(product, "origin", "git@github.com:acme/hub.git")
    _deploys(product, "git.splent.io/acme/hub:stable")

    image = product_build._published_image("hub", str(product), True)

    assert image == "git.splent.io/acme/hub:stable"


def test_a_copy_that_deploys_the_original_is_not_released(product):
    _remote(product, "origin", "https://github.com/my-team/hub.git")
    _deploys(product, "git.splent.io/acme/hub:stable")

    with pytest.raises(SystemExit) as exc:
        product_release._refuse_a_copy_that_deploys_the_original(str(product))

    message = str(exc.value)
    assert "git.splent.io/acme/hub" in message
    assert "ghcr.io/my-team/hub" in message
    assert "splent product:build" in message


@pytest.mark.parametrize("image", ["ghcr.io/my-team/hub:stable", "hub:latest", None])
def test_a_product_that_deploys_its_own_image_is_released(product, image):
    _remote(product, "origin", "https://github.com/my-team/hub.git")
    if image:
        _deploys(product, image)

    product_release._refuse_a_copy_that_deploys_the_original(str(product))
