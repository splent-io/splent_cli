"""What a feature loads after comes from its contract, not from the model."""

import json

import pytest

from splent_cli.commands.database.db_rollback import _declared_dependents
from splent_cli.commands.feature.feature_order import _build_requires_map
from splent_cli.commands.product.product_build import _contracts_snapshot
from splent_cli.commands.uvl.uvl_utils import implications_of
from splent_cli.services.model_review import breakable, review
from splent_cli.utils import refinement_facts

F = "splent_feature_"
MODEL = f"""features
	shop
		mandatory
			people
				mandatory
					auth {{org 'splent-io', package '{F}auth'}}
				optional
					signup {{org 'splent-io', package '{F}signup'}}
						optional
							approval {{org 'splent-io', package '{F}approval'}}
		optional
			mail {{org 'splent-io', package '{F}mail'}}
			reset {{org 'splent-io', package '{F}reset'}}
constraints
	reset => mail
	reset => auth
	mail => auth
	approval => signup
"""


@pytest.fixture
def product(tmp_path, monkeypatch):
    app = tmp_path / "shop_app"
    names = {"reset": ["auth>=1.2", "mail"], "mail": ["auth"], "auth": []}
    entries = [f"splent-io/{F}{name}" for name in names]
    for name, needs in names.items():
        here = app / "features" / "splent_io" / f"{F}{name}"
        here.mkdir(parents=True)
        (here / "pyproject.toml").write_text(
            f'[project]\nname = "{F}{name}"\n'
            f"[tool.splent.contract.requires]\nfeatures = {json.dumps(needs)}\n"
        )
        (tmp_path / f"{F}{name}").symlink_to(here, target_is_directory=True)
    (app / "pyproject.toml").write_text(
        f'[project]\nname = "shop_app"\n[tool.splent]\nfeatures = {json.dumps(entries)}\n'
    )
    (tmp_path / "shop.uvl").write_text(MODEL)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "shop_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return tmp_path, app, entries


def _resolver():
    from splent_framework.managers.feature_order import FeatureLoadOrderResolver

    return FeatureLoadOrderResolver()


def test_the_order_needs_no_rule(product):
    pytest.importorskip("splent_framework.starts")  # splent_framework 1.50
    _, app, entries = product
    facts = refinement_facts.load_order_facts(app, entries)
    ordered = _resolver().resolve(entries, None, **facts)
    assert [e.split(F)[1] for e in ordered] == ["auth", "mail", "reset"]


def test_an_older_framework_orders_as_it_did(product, monkeypatch):
    from splent_framework.managers.feature_manager import FeatureManager

    monkeypatch.delattr(FeatureManager, "read_requires", raising=False)
    _, app, entries = product
    assert refinement_facts.load_order_facts(app, entries) == {"refines": {}}


def test_a_rollback_knows_who_needs_it(product):
    pytest.importorskip("splent_framework.starts")
    _, app, _ = product
    assert _declared_dependents(f"{F}mail", str(app)) == [f"{F}reset"]


def test_the_table_of_feature_order_joins_both(product):
    root, _, _ = product
    found = _build_requires_map(
        str(root / "shop.uvl"), {f"{F}mail": [f"{F}auth"], f"{F}notes": [f"{F}mail"]}
    )
    assert found[f"{F}mail"] == [f"{F}auth"]
    assert found[f"{F}notes"] == [f"{F}mail"]
    assert found[f"{F}reset"] == [f"{F}mail", f"{F}auth"]


def test_the_image_carries_what_each_one_requires(product):
    root, _, entries = product
    features = _contracts_snapshot(str(root), entries)["features"]
    assert features[f"{F}reset"]["requires"] == {"features": ["auth>=1.2", "mail"]}
    assert features[f"{F}auth"]["requires"] == {"features": []}


def test_the_tree_says_what_a_product_lacks(product):
    pytest.importorskip("flamapy.metamodels.fm_metamodel")
    root, _, _ = product
    path = root / "shop.uvl"
    path.write_text(MODEL.split("constraints")[0] + "constraints\n\treset => mail\n")
    found = implications_of(str(path))
    assert ("shop", "auth") in found and ("approval", "signup") in found
    assert ("reset", "mail") in found
    assert not [pair for pair in found if "people" in pair]


def test_the_rules_that_say_nothing_can_all_go(product):
    pytest.importorskip("flamapy.metamodels.pysat_metamodel")
    root, _, _ = product
    path = root / "shop.uvl"
    path.write_text(MODEL.replace("	reset => mail\n", "	reset => mail\n" * 2))
    found = review(str(path))
    assert found.telling == ["reset => mail"]
    assert found.idle == [
        "reset => mail",
        "reset => auth",
        "mail => auth",
        "approval => signup",
    ]


def test_only_a_rule_that_says_something_is_proposed(product):
    pytest.importorskip("flamapy.metamodels.pysat_metamodel")
    root, _, _ = product
    pairs = [("mail", "auth"), ("approval", "signup"), ("mail", "signup")]
    assert breakable(str(root / "shop.uvl"), pairs) == [("mail", "signup")]
