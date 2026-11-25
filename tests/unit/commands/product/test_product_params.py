"""product:params shows each parameter, its value and its layer (01 §5.2 P8).

The parameters a product's features declare in [tool.splent.config_schema]
were visible only by booting the app (product:config), with every other key
of app.config around them. product:params reads the files: each feature's
default, the product's [tool.splent.config] and the environment the
product's container gets, resolved as the framework resolves them at boot.
"""

import textwrap

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_params import product_params
from splent_cli.utils.feature_params import (
    DEFAULT,
    ENVIRONMENT,
    PRODUCT,
    read_features,
    resolve_values,
)

APP = "test_app"

MAIL = """
[tool.splent.config]
MAIL_HOST = "localhost"
MAIL_PORT = 25
MAIL_PASSWORD = ""
MAIL_FOOTER = "Sent by the hub"

[tool.splent.config_schema]
MAIL_HOST = { type = "str", bind = "deploy" }
MAIL_PORT = { type = "int", min = 1, max = 65535, bind = "deploy" }
MAIL_PASSWORD = { type = "secret" }
MAIL_FOOTER = { type = "str", bind = "derivation" }
MAIL_SENDER = { type = "str", bind = "deploy", required = true }
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    for name, tables in (("mail", MAIL), ("notes", "")):
        root = tmp_path / f"splent_feature_{name}"
        root.mkdir()
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "splent_feature_{name}"\n' + tables
        )
    return tmp_path


def product(ws, config="", env=None):
    root = ws / APP
    (root / "docker").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\n\n[tool.splent]\nfeatures = '
        '["splent-io/splent_feature_mail", "splent-io/splent_feature_notes"]\n\n'
        f"[tool.splent.config]\n{textwrap.dedent(config)}"
    )
    if env is not None:
        (root / "docker" / ".env").write_text(textwrap.dedent(env))


def _resolved(ws, config=None, environment=None):
    features = read_features(str(ws), ["splent-io/splent_feature_mail"])
    return {
        r.param.key: r
        for r in resolve_values(features, config or {}, environment or {})
    }


class TestResolution:
    def test_the_default_is_the_features(self, ws):
        found = _resolved(ws)

        assert (found["MAIL_PORT"].value, found["MAIL_PORT"].layer) == (25, DEFAULT)

    def test_the_product_decides_over_the_default(self, ws):
        found = _resolved(ws, {"MAIL_PORT": 2525})

        assert (found["MAIL_PORT"].value, found["MAIL_PORT"].layer) == (2525, PRODUCT)

    def test_the_deployment_decides_over_the_product(self, ws):
        found = _resolved(ws, {"MAIL_PORT": 2525}, {"MAIL_PORT": "587"})

        assert (found["MAIL_PORT"].value, found["MAIL_PORT"].layer) == (
            "587",
            ENVIRONMENT,
        )
        assert not found["MAIL_PORT"].drift

    def test_what_product_env_merged_is_not_the_environments(self, ws):
        """docker/.env carries the product's value and every default."""
        found = _resolved(
            ws, {"MAIL_PORT": 2525}, {"MAIL_PORT": "2525", "MAIL_HOST": "localhost"}
        )

        assert found["MAIL_PORT"].layer == PRODUCT
        assert found["MAIL_HOST"].layer == DEFAULT

    def test_a_stale_merge_of_the_default_loses_to_the_product(self, ws):
        found = _resolved(ws, {"MAIL_PORT": 2525}, {"MAIL_PORT": "25"})

        assert found["MAIL_PORT"].layer == PRODUCT

    def test_the_environment_over_a_derivation_value_is_drift(self, ws):
        found = _resolved(ws, {}, {"MAIL_FOOTER": "Sent by someone else"})

        assert found["MAIL_FOOTER"].layer == ENVIRONMENT
        assert found["MAIL_FOOTER"].drift

    def test_a_value_the_boot_refuses_is_said(self, ws):
        found = _resolved(ws, {"MAIL_PORT": 0}, {"MAIL_HOST": ""})

        assert "stops the boot" in found["MAIL_PORT"].problem
        assert found["MAIL_HOST"].problem == ""

    def test_a_required_value_nobody_sets(self, ws):
        assert "required" in _resolved(ws)["MAIL_SENDER"].problem


class TestTheCommand:
    def _run(self, *args):
        result = CliRunner(mix_stderr=False).invoke(product_params, list(args))
        return result, result.output + (result.stderr or "")

    def _row(self, out, key):
        return next(line for line in out.splitlines() if f" {key} " in line)

    def test_each_parameter_with_its_value_and_layer(self, ws):
        product(ws, "MAIL_FOOTER = 'Sent by acmehub'\n", "MAIL_PORT=587\n")

        result, out = self._run()

        assert result.exit_code == 0, out
        assert "Sent by acmehub" in self._row(out, "MAIL_FOOTER")
        assert "product" in self._row(out, "MAIL_FOOTER")
        assert "587" in self._row(out, "MAIL_PORT")
        assert "environment" in self._row(out, "MAIL_PORT")
        assert "localhost" in self._row(out, "MAIL_HOST")
        assert "default" in self._row(out, "MAIL_HOST")
        assert "environment: docker/.env" in out

    def test_a_secret_is_masked_unless_asked(self, ws):
        product(ws, env="MAIL_PASSWORD=a-long-mail-password-of-the-deployment\n")

        result, out = self._run()

        assert "a-long-mail-password" not in out
        assert "****" in self._row(out, "MAIL_PASSWORD")
        assert "--show-secrets" in out

        result, out = self._run("--show-secrets")

        assert "a-long-mail-password-of-the-deployment" in out

    def test_a_feature_without_a_schema_is_named(self, ws):
        product(ws)

        result, out = self._run()

        assert "Without a [tool.splent.config_schema], so not listed: notes" in out

    def test_the_problems_are_said(self, ws):
        product(ws, "MAIL_PORT = 0\n")

        result, out = self._run()

        assert result.exit_code == 0
        assert "MAIL_PORT (mail): the product's value stops the boot" in out
        assert "MAIL_SENDER (mail): required" in out

    def test_one_feature(self, ws):
        product(ws)

        result, out = self._run("--feature", "notes")

        assert result.exit_code == 0, out
        assert "MAIL_PORT" not in out

        result, out = self._run("--feature", "nope")

        assert result.exit_code == 1
        assert "nope is not a feature of test_app" in out

    def test_production_reads_deploy_env(self, ws):
        product(ws, env="MAIL_PORT=587\n")
        (ws / APP / "deploy").mkdir()
        (ws / APP / "deploy" / ".env").write_text("MAIL_PORT=465\n")

        result, out = self._run("--prod")

        assert "465" in self._row(out, "MAIL_PORT")
        assert "environment: deploy/.env" in out
