"""check:product lists the app.config keys of the contracts, and fails on none.

Once the contracts of auth and theme listed the keys they read from
app.config among their env_vars, check:product (and doctor, which runs it)
failed in every product: none sets AUTH_LANDING_ENDPOINT, and a product may
leave theme's SITE_GALLERY or SITE_SPONSORS out on purpose. They are now
requires.config_keys, shown with whether the app has them.
"""

import types

import pytest
from click.testing import CliRunner

from splent_cli.commands.check.check_product import check_product
from splent_cli.utils import dynamic_imports


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    product = tmp_path / "test_app"
    (product / "docker").mkdir(parents=True)
    (product / "docker" / ".env").write_text("THEME_TOKENS={}\n")
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_theme"]\n'
    )
    feature = tmp_path / "splent_feature_theme"
    feature.mkdir()
    (feature / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_theme"\n\n'
        "[tool.splent.contract.requires]\n"
        'env_vars = ["THEME_TOKENS"]\n'
        'config_keys = ["SITE_GALLERY", "SITE_NAV", "SITE_SPONSORS"]\n'
    )
    return tmp_path


def _app_with(monkeypatch, config):
    app = types.SimpleNamespace(config=config, extensions={}, blueprints={})
    monkeypatch.setattr(dynamic_imports, "get_app", lambda: app)


def _section(output, title):
    return output.split(title, 1)[1].split("\n\n  ", 2)[1]


def test_a_key_the_product_leaves_alone_is_no_failure(ws, monkeypatch):
    _app_with(monkeypatch, {"SITE_NAV": []})

    result = CliRunner().invoke(check_product)

    assert "failed" not in result.output, result.output
    keys = _section(result.output, "Config Keys")
    assert "SITE_NAV" in keys and "✔ set" in keys
    assert "SITE_GALLERY" in keys and "the feature's default" in keys
    # And they are not env vars the product has to put in its .env.
    env = _section(result.output, "Env Vars")
    assert "THEME_TOKENS" in env
    assert "SITE_GALLERY" not in env and "missing" not in env


def test_without_the_app_the_keys_are_still_listed(ws, monkeypatch):
    def no_app():
        raise RuntimeError("no app in unit tests")

    monkeypatch.setattr(dynamic_imports, "get_app", no_app)

    result = CliRunner().invoke(check_product)

    assert "SITE_SPONSORS" in _section(result.output, "Config Keys")
    assert "app not built" in result.output
    assert "failed" not in result.output, result.output


def test_no_section_without_keys(ws, monkeypatch):
    _app_with(monkeypatch, {})
    pyproject = ws / "splent_feature_theme" / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text().replace(
            'config_keys = ["SITE_GALLERY", "SITE_NAV", "SITE_SPONSORS"]\n', ""
        )
    )

    result = CliRunner().invoke(check_product)

    assert "Config Keys" not in result.output
