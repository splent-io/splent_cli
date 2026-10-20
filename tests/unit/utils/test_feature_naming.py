"""A feature is never named after the product that uses it.

uvlhub_splent carried eight *_uvlhub refiners: markup, texts and patches
only uvlhub wanted, which no other product could choose, while the base
features never grew the slots and settings every product needed.
"""

from click.testing import CliRunner

from splent_cli.utils.feature_naming import product_brands, product_suffix


def _product(workspace, name):
    (workspace / name).mkdir()
    (workspace / name / "pyproject.toml").write_text("[tool.splent]\nfeatures = []\n")


def _feature(workspace, name):
    (workspace / name).mkdir()
    (workspace / name / "pyproject.toml").write_text(
        "[tool.splent]\n[tool.splent.contract]\n"
    )


def test_a_brand_is_the_product_name_without_generic_words(tmp_path):
    for name in ("uvlhub_splent", "innosoft_app", "egc_wiki", "splent_marketplace_app"):
        _product(tmp_path, name)
    _feature(tmp_path, "splent_feature_auth")

    assert product_brands(tmp_path) == {
        "uvlhub": "uvlhub_splent",
        "innosoft": "innosoft_app",
        "egc": "egc_wiki",
    }


def test_a_name_ending_in_a_brand_is_named_after_that_product(tmp_path):
    _product(tmp_path, "uvlhub_splent")

    assert product_suffix("splent_feature_auth_uvlhub", tmp_path) == "uvlhub_splent"
    assert product_suffix("splent_feature_auth", tmp_path) is None


def test_the_brand_alone_is_a_domain_not_a_suffix(tmp_path):
    _product(tmp_path, "marketplace_app")

    assert product_suffix("splent_feature_marketplace", tmp_path) is None


def test_feature_create_refuses_a_product_suffix(tmp_path, monkeypatch):
    from splent_cli.commands.feature.feature_create import make_feature

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    _product(tmp_path, "uvlhub_splent")

    result = CliRunner().invoke(make_feature, ["splent-io/splent_feature_team_uvlhub"])

    assert result.exit_code == 1
    assert "named after the product uvlhub_splent" in result.output
    assert not (tmp_path / "splent_feature_team_uvlhub").exists()


def test_validate_warns_about_the_ones_already_there(tmp_path):
    from splent_cli.commands.feature.feature_compat import naming_findings

    _product(tmp_path, "uvlhub_splent")
    (tmp_path / "uvlhub_splent" / "pyproject.toml").write_text(
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_auth", '
        '"splent-io/splent_feature_auth_uvlhub"]\n'
    )

    [finding] = naming_findings(str(tmp_path), str(tmp_path / "uvlhub_splent"))

    assert finding["severity"] == "warning"
    assert finding["features"] == ["auth_uvlhub"]
