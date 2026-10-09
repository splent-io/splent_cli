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
        patch.object(feature_test, "_all_feature_src_dirs", return_value=[]),
        patch.object(
            feature_test, "run", return_value=SimpleNamespace(returncode=0)
        ) as run,
    ):
        feature_test._run_pytest(
            [("splent_feature_x", tests, root / "src")], ("unit",), None, False
        )

    env = run.call_args.kwargs["env"]
    assert env["SPLENT_FEATURE_SOURCES"] == f"splent_feature_x={root}"


def test_a_pinned_feature_tested_from_the_working_copy_is_announced(
    workspace, monkeypatch, capsys
):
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
            return_value=["splent_io/splent_feature_x@v1.2.0"],
        ),
    ):
        roots = feature_test._get_feature_roots("splent_feature_x")

    assert roots == [("splent_feature_x", root)]
    out = capsys.readouterr().out
    assert "shop pins splent_feature_x at v1.2.0" in out
    assert "tests the working copy" in out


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
