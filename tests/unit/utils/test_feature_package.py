"""A feature is stored under its organization and imported by its own package."""

import subprocess

import pytest

from splent_cli.utils.feature_package import (
    answers_to,
    code_namespace,
    import_namespace,
    owner_of,
    package_dir,
)
from splent_cli.utils.feature_resolution import resolve_feature_ref
from splent_cli.utils.feature_utils import editable_feature_dir

NAME = "splent_feature_x"


def feature(root, namespace="splent_io", origin=None):
    package = root / "src" / namespace / NAME
    (package / "migrations").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{NAME}"\nversion = "1.0.0"\n[tool.splent.contract]\n'
    )
    if origin:
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "remote", "add", "origin", origin], check=True
        )
    return root


def test_the_package_of_a_fork_is_the_original_s(tmp_path):
    root = feature(tmp_path / "x")
    assert code_namespace(root, NAME, "my-team") == "splent_io"
    assert package_dir(root, NAME, "my-team") == root / "src" / "splent_io" / NAME


def test_an_organization_s_own_package_wins(tmp_path):
    root = feature(tmp_path / "x")
    (root / "src" / "acme" / NAME).mkdir(parents=True)
    assert code_namespace(root, NAME, "acme") == "acme"


def test_nothing_is_guessed_between_two_packages(tmp_path):
    root = feature(tmp_path / "x")
    (root / "src" / "acme" / NAME).mkdir(parents=True)
    assert code_namespace(root, NAME, "my-team") == "my_team"


def test_a_missing_package_is_where_the_organization_s_would_be(tmp_path):
    assert package_dir(tmp_path, NAME, "my-team") == tmp_path / "src/my_team" / NAME


def test_a_product_imports_the_copy_it_links(tmp_path):
    feature(tmp_path / "features" / "my_team" / f"{NAME}@v1.0.0")
    assert import_namespace(tmp_path, "my-team", NAME, "v1.0.0") == "splent_io"


def test_an_image_imports_what_is_installed(tmp_path, monkeypatch):
    package = tmp_path / "site" / "other_org" / NAME
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    monkeypatch.setattr("sys.path", [str(tmp_path / "site")])
    assert import_namespace(tmp_path, "my-team", NAME, "v1.0.0") == "other_org"


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.test/my-team/splent_feature_x.git",
        "git@github.com:my-team/splent_feature_x.git",
        "ssh://git@git.example:2222/my-team/splent_feature_x",
        "https://gitlab.test/school/my-team/splent_feature_x",
    ],
)
def test_the_owner_of_a_working_copy_is_its_origin_s(tmp_path, url):
    assert owner_of(feature(tmp_path / "x", origin=url)) == "my_team"


def test_a_copy_without_an_origin_has_no_owner(tmp_path):
    assert owner_of(feature(tmp_path / "x")) is None


def test_the_working_copy_of_a_fork_is_found_by_both_names(tmp_path):
    root = feature(
        tmp_path / NAME, origin="https://gitlab.test/my-team/splent_feature_x.git"
    )
    for org in (None, "my-team", "my_team", "splent-io"):
        assert editable_feature_dir(tmp_path, NAME, org) == str(root), org
    assert editable_feature_dir(tmp_path, NAME, "acme") is None
    found = resolve_feature_ref("my-team/x", tmp_path)
    assert found and found[0] == root


def test_any_copy_answers_when_no_organization_is_named(tmp_path):
    assert answers_to(None, "splent_io", tmp_path)
