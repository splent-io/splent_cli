"""feature:test makes the app under test import the copy the tests come from.

The tests are taken from the editable working copy when the workspace has
one, but the product may pin another version of the feature. The app then
resolved the product's link and imported the pinned snapshot, so the new
tests ran against the old code and their results meant nothing. Each pytest
run now names the copy it tests in SPLENT_FEATURE_SOURCES, which the
framework resolves that feature to.
"""

from types import SimpleNamespace
from unittest.mock import patch

from splent_cli.commands.feature import feature_test


def _suite(root, level="unit"):
    tests = root / "src" / "splent_io" / "splent_feature_x" / "tests" / level
    tests.mkdir(parents=True)
    (tests / "test_x.py").write_text("def test_x():\n    pass\n")
    return tests.parent


def test_each_run_names_the_copy_it_tests(workspace):
    root = workspace / "splent_feature_x"
    tests = _suite(root)

    with (
        patch.object(feature_test, "feature_src_dirs", return_value=[]),
        patch.object(
            feature_test, "run", return_value=SimpleNamespace(returncode=0)
        ) as run,
    ):
        feature_test._run_pytest(
            [("splent_feature_x", tests, root / "src")], ("unit",), None, False
        )

    env = run.call_args.kwargs["env"]
    assert env["SPLENT_FEATURE_SOURCES"] == f"splent_feature_x={root}"


def test_a_pinned_feature_is_tested_from_the_version_it_pins(workspace, monkeypatch):
    """A working copy at the root does not stand for the pinned release:
    workspace:sync clones every feature, and the product runs the release."""
    monkeypatch.setenv("SPLENT_APP", "shop")
    links = workspace / "shop" / "features" / "splent_io"
    links.mkdir(parents=True)
    snapshot = (
        workspace
        / ".splent_cache"
        / "features"
        / "splent_io"
        / "splent_feature_x@v1.2.0"
    )
    _suite(snapshot)
    (links / "splent_feature_x@v1.2.0").symlink_to(snapshot)
    working = workspace / "splent_feature_x"
    _suite(working)
    (working / "pyproject.toml").write_text("[tool.splent.contract]\n")

    with (
        patch.object(feature_test.context, "workspace", return_value=workspace),
        patch.object(feature_test.context, "require_app", return_value="shop"),
        patch.object(
            feature_test,
            "get_features_from_pyproject",
            return_value=["splent_io/splent_feature_x@v1.2.0"],
        ),
    ):
        roots = feature_test._get_feature_roots("splent_feature_x")

    assert roots == [("splent_feature_x", snapshot.resolve())]


def test_with_tests_the_working_copy_of_the_feature_under_test(workspace):
    pinned = workspace / ".splent_cache" / "x@v1"
    working = workspace / "X"

    roots = feature_test._with_working_copies(
        [("splent_feature_x", pinned), ("splent_feature_y", workspace / "y")],
        [("splent_feature_x", working)],
    )

    assert roots == [
        ("splent_feature_x", working),
        ("splent_feature_y", workspace / "y"),
    ]


def test_an_editable_feature_is_found_by_what_it_holds(workspace, monkeypatch):
    """No link yet, and a folder that is not called like the feature."""
    monkeypatch.setenv("SPLENT_APP", "shop")
    (workspace / "shop" / "features" / "splent_io").mkdir(parents=True)
    root = workspace / "OFELIA"
    _suite(root)
    (root / "pyproject.toml").write_text("[tool.splent.contract]\n")

    with (
        patch.object(feature_test.context, "workspace", return_value=workspace),
        patch.object(feature_test.context, "require_app", return_value="shop"),
        patch.object(
            feature_test,
            "get_features_from_pyproject",
            return_value=["splent_io/splent_feature_x"],
        ),
    ):
        roots = feature_test._get_feature_roots("splent_feature_x")

    assert roots == [("splent_feature_x", root)]


def test_an_editable_feature_is_not_announced(workspace, monkeypatch, capsys):
    monkeypatch.setenv("SPLENT_APP", "shop")
    (workspace / "shop" / "features" / "splent_io").mkdir(parents=True)
    root = workspace / "splent_feature_x"
    _suite(root)

    with (
        patch.object(feature_test.context, "workspace", return_value=workspace),
        patch.object(feature_test.context, "require_app", return_value="shop"),
        patch.object(
            feature_test,
            "get_features_from_pyproject",
            return_value=["splent_io/splent_feature_x"],
        ),
    ):
        feature_test._get_feature_roots("splent_feature_x")

    assert "pins" not in capsys.readouterr().out
