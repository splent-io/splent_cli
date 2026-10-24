"""product:validate phase 6, the product's [tool.splent.config] (01 §5.2 P2).

Before, nothing compared the values a product decides with the keys its
features read: a misspelt key went to the environment where nobody read
it, and a value of the wrong type reached a feature that kept its default.
The pre-flight of product:derive and product:build runs the same check and
stops on its errors.
"""

from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_validate import product_validate

APP = "test_app"

MEDIA = """
[tool.splent.config]
MEDIA_MAX_UPLOAD_SIZE = "100M"

[tool.splent.config_schema]
MEDIA_MAX_UPLOAD_SIZE = { type = "size", bind = "deploy" }
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    feature = tmp_path / "splent_feature_media"
    feature.mkdir()
    (feature / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_media"\n' + MEDIA
    )
    return tmp_path


def product(ws, config):
    root = ws / APP
    root.mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_media"]\n\n'
        f"[tool.splent.config]\n{config}"
    )


def validate():
    result = CliRunner(mix_stderr=False).invoke(product_validate, ["--only", "params"])
    return result, result.output + (result.stderr or "")


def test_a_value_that_fits(ws):
    product(ws, 'MEDIA_MAX_UPLOAD_SIZE = "20M"\n')
    result, out = validate()
    assert result.exit_code == 0, out
    assert "6. Parameters" in out
    assert "Every value checked fits its feature's schema (1 value)" in out
    assert "Product is valid" in out


def test_a_value_that_does_not_fit_fails_naming_feature_key_expected_and_got(ws):
    product(ws, 'MEDIA_MAX_UPLOAD_SIZE = "20Q"\n')
    result, out = validate()
    assert result.exit_code == 2, out
    assert (
        "MEDIA_MAX_UPLOAD_SIZE (media): expected a size (100M, 1G or a number "
        "of bytes), got '20Q'"
    ) in out
    assert "Product validation failed" in out


def test_a_misspelt_key_fails_when_every_feature_has_a_schema(ws):
    product(ws, 'MEDIA_MAX_UPLOAD_SIZ = "20M"\n')
    result, out = validate()
    assert result.exit_code == 2, out
    assert "MEDIA_MAX_UPLOAD_SIZ is declared by no feature of this product" in out


def _preflight():
    from splent_cli.services.preflight import run_preflight

    @click.command()
    def cmd():
        raise SystemExit(0 if run_preflight(interactive=True) else 2)

    validate = "splent_cli.commands.product.product_validate"
    with (
        patch(f"{validate}._run_sat_check", return_value=(True, {"x"}, set(), None)),
        patch(f"{validate}._run_compat_check", return_value=([], [], [])),
    ):
        result = CliRunner(mix_stderr=False).invoke(cmd, standalone_mode=False)
    return result, result.output + (result.stderr or "")


def test_the_pre_flight_stops_on_a_value_that_does_not_fit(ws):
    product(ws, 'MEDIA_MAX_UPLOAD_SIZE = "20Q"\n')
    result, out = _preflight()
    assert result.exit_code == 2, out
    assert "params   MEDIA_MAX_UPLOAD_SIZE (media): expected a size" in out


def test_the_pre_flight_passes_a_value_that_fits(ws):
    product(ws, 'MEDIA_MAX_UPLOAD_SIZE = "20M"\n')
    result, out = _preflight()
    assert result.exit_code == 0, out
    assert "params   1 value fits the features' schemas" in out
