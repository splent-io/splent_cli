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


# ── Releases of a line ────────────────────────────────────────────────


def _line(version, *, auth="v1.0.0", extra="", date="2026-12-29"):
    return (
        f'[line]\nname = "demo_spl"\nversion = "{version}"\ndate = "{date}"\n'
        '[model]\ndoi = "10.1234/v2"\nversion = "2"\n'
        '[runtime]\nsplent_framework = "1.47.0"\n'
        '[features.auth]\npackage = "splent_io/splent_feature_auth"\n'
        f'version = "{auth}"\nalways = true\n'
        '[features.search]\npackage = "splent_io/splent_feature_search"\n'
        f'version = "v2.0.0"\n{extra}'
    )


MAIL = (
    '[features.mail]\npackage = "splent_io/splent_feature_mail"\nversion = "v1.0.0"\n'
)


def _line_repo(monkeypatch):
    repo = "splent_spl_demo"
    _wire(
        monkeypatch,
        repos=[],
        # v3 is a tag of the model, from before the line had releases.
        tags={repo: ["v0.3.0", "v1.0.0", "v1.10.0", "v1.2.0"]},
        files={
            (repo, "splent.line.toml", "v1.0.0"): _line("1.0.0"),
            (repo, "splent.line.toml", "v1.2.0"): _line("1.2.0", extra=MAIL),
            (repo, "splent.line.toml", "v1.10.0"): _line(
                "1.10.0", auth="v1.0.1", extra=MAIL
            ),
        },
    )


def test_a_line_says_its_releases_and_what_each_changed(monkeypatch):
    _line_repo(monkeypatch)
    spls = [{"name": "demo_spl"}]
    assert marketplace.add_releases(spls) == []
    newest, middle, first = spls[0]["releases"]
    assert [newest["version"], middle["version"], first["version"]] == [
        "1.10.0",
        "1.2.0",
        "1.0.0",
    ]
    assert newest["date"] == "2026-12-29"
    assert newest["framework"] == "1.47.0"
    assert "cli" in newest
    assert newest["changes"] == {
        "bump": "patch",
        "added": [],
        "removed": [],
        "upgrades": [{"short": "auth", "from": "v1.0.0", "to": "v1.0.1"}],
    }
    assert middle["changes"]["added"] == ["mail"]
    assert first["changes"] is None
    assert first["features"][0] == {
        "short": "auth",
        "package": "splent_feature_auth",
        "version": "v1.0.0",
        "always": True,
        "needs": [],
        "env": None,
        "since": "1.0.0",
    }
    assert {f["short"]: f["since"] for f in newest["features"]} == {
        "auth": "1.10.0",
        "mail": "1.2.0",
        "search": "1.0.0",
    }


def test_a_line_whose_repository_does_not_answer_keeps_its_releases(monkeypatch):
    def down(*args, **kwargs):
        raise registry.RegistryError("HTTP 502", status=502)

    monkeypatch.setattr(registry, "list_tags", down)
    spls = [{"name": "demo_spl"}, {"name": "new_spl"}]
    kept = [{"version": "1.0.0"}]
    problems = marketplace.add_releases(spls, [{"name": "demo_spl", "releases": kept}])
    assert [s["releases"] for s in spls] == [kept, []]
    assert len(problems) == 2


def test_a_line_with_no_repository_has_no_releases(monkeypatch):
    def missing(*args, **kwargs):
        raise registry.RegistryError("no such repository", status=404)

    monkeypatch.setattr(registry, "list_tags", missing)
    spls = [{"name": "demo_spl"}]
    assert marketplace.add_releases(spls) == []
    assert spls[0]["releases"] == []


FOLLOWER = """
[project]
name = "my_app"
description = "A demo site"
[tool.splent]
line = "demo_spl@1.0.0"
select = ["search"]
"""


def _follower(monkeypatch, line):
    files = {
        ("my_app", "pyproject.toml", None): FOLLOWER,
        ("my_app", "pyproject.toml", "v0.2.0"): FOLLOWER,
        ("my_app", "splent.line.toml", "v0.2.0"): line,
    }
    _wire(
        monkeypatch,
        repos=[{"name": "my_app"}],
        tags={"my_app": ["v0.2.0"]},
        files=files,
    )
    return marketplace.build_remote_products(["splent-io"])


def test_a_product_that_follows_a_release_is_listed_with_its_features(monkeypatch):
    (entry,), problems = _follower(monkeypatch, _line("1.0.0"))
    assert problems == []
    assert entry["spl"] == {
        "name": "demo_spl",
        "doi": "10.1234/v2",
        "version": "2",
        "release": "1.0.0",
    }
    assert [f["short"] for f in entry["features"]] == ["auth", "search"]
    assert entry["features"][0]["version"] == "v1.0.0"


def test_a_product_without_the_release_it_names_is_a_problem(monkeypatch):
    entries, problems = _follower(monkeypatch, None)
    assert entries == []
    (problem,) = problems
    assert problem.endswith("my_app@v0.2.0: it has no splent.line.toml")
