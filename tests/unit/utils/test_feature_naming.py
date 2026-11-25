"""A feature is never named after the product that uses it.

A product carried eight refiners named after it: markup, texts and patches
only it wanted, which no other product could choose, while the base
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
    for name in ("acmehub_splent", "acme_app", "wiki_app", "splent_marketplace_app"):
        _product(tmp_path, name)
    _feature(tmp_path, "splent_feature_auth")

    assert product_brands(tmp_path) == {
        "acmehub": "acmehub_splent",
        "acme": "acme_app",
        "wiki": "wiki_app",
    }


def test_a_name_ending_in_a_brand_is_named_after_that_product(tmp_path):
    _product(tmp_path, "acmehub_splent")

    assert product_suffix("splent_feature_auth_acmehub", tmp_path) == "acmehub_splent"
    assert product_suffix("splent_feature_auth", tmp_path) is None


def test_the_brand_alone_is_a_domain_not_a_suffix(tmp_path):
    _product(tmp_path, "marketplace_app")

    assert product_suffix("splent_feature_marketplace", tmp_path) is None


def test_feature_create_refuses_a_product_suffix(tmp_path, monkeypatch):
    from splent_cli.commands.feature.feature_create import make_feature

    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    _product(tmp_path, "acmehub_splent")

    result = CliRunner().invoke(make_feature, ["splent-io/splent_feature_team_acmehub"])

    assert result.exit_code == 1
    assert "named after the product acmehub_splent" in result.output
    assert not (tmp_path / "splent_feature_team_acmehub").exists()


def test_validate_warns_about_the_ones_already_there(tmp_path):
    from splent_cli.commands.feature.feature_compat import naming_findings

    _product(tmp_path, "acmehub_splent")
    (tmp_path / "acmehub_splent" / "pyproject.toml").write_text(
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_auth", '
        '"splent-io/splent_feature_auth_acmehub"]\n'
    )

    [finding] = naming_findings(str(tmp_path), str(tmp_path / "acmehub_splent"))

    assert finding["severity"] == "warning"
    assert finding["features"] == ["auth_acmehub"]
