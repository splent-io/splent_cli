"""product:validate phase 4, refinement.

The product's refiners are checked against each other and against their
bases before the product boots, with the framework's conflict rules. Any
conflict fails the product. Then every pair of refiners of the SPL is
checked the same way; a pair that collides and that the UVL allows in one
product is a warning that names the constraint to add, and features with no
local copy are listed once as not checked.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_validate import product_validate
from tests.unit.utils.refine_workspace import entry, feature, product, uvl_model

BASE = "splent_feature_notes"
A = "splent_feature_notes_a"
B = "splent_feature_notes_b"
C = "splent_feature_notes_c"

MODELS = """
from splent_framework.db import db


class Notes(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(50))
"""


def _mixin(name, body):
    return f"from splent_framework.db import db\n\n\nclass {name}:\n    {body}\n"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    feature(
        tmp_path,
        BASE,
        extensible={"models": ["Notes"]},
        models_py=MODELS,
    )
    return tmp_path


def _refiner(ws, name, body):
    feature(
        ws,
        name,
        refines=BASE,
        models={"Notes": "Mixin"},
        models_py=_mixin("Mixin", body),
    )


def _product(ws, names, constraints=(), spl=("notes", "notes_a", "notes_b")):
    uvl = uvl_model(
        "app", list(spl), [f"{n} => notes" for n in spl[1:]] + list(constraints)
    )
    return product(ws, "test_app", [entry(n) for n in names], uvl=uvl)


def _run(*args):
    result = CliRunner(mix_stderr=False).invoke(product_validate, list(args))
    return result, result.output + (result.stderr or "")


def test_a_clean_product_passes(ws):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _product(ws, [BASE, A], spl=("notes", "notes_a"))

    result, out = _run("--only", "refinement")

    assert result.exit_code == 0, out
    assert "4. Refinement" in out
    assert "No collisions between the refiners of this product (1 refiner)" in out
    assert "Product is valid." in out


def test_colliding_refiners_fail_the_product(ws):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _refiner(ws, B, "tags = db.Column(db.Text)")
    _product(ws, [BASE, A, B])

    result, out = _run("--only", "refinement")

    assert result.exit_code == 2, out
    assert "[attribute-twice]" in out
    assert f"{A} and {B} both add tags to the model Notes" in out
    assert "Product validation failed." in out


def test_the_phase_comes_after_the_other_three(ws):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _product(ws, [BASE, A], spl=("notes", "notes_a"))
    mod = "splent_cli.commands.product.product_validate"

    with (
        patch(f"{mod}._run_sat_check", return_value=(True, {"x"}, set(), "m.uvl")),
        patch(f"{mod}._run_compat_check", return_value=([], [], [])),
        patch(f"{mod}._run_deps_check", return_value=([], 0)),
    ):
        result, out = _run()

    assert result.exit_code == 0, out
    assert out.index("3. Dependencies") < out.index("4. Refinement")


def test_only_accepts_refinement():
    result, out = _run("--help")

    assert "refinement" in out


def test_a_refiner_without_a_local_copy_is_reported_not_failed(ws):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    entries = [entry(BASE), entry(A), entry(B, "v9.9.9")]
    uvl = uvl_model("app", ["notes", "notes_a", "notes_b"])
    product(ws, "test_app", entries, uvl=uvl)

    result, out = _run("--only", "refinement")

    assert result.exit_code == 0, out
    assert f"{B} was not checked, there is no local copy of it" in out


def test_a_declaration_error_fails_the_product(ws):
    feature(ws, A, refines=BASE, overrides={"services": ["NotesService"]})
    _product(ws, [BASE, A], spl=("notes", "notes_a"))

    result, out = _run("--only", "refinement")

    assert result.exit_code == 2, out
    assert "does not declare it as extensible" in out


# ---------------------------------------------------------------------------
# Across the SPL
# ---------------------------------------------------------------------------


@pytest.fixture
def sat():
    pytest.importorskip("flamapy")


def test_a_pair_the_uvl_allows_is_a_warning(ws, sat):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _refiner(ws, B, "tags = db.Column(db.Text)")
    _product(ws, [BASE, A])

    result, out = _run("--only", "refinement")

    assert result.exit_code == 0, out
    assert (
        "The UVL model allows notes_a and notes_b in one product, and they "
        "collide. Add !(notes_a & notes_b) to its constraints." in out
    )
    assert f"{A} and {B} both add tags" in out
    assert "Product is valid." in out


def test_a_pair_the_uvl_excludes_is_fine(ws, sat):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _refiner(ws, B, "tags = db.Column(db.Text)")
    _product(ws, [BASE, A], constraints=["!(notes_a & notes_b)"])

    result, out = _run("--only", "refinement")

    assert result.exit_code == 0, out
    assert "allows notes_a and notes_b" not in out
    assert (
        "No pair of refiners the UVL model allows together collides (2 refiners)" in out
    )


def test_a_pair_already_in_the_product_is_not_repeated(ws, sat):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _refiner(ws, B, "tags = db.Column(db.Text)")
    _product(ws, [BASE, A, B])

    result, out = _run("--only", "refinement")

    assert result.exit_code == 2, out
    assert "allows notes_a and notes_b" not in out
    assert "No other pair of refiners the UVL model allows together collides" in out


def test_spl_features_without_a_local_copy_are_listed_once(ws, sat):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    _product(ws, [BASE, A], spl=("notes", "notes_a", "notes_b", "notes_c"))

    result, out = _run("--only", "refinement")

    assert result.exit_code == 0, out
    assert out.count("not checked") == 1
    assert (
        "notes_b and notes_c were not checked across the SPL, there is no local copy of them"
        in out
    )


def test_without_a_uvl_model_the_spl_part_is_skipped(ws):
    _refiner(ws, A, "tags = db.Column(db.String(50))")
    product(ws, "test_app", [entry(BASE), entry(A)])

    result, out = _run("--only", "refinement")

    assert result.exit_code == 0, out
    assert "No collisions between the refiners of this product" in out
    assert "The SPL was not checked" in out
