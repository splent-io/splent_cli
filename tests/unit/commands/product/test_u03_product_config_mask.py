"""product:config masks secrets unless --show-secrets is given.

Every upper-case key was printed with repr(), so MAIL_PASSWORD, a feature's
*_SECRET_KEY and the user:password inside SQLALCHEMY_DATABASE_URI came out in
clear, in the table and in the overwritten-keys section alike. SECRET_KEY was
hidden only because it sits among the Flask internals, and --all showed it.
"""

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_config import product_config

DB_PASSWORD = "S3cr3tPw"
MAIL_PASSWORD = "hunter2-mail-pw"
TURNSTILE = "0x4AAAAAAAsecretTS"
FLASK_SECRET = "prod-secret-key-123"
OLD_MAIL_PASSWORD = "old-mail-pw-9"
SECRETS = (DB_PASSWORD, MAIL_PASSWORD, TURNSTILE, FLASK_SECRET, OLD_MAIL_PASSWORD)


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


@pytest.fixture(autouse=True)
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    fake = MagicMock()
    fake.config = {
        "SQLALCHEMY_DATABASE_URI": f"mysql+pymysql://innosoft:{DB_PASSWORD}@db:3306/x",
        "MAIL_PASSWORD": MAIL_PASSWORD,
        "MAIL_SERVER": "smtp.example.org",
        "TURNSTILE_SECRET_KEY": TURNSTILE,
        "SECRET_KEY": FLASK_SECRET,
        "JSON_SORT_KEYS": False,
        "API_KEY_HEADER": "",
    }
    fake.extensions = {
        "splent_config_trace": {
            "MAIL_PASSWORD": {
                "source": "splent_io.splent_feature_mail",
                "action": "overwritten",
                "prev_source": "product",
                "prev_value": OLD_MAIL_PASSWORD,
                "value": MAIL_PASSWORD,
            },
            "SQLALCHEMY_DATABASE_URI": {
                "source": "product",
                "action": "overwritten",
                "prev_source": "framework",
                "prev_value": f"mysql://u:{DB_PASSWORD}@old/x",
                "value": f"mysql+pymysql://innosoft:{DB_PASSWORD}@db:3306/x",
            },
        }
    }
    monkeypatch.setattr(
        "splent_cli.utils.dynamic_imports.get_app", lambda: fake, raising=False
    )
    return fake


def _line(output: str, key: str) -> str:
    return next(x for x in output.splitlines() if x.strip().startswith(key))


def test_config_redacts_secrets(runner):
    result = runner.invoke(product_config, ["--all"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    for secret in SECRETS:
        assert secret not in result.output
    assert "mysql+pymysql://innosoft:****@db:3306/x" in result.output
    # 15 characters: one shown at each end, never more than a quarter.
    assert "'h****w'" in _line(result.output, "MAIL_PASSWORD")
    assert "SECRET_KEY" in result.output  # --all still lists it, masked
    # Not secrets: shown as they are.
    assert "'smtp.example.org'" in result.output
    assert "False" in _line(result.output, "JSON_SORT_KEYS")
    assert "''" in _line(result.output, "API_KEY_HEADER")


def test_overwrite_lines_are_redacted(runner):
    result = runner.invoke(product_config, [], catch_exceptions=False)
    overwrites = result.output.split("Overwritten keys:")[1]
    assert "MAIL_PASSWORD: 'o****9' (product)" in overwrites
    assert "mysql://u:****@old/x" in overwrites
    for secret in SECRETS:
        assert secret not in overwrites


def test_show_secrets_reveals_them(runner):
    result = runner.invoke(
        product_config, ["--all", "--show-secrets"], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    for secret in (DB_PASSWORD, MAIL_PASSWORD, TURNSTILE, FLASK_SECRET):
        assert secret in result.output
    assert OLD_MAIL_PASSWORD in result.output.split("Overwritten keys:")[1]


def test_a_note_says_values_are_masked(runner):
    masked = runner.invoke(product_config, [], catch_exceptions=False)
    assert "Secret values are masked, use --show-secrets to reveal them." in (
        masked.output
    )
    shown = runner.invoke(product_config, ["--show-secrets"], catch_exceptions=False)
    assert "use --show-secrets" not in shown.output


def test_a_secret_the_schema_marks_is_masked_whatever_its_name(runner, app):
    """ZENODO_ACCESS has no SECRET, PASS or TOKEN in its name: only the
    feature's [tool.splent.config_schema] says it is a secret (P10)."""
    app.config["ZENODO_ACCESS"] = "zenodo-credential-42"
    app.extensions["splent_config_trace"]["ZENODO_ACCESS"] = {
        "source": "operator environment",
        "layer": "environment",
        "action": "set",
        "param": "secret",
        "secret": True,
        "value": "zenodo-credential-42",
    }
    result = runner.invoke(product_config, [], catch_exceptions=False)
    assert "zenodo-credential-42" not in result.output
    assert "'ze****42'" in _line(result.output, "ZENODO_ACCESS")


def test_drift_is_said(runner, app):
    app.config["CAPTCHA_FORMS"] = ["contact"]
    app.extensions["splent_config_trace"]["CAPTCHA_FORMS"] = {
        "source": "operator environment",
        "layer": "environment",
        "action": "set",
        "value": ["contact"],
        "drift": True,
        "overruled_source": "product pyproject ([tool.splent.config])",
        "overruled_value": ["signup"],
    }
    result = runner.invoke(product_config, [], catch_exceptions=False)
    drift = result.output.split("Drift")[1]
    assert "CAPTCHA_FORMS: ['signup'] (product pyproject" in drift
    assert "['contact'] (operator environment)" in drift
    # The trace's own source, not a feature called "config])".
    assert "operator environment" in _line(result.output, "CAPTCHA_FORMS")
