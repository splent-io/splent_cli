"""marketplace:status: what everything was proven with, from the index alone."""

import json

import pytest
from click.testing import CliRunner

from splent_cli.commands.marketplace import marketplace_status as command
from splent_cli.services import published_status


def _feature(short, version):
    return {"short": short, "repo": f"splent_feature_{short}", "version": version}


def _had(short, version):
    return {"short": short, "package": f"splent_feature_{short}", "version": version}


def _release(version, framework, features, cli="1.95.0"):
    return {
        "version": version,
        "framework": framework,
        "cli": cli,
        "features": [_had(n, v) for n, v in features.items()],
    }


def _product(name, line, release, **features):
    return {
        "name": name,
        "version": "v1.0.0",
        "spl": {"name": line, "release": release},
        "features": [_had(n, v) for n, v in features.items()],
    }


@pytest.fixture
def index():
    model = {
        n: {"package": f"splent_feature_{n}"} for n in ("auth", "mail", "notes", "tags")
    }
    old = {"auth": "v1.0.0", "mail": "v1.9.0"}
    new = {"auth": "v1.0.1", "mail": "v1.9.0", "notes": "v0.1.0"}
    return {
        "features": [
            _feature("auth", "v1.0.1"),
            _feature("mail", "v1.10.0"),
            _feature("notes", "v0.1.0"),
            _feature("tags", "v0.0.1"),
        ],
        "spls": [
            {
                "name": "wiki_spl",
                "model": {"features": model},
                "releases": [
                    _release("1.1.0", "1.46.0", new),
                    _release("1.0.0", "1.45.0", old),
                ],
            },
            {
                "name": "shop_spl",
                "model": {"features": {"auth": model["auth"]}},
                "releases": [_release("2.0.0", "1.47.0", {"auth": "v1.0.1"})],
            },
            {"name": "empty_spl", "releases": []},
        ],
        "products": [
            _product("good", "wiki_spl", "1.1.0", **new),
            _product("late", "wiki_spl", "1.0.0", **old),
            _product("own", "wiki_spl", "1.1.0", auth="v1.0.0"),
            _product("alone", "shop_spl", None, auth="v1.0.1"),
        ],
    }


@pytest.fixture
def status(index):
    return published_status.read(index, "1.47.0", "1.95.0")


def _named(items):
    return {i.name: i for i in items}


def test_a_line_says_what_is_newer_than_its_release(status):
    lines = _named(status.lines)
    assert [str(b) for b in lines["wiki_spl"].behind] == [
        "framework 1.46.0 -> 1.47.0",
        "mail v1.9.0 -> v1.10.0",
    ]
    assert lines["wiki_spl"].waiting == ["tags"]
    assert lines["shop_spl"].current
    assert not lines["empty_spl"].current


def test_a_product_is_current_only_at_the_newest_release_as_it_is(status):
    products = _named(status.products)
    assert {n: p.current for n, p in products.items()} == {
        "good": True,
        "late": False,
        "own": False,
        "alone": False,
    }
    assert products["late"].framework == "1.45.0"
    assert [str(b) for b in products["own"].own] == ["auth v1.0.0 -> v1.0.1"]


def test_a_feature_is_proven_with_what_its_lines_were_tested_with(status):
    features = _named(status.features)
    auth = features["auth"]
    assert [(p.line, p.framework) for p in auth.proofs] == [
        ("wiki_spl", "1.46.0"),
        ("shop_spl", "1.47.0"),
    ]
    assert auth.current
    assert not features["mail"].current
    assert not features["tags"].proofs


def test_an_unknown_newest_version_accuses_nobody(index):
    lines = _named(published_status.read(index, None, None).lines)
    assert [b.name for b in lines["wiki_spl"].behind] == ["mail"]


def test_the_newest_is_by_number_and_never_a_candidate():
    newest = published_status.newest_of(["1.9.0", "1.10.0", "2.0.0rc1"])
    assert newest == "1.10.0"
    assert published_status.newest_of([]) is None


@pytest.fixture
def run(index, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setattr(command.line_matrix, "index_for", lambda workspace: index)
    versions = {"splent_framework": ["1.47.0"], "splent_cli": ["1.95.0"]}
    monkeypatch.setattr(command.registry, "pypi_versions", versions.get)

    def run(*args):
        return CliRunner().invoke(command.marketplace_status, args)

    return run


def test_it_shows_what_is_behind(run):
    result = run()
    assert result.exit_code == 0, result.output
    assert "mail v1.9.0 -> v1.10.0" in result.output
    assert "wiki_spl is at 1.1.0" in result.output
    assert "follows no release of its line" in result.output
    assert "2 of 4 features" in result.output


def test_a_name_leaves_what_concerns_it(run):
    result = run("mail", "--json")
    found = json.loads(result.output)
    assert [x["name"] for x in found["lines"]] == ["wiki_spl"]
    assert [x["name"] for x in found["features"]] == ["mail"]
    assert found["features"][0]["current"] is False
    assert "with framework 1.46.0" in run("splent_feature_auth").output


def test_a_name_nobody_has_is_said(run):
    result = run("nothing")
    assert result.exit_code == 1
    assert "nothing" in result.output
