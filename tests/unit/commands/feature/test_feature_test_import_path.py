"""feature:test imports features from the versions the product pins, and only those.

pytest imports conftest.py, and every feature it names, before the app under
test exists. The PYTHONPATH of each run used to hold the src/ of every
feature at the workspace root and of every version in .splent_cache, in
directory order. In a workspace whose cache kept auth v1.17.0 beside the
v1.20.0 the product pins, featuremodel's tests imported the old auth first,
and the app then failed on a module only the pinned one has.

The path now holds the copy the tests come from, then the working copies
--with names, then each other declared feature through the product's link,
which is what the app itself loads.
"""

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from splent_cli.commands.feature import feature_test
from tests.conftest import link_pinned_feature


def _package(root, name):
    pkg = root / "src" / "splent_io" / name
    pkg.mkdir(parents=True, exist_ok=True)
    return root


def _cached(workspace, name_ver):
    name = name_ver.split("@")[0]
    root = workspace / ".splent_cache" / "features" / "splent_io" / name_ver
    return _package(root, name)


def _pinned(workspace, name_ver):
    """A release in the cache, linked into the product as product:resolve does."""
    _cached(workspace, name_ver)
    return link_pinned_feature(workspace, "shop", name_ver)


def _working_copy(workspace, name, *, suite=False):
    root = _package(workspace / name, name)
    (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
    if suite:
        tests = root / "src" / "splent_io" / name / "tests" / "unit"
        tests.mkdir(parents=True)
        (tests / "test_x.py").write_text("def test_x():\n    pass\n")
    return root


@pytest.fixture
def shop(workspace, monkeypatch):
    """A product, shop, whose declaration each test sets in ``shop.declared``."""
    monkeypatch.setenv("SPLENT_APP", "shop")
    (workspace / "shop" / "features" / "splent_io").mkdir(parents=True)
    state = SimpleNamespace(workspace=workspace, declared=[])
    with (
        patch.object(feature_test.context, "workspace", return_value=workspace),
        patch.object(feature_test.context, "require_app", return_value="shop"),
        patch.object(
            feature_test,
            "get_features_from_pyproject",
            side_effect=lambda: list(state.declared),
        ),
    ):
        yield state


class TestTheImportPath:
    def test_it_holds_the_pinned_version_and_no_other_cached_one(self, shop):
        ws = shop.workspace
        _cached(ws, "splent_feature_auth@v1.17.0")
        _cached(ws, "splent_feature_auth@v1.19.4")
        link = _pinned(ws, "splent_feature_auth@v1.20.0")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        assert feature_test.feature_src_dirs() == [str(link / "src")]

    def test_the_copies_named_come_first_then_the_pins_in_declared_order(self, shop):
        ws = shop.workspace
        tested = _working_copy(ws, "splent_feature_profile")
        auth = _working_copy(ws, "splent_feature_auth")
        _pinned(ws, "splent_feature_profile@v1.6.0")
        _pinned(ws, "splent_feature_auth@v1.20.0")
        mail = _pinned(ws, "splent_feature_mail@v1.4.4")
        public = _pinned(ws, "splent_feature_public@v1.9.0")
        shop.declared = [
            "splent_io/splent_feature_public@v1.9.0",
            "splent_io/splent_feature_auth@v1.20.0",
            "splent_io/splent_feature_profile@v1.6.0",
            "splent_io/splent_feature_mail@v1.4.4",
        ]

        dirs = feature_test.feature_src_dirs(
            [("splent_feature_profile", tested), ("splent_feature_auth", auth)]
        )

        assert dirs == [
            str(tested / "src"),
            str(auth / "src"),
            str(public / "src"),
            str(mail / "src"),
        ]

    def test_an_undeclared_working_copy_is_left_out(self, shop):
        ws = shop.workspace
        _working_copy(ws, "splent_feature_auth_uvlhub")
        link = _pinned(ws, "splent_feature_auth@v1.20.0")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        assert feature_test.feature_src_dirs() == [str(link / "src")]

    def test_an_editable_feature_comes_through_its_link(self, shop):
        ws = shop.workspace
        root = _working_copy(ws, "splent_feature_notes")
        linked = ws / "shop" / "features" / "splent_io" / "splent_feature_notes"
        os.symlink(os.path.relpath(root, linked.parent), linked)
        shop.declared = ["splent_io/splent_feature_notes"]

        assert feature_test.feature_src_dirs() == [str(linked / "src")]

    def test_a_missing_link_falls_back_to_the_first_one_linked(self, shop):
        """As the framework's FeatureLinkResolver does, so the app agrees."""
        ws = shop.workspace
        older = _pinned(ws, "splent_feature_auth@v1.19.4")
        _pinned(ws, "splent_feature_auth@v1.19.9")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        assert feature_test.feature_src_dirs() == [str(older / "src")]

    def test_a_feature_without_any_link_is_left_out(self, shop):
        """Only in the cache: the app does not load it from the workspace."""
        _cached(shop.workspace, "splent_feature_auth@v1.20.0")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        assert feature_test.feature_src_dirs() == []


def test_each_run_imports_from_its_copies_then_the_pins_then_the_product(
    shop, monkeypatch
):
    ws = shop.workspace
    monkeypatch.setenv("PYTHONPATH", "/workspace/shop/src")
    tested = _working_copy(ws, "splent_feature_profile", suite=True)
    auth = _working_copy(ws, "splent_feature_auth")
    _pinned(ws, "splent_feature_profile@v1.6.0")
    _cached(ws, "splent_feature_mail@v1.0.0")
    mail = _pinned(ws, "splent_feature_mail@v1.4.4")
    shop.declared = [
        "splent_io/splent_feature_profile@v1.6.0",
        "splent_io/splent_feature_auth@v1.20.0",
        "splent_io/splent_feature_mail@v1.4.4",
    ]
    tests = tested / "src" / "splent_io" / "splent_feature_profile" / "tests"

    with patch.object(
        feature_test, "run", return_value=SimpleNamespace(returncode=0)
    ) as run:
        feature_test._run_pytest(
            [("splent_feature_profile", tests, tested / "src")],
            ("unit",),
            None,
            False,
            [("splent_feature_auth", auth)],
        )

    env = run.call_args.kwargs["env"]
    assert env["PYTHONPATH"].split(os.pathsep) == [
        str(tested / "src"),
        str(auth / "src"),
        str(mail / "src"),
        "/workspace/shop/src",
    ]
    assert env["SPLENT_FEATURE_SOURCES"] == (
        f"splent_feature_profile={tested},splent_feature_auth={auth}"
    )


class TestTheCopyTested:
    """Without a working copy, the tests come from the version the app loads."""

    def test_it_is_the_pinned_version_the_product_links(self, shop):
        ws = shop.workspace
        _cached(ws, "splent_feature_auth@v1.17.0")
        _pinned(ws, "splent_feature_auth@v1.20.0")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        roots = feature_test._get_feature_roots("auth")

        cached = ws / ".splent_cache/features/splent_io/splent_feature_auth@v1.20.0"
        assert roots == [("splent_feature_auth", cached.resolve())]

    def test_without_a_link_it_is_the_pinned_version_in_the_cache(self, shop):
        ws = shop.workspace
        _cached(ws, "splent_feature_auth@v1.17.0")
        pinned = _cached(ws, "splent_feature_auth@v1.20.0")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        assert feature_test._get_feature_roots("auth") == [
            ("splent_feature_auth", pinned)
        ]

    def test_another_cached_version_is_never_tested_instead(self, shop, capsys):
        _cached(shop.workspace, "splent_feature_auth@v1.17.0")
        shop.declared = ["splent_io/splent_feature_auth@v1.20.0"]

        assert feature_test._get_feature_roots("auth") == []
        assert "splent_feature_auth not found on disk" in capsys.readouterr().out
