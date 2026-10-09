"""product:derive (and product:build) run the product part of product:validate
phase 4 in their pre-flight, next to the configuration and contract checks.

Colliding refiners would stop the product at boot, so the pre-flight stops
the derivation before anything is built or started.
"""

from __future__ import annotations

from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from tests.unit.utils.refine_workspace import entry, feature, product

SAT = "splent_cli.commands.product.product_validate._run_sat_check"
COMPAT = "splent_cli.commands.product.product_validate._run_compat_check"

BASE = "splent_feature_notes"
A = "splent_feature_notes_a"
B = "splent_feature_notes_b"


def _mixin(body):
    return f"from splent_framework.db import db\n\n\nclass Mixin:\n    {body}\n"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    feature(
        tmp_path,
        BASE,
        extensible={"models": ["Notes"]},
        models_py=(
            "from splent_framework.db import db\n\n\nclass Notes(db.Model):\n"
            "    id = db.Column(db.Integer, primary_key=True)\n"
        ),
    )
    return tmp_path


def _refiner(ws, name, body):
    feature(ws, name, refines=BASE, models={"Notes": "Mixin"}, models_py=_mixin(body))


def _preflight():
    from splent_cli.services.preflight import run_preflight

    @click.command()
    def cmd():
        raise SystemExit(0 if run_preflight(interactive=True) else 2)

    with (
        patch(SAT, return_value=(True, {"x"}, set(), None)),
        patch(COMPAT, return_value=([], [], [])),
    ):
        result = CliRunner(mix_stderr=False).invoke(cmd, standalone_mode=False)
    return result, result.output + (result.stderr or "")


def test_colliding_refiners_stop_the_pre_flight(ws):
    _refiner(ws, A, "tags = db.Column(db.String(5))")
    _refiner(ws, B, "tags = db.Column(db.Text)")
    product(ws, "test_app", [entry(BASE), entry(A), entry(B)])

    result, out = _preflight()

    assert result.exit_code == 2, out
    assert f"refiners [attribute-twice] {A} and {B} both add tags" in out
    assert "run 'splent product:validate' to inspect" in out
    assert "Traceback" not in out


def test_refiners_that_do_not_collide_pass(ws):
    _refiner(ws, A, "tags = db.Column(db.String(5))")
    _refiner(ws, B, "owner = db.Column(db.Integer)")
    product(ws, "test_app", [entry(BASE), entry(A), entry(B)])

    result, out = _preflight()

    assert result.exit_code == 0, out
    assert "refiners no collisions detected (2 refiners)" in out


def test_a_crash_in_the_refinement_check_is_not_a_pass(ws):
    product(ws, "test_app", [entry(BASE)])

    with patch(
        "splent_cli.commands.product.product_validate._run_refinement_check",
        side_effect=RuntimeError("reader exploded"),
    ):
        result, out = _preflight()

    assert result.exit_code == 2, out
    assert "refiners check crashed: reader exploded" in out
