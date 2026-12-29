"""PyPI has one package per name, and it is the original's, not the fork's."""

import io
import tarfile
import zipfile

import pytest

from splent_cli.services import pypi_owner
from splent_cli.utils import upgrade_plan

NAME = "splent_feature_x"


def wheel(namespace):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{namespace}/{NAME}/__init__.py", "")
    return buffer.getvalue()


def sdist(namespace):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        archive.addfile(tarfile.TarInfo(f"{NAME}-1.0/src/{namespace}/{NAME}/a.py"))
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def fresh():
    pypi_owner.pypi_serves.cache_clear()
    yield
    pypi_owner.pypi_serves.cache_clear()


@pytest.fixture
def pypi(monkeypatch):
    def serve(archive):
        monkeypatch.setattr(
            upgrade_plan, "pypi_file_url", lambda d, v: archive and "https://pypi/x"
        )
        monkeypatch.setattr(upgrade_plan, "download", lambda url: archive)
        monkeypatch.setattr(upgrade_plan, "pypi_releases", lambda dist: ["1.0.0"])

    return serve


@pytest.mark.parametrize("build", [wheel, sdist])
def test_the_package_says_whose_it_is(build):
    assert pypi_owner.holds(build("acme"), "acme", NAME)
    assert not pypi_owner.holds(build("splent_io"), "my-team", NAME)


def test_bytes_that_are_no_package_are_nobody_s():
    assert not pypi_owner.holds(b"<html>", "acme", NAME)


def test_only_what_may_be_another_s_is_looked_at():
    named = {"tool": {"splent": {"distributions": {NAME: "x-of-my-team"}}}}
    assert pypi_owner.in_doubt("my-team", NAME, {})
    assert not pypi_owner.in_doubt("my-team", NAME, named)
    for org in ("splent-io", "splent_io", ""):
        assert not pypi_owner.in_doubt(org, NAME, {})


def test_the_original_on_pypi_does_not_serve_the_fork(pypi):
    pypi(wheel("splent_io"))
    assert pypi_owner.pypi_serves("my-team", NAME, "v1.0.0") is False


def test_an_organization_s_own_package_is_served(pypi):
    pypi(wheel("acme"))
    assert pypi_owner.pypi_serves("acme", NAME, "v1.0.0") is True


def test_nothing_on_pypi_serves_nothing(pypi):
    pypi(None)
    assert pypi_owner.pypi_serves("acme", NAME, "v1.0.0") is False


def test_pypi_that_cannot_be_read_is_no_answer(monkeypatch):
    def down(*_):
        raise upgrade_plan.LookupFailed("down")

    monkeypatch.setattr(upgrade_plan, "pypi_file_url", down)
    assert pypi_owner.pypi_serves("acme", NAME, "v1.0.0") is None


@pytest.mark.parametrize(
    "namespace,expected", [("splent_io", None), ("my_team", ["1.0.0"])]
)
def test_a_fork_is_never_upgraded_to_the_original_s_releases(pypi, namespace, expected):
    pypi(wheel(namespace))
    feature = upgrade_plan.DeclaredFeature(NAME, "my_team", "v0.9.0", NAME, ())
    assert pypi_owner.releases_of(feature, {}) == expected
