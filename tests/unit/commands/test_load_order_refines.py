"""Every command that orders features orders a refiner after its base.

The framework loads a refiner after the feature it refines, whatever the UVL
says (FeatureLoadOrderResolver with ``refines``). db:seed, product:up and
product:restart, feature:order and db:rollback order features without
booting, so they pass the same refinement metadata
(FeatureManager.read_refines) and get the boot's order. Here the refiner is
listed before its base and no UVL constraint relates them.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from tests.unit.utils.refine_workspace import entry, feature, product, uvl_model

BASE = "splent_feature_notes"
REFINER = "splent_feature_notes_tags"
OTHER = "splent_feature_other"


@pytest.fixture(params=["no uvl", "unrelated uvl"])
def ws(request, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    feature(tmp_path, BASE, extensible={"models": ["Notes"]})
    feature(tmp_path, OTHER)
    feature(tmp_path, REFINER, refines=BASE)
    uvl = None
    if request.param == "unrelated uvl":
        uvl = uvl_model("app", ["notes", "notes_tags", "other"], ["notes => other"])
    product(
        tmp_path,
        "test_app",
        [entry(REFINER), entry(BASE), entry(OTHER)],
        uvl=uvl,
    )
    return tmp_path


def _names(entries):
    return [e.split("/")[-1].split("@")[0] for e in entries]


def test_read_refines_is_the_framework_api(ws):
    from splent_cli.utils.refinement_facts import read_refines

    assert read_refines(str(ws / "test_app"), [entry(REFINER), entry(BASE)]) == {
        REFINER: BASE
    }


def test_db_seed_orders_the_refiner_after_its_base(ws):
    from splent_cli.commands.database.db_seed import _resolve_feature_order

    ordered = _resolve_feature_order([entry(REFINER), entry(BASE), entry(OTHER)])

    assert _names(ordered).index(BASE) < _names(ordered).index(REFINER)


def test_product_up_orders_the_refiner_after_its_base(ws):
    from splent_cli.commands.product.product_up import _get_feature_order

    ordered = _get_feature_order(str(ws), str(ws / "test_app"), "dev")

    assert _names(ordered).index(BASE) < _names(ordered).index(REFINER)


def test_product_restart_uses_the_same_order(ws):
    from splent_cli.commands.product import product_restart, product_up

    assert product_restart._feature_plan is product_up._feature_plan


def test_the_refiner_starts_after_its_base(ws):
    from splent_cli.commands.product.product_up import _feature_plan

    _, depends_on = _feature_plan(str(ws), str(ws / "test_app"), "dev")
    refiner = next(e for e in depends_on if REFINER in e)

    assert any(BASE in d and REFINER not in d for d in depends_on[refiner])


def test_feature_order_lists_the_refiner_after_its_base(ws):
    from splent_cli.commands.feature.feature_order import feature_order

    result = CliRunner().invoke(feature_order, ["--json"])

    assert result.exit_code == 0, result.output
    names = [row["name"] for row in json.loads(result.output)]
    assert names.index(BASE) < names.index(REFINER)


def test_db_rollback_rolls_a_refiner_back_before_its_base(ws):
    from splent_cli.commands.database.db_rollback import _find_dependents

    with patch("splent_cli.services.spl_store.product_uvl", return_value=None):
        dependents = _find_dependents(BASE, str(ws / "test_app"))

    assert REFINER in dependents


def test_db_rollback_keeps_uvl_dependents_first(tmp_path, monkeypatch):
    """A UVL dependent stays where the constraints put it; a refiner the
    UVL does not mention comes after, once."""
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    feature(tmp_path, BASE, extensible={"models": ["Notes"]})
    feature(tmp_path, OTHER)
    feature(tmp_path, REFINER, refines=BASE)
    uvl = uvl_model(
        "app",
        ["notes", "notes_tags", "other"],
        ["other => notes", "notes_tags => notes"],
    )
    root = product(
        tmp_path, "test_app", [entry(BASE), entry(OTHER), entry(REFINER)], uvl=uvl
    )

    from splent_cli.commands.database.db_rollback import _find_dependents

    with patch("splent_cli.services.spl_store.product_uvl", return_value=None):
        assert _find_dependents(BASE, str(root)) == [OTHER, REFINER]
