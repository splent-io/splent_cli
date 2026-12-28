"""The products of the index: found by what they declare, never listed by hand."""

import subprocess

import pytest

from splent_cli.services import marketplace, registry, remote

PRODUCT = """
[project]
name = "my_app"
version = "0.2.0"
description = "%s"

[tool.splent]
cli_version = "1.70.0"
features = ["splent_io/splent_feature_auth@v1.2.3", "splent_io/splent_feature_theme"]
features_dev = ["acme/splent_feature_debug@v0.1.0"]
spl = "demo_spl"

[tool.splent.spl_model]
doi = "10.1234/v2"
version = "2"
"""

README = "# my_app\n\nHow to start it.\n"


def _wire(monkeypatch, *, repos, tags=None, files=None):
    """*files* maps (repository, path, tag or None for the default branch)."""
    monkeypatch.setattr(
        registry,
        "list_org_repos",
        lambda org, token=None: [{"archived": False, **r} for r in repos],
    )
    monkeypatch.setattr(
        registry,
        "list_tags",
        lambda org, repo, token=None, max_pages=50: (tags or {}).get(repo, []),
    )
    monkeypatch.setattr(
        registry,
        "fetch_file",
        lambda org, repo, path, ref=None, token=None: (files or {}).get(
            (repo, path, ref)
        ),
    )


def _released(description="A demo site"):
    text = PRODUCT % description
    return {
        ("my_app", "pyproject.toml", None): text,
        ("my_app", "pyproject.toml", "v0.2.0"): text,
        ("my_app", "README.md", None): README,
        ("my_app", "README.md", "v0.2.0"): "an older text",
    }


def test_a_product_says_its_line_its_features_and_its_readme(monkeypatch):
    _wire(
        monkeypatch,
        repos=[
            {"name": "my_app", "html_url": "https://git.splent.io/splent-io/my_app"}
        ],
        tags={"my_app": ["v0.1.0", "v0.2.0"]},
        files=_released(),
    )
    entries, problems = marketplace.build_remote_products(["splent-io"])

    assert problems == []
    (entry,) = entries
    assert entry["name"] == "my_app"
    assert entry["version"] == "v0.2.0"
    assert entry["spl"] == {"name": "demo_spl", "doi": "10.1234/v2", "version": "2"}
    assert [(f["short"], f["version"], f["env"]) for f in entry["features"]] == [
        ("auth", "v1.2.3", None),
        ("debug", "v0.1.0", "dev"),
        ("theme", None, None),
    ]
    assert entry["features"][0]["org"] == "splent-io"
    assert entry["description"] == "A demo site"
    # The text the repository shows today, not the one of the release.
    assert entry["readme"] == README


def test_only_products_are_listed_and_the_rest_is_no_problem(monkeypatch):
    _wire(
        monkeypatch,
        repos=[
            {"name": "splent_feature_auth"},
            {"name": "old_app", "archived": True},
            {"name": "docs"},
            {"name": "splent_cli"},
            {"name": "a_feature_by_another_name"},
        ],
        files={
            ("old_app", "pyproject.toml", None): PRODUCT % "x",
            ("splent_cli", "pyproject.toml", None): '[project]\nname = "splent_cli"\n',
            (
                "a_feature_by_another_name",
                "pyproject.toml",
                None,
            ): "[tool.splent.contract]\n",
        },
    )
    assert marketplace.build_remote_products(["splent-io"]) == ([], [])


def test_the_scaffolds_sentence_is_no_description(monkeypatch):
    scaffold = "my_app is an app built with SPLENT (https://www.splent.io)"
    _wire(
        monkeypatch,
        repos=[{"name": "my_app", "description": "What the repository says"}],
        tags={"my_app": ["v0.2.0"]},
        files=_released(scaffold),
    )
    entries, _ = marketplace.build_remote_products(["splent-io"])
    assert entries[0]["description"] == "What the repository says"


def test_an_unreleased_or_broken_product_is_a_problem(monkeypatch):
    _wire(
        monkeypatch,
        repos=[{"name": "new_app"}, {"name": "broken_app"}],
        files={
            ("new_app", "pyproject.toml", None): PRODUCT % "x",
            ("broken_app", "pyproject.toml", None): "not toml =",
        },
    )
    entries, problems = marketplace.build_remote_products(["splent-io"])
    assert entries == []
    assert any("new_app" in p and "no released tags" in p for p in problems)
    assert any("broken_app" in p and "invalid pyproject.toml" in p for p in problems)


def test_an_organisation_that_does_not_answer_stops_the_build(monkeypatch):
    monkeypatch.setattr(registry, "list_org_repos", lambda org, token=None: None)
    with pytest.raises(marketplace.IndexSourceMissing):
        marketplace.build_remote_products(["nobody"])


@pytest.fixture
def elsewhere(tmp_path, monkeypatch):
    """Repositories of another host, as folders git can clone."""

    def _git(folder, *args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=folder,
            check=True,
            capture_output=True,
        )

    def _repo(name, pyproject, *, tag=None):
        folder = tmp_path / name
        folder.mkdir()
        _git(folder, "init", "-q")
        (folder / "pyproject.toml").write_text(pyproject, encoding="utf-8")
        (folder / "README.md").write_text("an older text", encoding="utf-8")
        _git(folder, "add", ".")
        _git(folder, "commit", "-qm", "one")
        if tag:
            _git(folder, "tag", tag)
        (folder / "README.md").write_text(README, encoding="utf-8")
        _git(folder, "commit", "-qam", "two")

    monkeypatch.setattr(
        remote.Repository,
        "https_url",
        property(lambda self: (tmp_path / self.name).as_uri()),
    )
    # Its API is never asked.
    for call in ("fetch_repo", "fetch_file", "list_tags"):
        monkeypatch.setattr(registry, call, lambda *a, **k: pytest.fail("API"))
    monkeypatch.setattr(registry, "list_org_repos", lambda org, token=None: [])
    return _repo


def test_a_product_outside_the_organisations_is_named(elsewhere):
    elsewhere("my_app", PRODUCT % "A demo site", tag="v0.2.0")
    elsewhere("lib", "[project]\n")
    elsewhere("unreleased", PRODUCT % "A demo site")
    entries, problems = marketplace.build_remote_products(
        ["splent-io"],
        [f"github.com/acme/{n}" for n in ("my_app", "lib", "unreleased", "my_app")],
    )
    (entry,) = entries
    assert (entry["ref"], entry["version"]) == ("github.com/acme/my_app", "v0.2.0")
    assert entry["readme"] == README
    assert entry["repository"]["url"] == "https://github.com/acme/my_app"
    assert len(problems) == 2
    assert "acme/lib: not a product" in problems[0]
    assert "acme/unreleased: no released tags" in problems[1]


def test_an_outside_product_that_does_not_answer_keeps_its_entry(elsewhere):
    ref = "github.com/acme/gone"
    old = {"name": "gone", "ref": ref}
    entries, problems = marketplace.build_remote_products(
        ["splent-io"], [ref], previous=[old]
    )
    assert entries == [old]
    assert "its last entry stays" in problems[0]
    entries, problems = marketplace.build_remote_products(["splent-io"], [ref])
    assert entries == []
    assert "could not be read" in problems[0]
