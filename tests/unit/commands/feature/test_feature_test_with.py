"""feature:test --with loads other features from their working copies too.

feature:test points SPLENT_FEATURE_SOURCES at the feature under test, so the
app imports the copy its tests come from. Every other feature still loaded
from the product's link, the pinned snapshot for a pinned one, so a test of
profile that creates accounts through auth ran against the released auth,
never against the change to auth made alongside it.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_test


def _working_copy(workspace, name, *, suite=False):
    root = workspace / name
    pkg = root / "src" / "splent_io" / name
    pkg.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    if suite:
        tests = pkg / "tests" / "unit"
        tests.mkdir(parents=True)
        (tests / "test_x.py").write_text("def test_x():\n    pass\n")
    return root


@pytest.fixture
def shop(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "shop")
    (workspace / "shop" / "features" / "splent_io").mkdir(parents=True)
    declared = [
        "splent_io/splent_feature_profile",
        "splent_io/splent_feature_auth@v1.20.0",
        "splent_io/splent_feature_mail@v1.0.0",
    ]
    with (
        patch.object(feature_test.context, "workspace", return_value=workspace),
        patch.object(feature_test.context, "require_app", return_value="shop"),
        patch.object(
            feature_test, "get_features_from_pyproject", return_value=declared
        ),
    ):
        yield workspace


class TestTheWorkingCopies:
    def test_each_one_is_resolved_and_announced(self, shop, capsys):
        auth = _working_copy(shop, "splent_feature_auth")
        mail = _working_copy(shop, "splent_feature_mail")

        copies = feature_test._working_copies(("auth", "splent_feature_mail"))

        assert copies == [("splent_feature_auth", auth), ("splent_feature_mail", mail)]
        out = capsys.readouterr().out
        assert (
            "Loading splent_feature_auth from its working copy in "
            "splent_feature_auth/ instead of v1.20.0, the version shop pins." in out
        )

    def test_a_feature_the_product_does_not_declare_is_refused(self, shop, capsys):
        _working_copy(shop, "splent_feature_notes")

        with pytest.raises(SystemExit) as exc:
            feature_test._working_copies(("notes",))

        assert exc.value.code == 1
        assert "splent_feature_notes is not declared in shop" in capsys.readouterr().out

    def test_a_feature_without_a_working_copy_is_refused(self, shop, capsys):
        with pytest.raises(SystemExit) as exc:
            feature_test._working_copies(("auth",))

        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "has no working copy at the workspace root" in out
        assert "splent feature:unlock auth" in out


def test_each_run_names_them_after_the_feature_under_test(workspace):
    profile = _working_copy(workspace, "splent_feature_profile", suite=True)
    auth = _working_copy(workspace, "splent_feature_auth")
    tests = profile / "src" / "splent_io" / "splent_feature_profile" / "tests"

    with (
        patch.object(feature_test, "feature_src_dirs", return_value=[]),
        patch.object(
            feature_test, "run", return_value=SimpleNamespace(returncode=0)
        ) as run,
    ):
        feature_test._run_pytest(
            [("splent_feature_profile", tests, profile / "src")],
            ("unit",),
            None,
            False,
            [("splent_feature_auth", auth), ("splent_feature_profile", profile)],
        )

    assert run.call_args.kwargs["env"]["SPLENT_FEATURE_SOURCES"] == (
        f"splent_feature_profile={profile},splent_feature_auth={auth}"
    )


def test_the_web_container_receives_them():
    argv = feature_test._passthrough_args(
        "profile", None, False, (("unit", True),), ("auth", "mail")
    )
    assert argv == ["profile", "--unit", "--with", "auth", "--with", "mail"]


def test_the_option_is_repeatable(monkeypatch):
    seen = []

    def delegate(argv):
        seen.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(feature_test, "_is_product_container", lambda: False)
    monkeypatch.setattr(feature_test, "_delegate_to_web_container", delegate)
    # Whatever product is active where the suite runs, this one declares it.
    monkeypatch.setattr(feature_test, "declaring_product", lambda ref: "shop")

    result = CliRunner().invoke(
        feature_test.feature_test, ["profile", "--with", "auth", "--with", "mail"]
    )

    assert result.exit_code == 0, result.output
    assert seen == [["profile", "--with", "auth", "--with", "mail"]]
