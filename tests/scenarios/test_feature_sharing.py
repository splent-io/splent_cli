"""A feature published from one workspace and used from another."""

import tomllib

import pytest

FEATURE = "splent-io/splent_feature_notes"


@pytest.fixture
def published(sandbox, shop):
    """The feature of ``shop`` pushed to the forge and tagged v0.0.1."""
    sandbox.publish(shop / "splent_feature_notes", "splent-io", tag="v0.0.1")
    return shop / "splent_feature_notes"


@pytest.fixture
def other(sandbox):
    """A second workspace with a product of its own, selected."""
    ws = sandbox.workspace("other_ws")
    sandbox.splent(ws, "spl:create", "other_line")
    sandbox.splent(ws, "product:create", "other", "--spl", "other_line")
    sandbox.splent(ws, "product:select", "other")
    return ws


def _features(ws, product):
    pyproject = tomllib.loads((ws / product / "pyproject.toml").read_text())
    return pyproject["tool"]["splent"]["features"]


def test_a_pinned_install_takes_the_tag_into_the_cache(sandbox, published, other):
    sandbox.splent(other, "feature:install", FEATURE, "--pinned", "--version", "v0.0.1")

    cached = other / ".splent_cache" / "features" / "splent_io"
    assert (cached / "splent_feature_notes@v0.0.1" / "pyproject.toml").is_file()
    assert any(f.startswith(FEATURE) for f in _features(other, "other"))
    assert not (other / "splent_feature_notes").exists()


def test_an_editable_install_clones_a_working_copy(sandbox, published, other):
    sandbox.splent(other, "feature:install", FEATURE, "--editable")

    copy = other / "splent_feature_notes"
    assert sandbox.git(copy, "rev-parse", "HEAD") == sandbox.git(
        published, "rev-parse", "HEAD"
    )
    assert FEATURE in _features(other, "other")


def _upstream_commit(sandbox, repo, text):
    readme = repo / "README.md"
    readme.write_text(readme.read_text() + f"\n{text}\n")
    sandbox.git(repo, "commit", "--quiet", "-am", text)
    sandbox.publish(repo, "splent-io")
    return sandbox.git(repo, "rev-parse", "HEAD")


def test_feature_pull_fast_forwards_a_clean_copy(sandbox, published, other):
    sandbox.splent(other, "feature:install", FEATURE, "--editable")
    head = _upstream_commit(sandbox, published, "upstream change")

    dry = sandbox.splent(other, "feature:pull", "--dry-run")
    copy = other / "splent_feature_notes"
    assert sandbox.git(copy, "rev-parse", "HEAD") != head
    assert "splent_feature_notes" in dry.output

    sandbox.splent(other, "feature:pull")

    assert sandbox.git(copy, "rev-parse", "HEAD") == head


def test_feature_pull_leaves_uncommitted_work_alone(sandbox, published, other):
    sandbox.splent(other, "feature:install", FEATURE, "--editable")
    copy = other / "splent_feature_notes"
    before = sandbox.git(copy, "rev-parse", "HEAD")
    _upstream_commit(sandbox, published, "upstream change")
    readme = copy / "README.md"
    readme.write_text(readme.read_text() + "\nwork in progress\n")

    pulled = sandbox.splent(other, "feature:pull")

    assert "skipped" in pulled.output
    assert "uncommitted changes" in pulled.output
    assert sandbox.git(copy, "rev-parse", "HEAD") == before
    assert "work in progress" in readme.read_text()
