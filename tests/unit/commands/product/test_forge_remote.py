"""The repository on the forge names the image and receives the release,
whatever the clone calls origin.

uvlhub_splent was cloned from a fork on GitHub, kept as origin, with the
official repository on the forge added as a second remote. Pinning two
features regenerated deploy/ with the image under the fork's owner,
git.splent.io/estherrocio012/uvlhub_splent, which the registry does not
have, instead of git.splent.io/splent-io/uvlhub_splent.
"""

import subprocess

import pytest

from splent_cli.commands.product import product_build
from splent_cli.commands.product import product_release
from splent_cli.services import release

FORK = "git@github.com:EstherRocio012/uvlhub_splent.git"
FORGE = "https://git.splent.io/splent-io/uvlhub_splent.git"

PYPROJECT = """\
[project]
name = "uvlhub_splent"
version = "3.0.13"

[tool.splent.release]
channels = ["forge", "docker"]
registries = ["forge"]
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
    path = tmp_path / "uvlhub_splent"
    path.mkdir()
    (path / "pyproject.toml").write_text(PYPROJECT)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    return path


def _remote(path, name, url):
    subprocess.run(["git", "remote", "add", name, url], cwd=path, check=True)


def test_the_image_is_filed_under_the_forges_repository(product):
    _remote(product, "origin", FORK)
    _remote(product, "forge", FORGE)

    image = product_build._published_image("uvlhub_splent", str(product), True)

    assert image == "git.splent.io/splent-io/uvlhub_splent:stable"


def test_origin_wins_when_it_is_on_the_forge(product):
    _remote(product, "origin", FORGE)
    _remote(product, "other", "https://git.splent.io/someone/uvlhub_splent.git")

    assert release.forge_repo_from_path(str(product)) == "splent-io/uvlhub_splent"


def test_two_repositories_on_the_forge_name_none(product):
    _remote(product, "origin", FORK)
    _remote(product, "a", FORGE)
    _remote(product, "b", "https://git.splent.io/someone/uvlhub_splent.git")

    assert release.forge_repo_from_path(str(product)) is None


def test_without_a_remote_on_the_forge_origin_names_it_as_before(product):
    _remote(product, "origin", "git@github.com:diverso-lab/uvlhub_splent.git")

    image = product_build._published_image("uvlhub_splent", str(product), True)

    assert image == "git.splent.io/diverso-lab/uvlhub_splent:stable"


def test_a_release_from_an_origin_off_the_forge_is_refused(product):
    _remote(product, "origin", FORK)
    _remote(product, "forge", FORGE)

    with pytest.raises(SystemExit) as exc:
        product_release._refuse_an_origin_off_the_forge(str(product))

    message = str(exc.value)
    assert "not the product's repository on git.splent.io" in message
    assert f"git remote set-url origin {FORGE}" in message


@pytest.mark.parametrize(
    "remotes",
    [
        [("origin", FORGE)],
        [("origin", "ssh://git@git.splent.io:2223/splent-io/uvlhub_splent.git")],
        # A product whose repository is on another host: nothing to compare.
        [("origin", "git@github.com:diverso-lab/uvlhub_splent.git")],
    ],
)
def test_a_release_goes_on_otherwise(product, remotes):
    for name, url in remotes:
        _remote(product, name, url)

    product_release._refuse_an_origin_off_the_forge(str(product))  # must not raise
