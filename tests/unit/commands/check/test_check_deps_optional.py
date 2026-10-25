"""A feature's optional features need no UVL constraint.

A shell's header linked a citation page only when the product had it
(``{% if has_endpoint('citation.cite_us') %}``), and its contract listed
citation in requires.features_optional. check:deps and product:validate
phase 3 still read the url_for as a dependency with no constraint
('hub_shell imports citation (UNDECLARED)'), although the model rightly
leaves citation optional.
"""

from splent_cli.commands.check.check_deps import _optional_features


def _feature(tmp_path, requires):
    root = tmp_path / "splent_feature_shell"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.splent.contract.requires]\n" + requires)
    return str(root)


def test_the_contract_names_its_optional_features(tmp_path):
    root = _feature(tmp_path, 'features = ["auth"]\nfeatures_optional = ["notes"]\n')

    assert _optional_features(root) == {"splent_feature_notes"}


def test_a_version_range_is_left_out_of_the_name(tmp_path):
    root = _feature(
        tmp_path,
        'features_optional = ["notes>=0.5.0", "splent_feature_shop", "tags ~= 1.2"]\n',
    )

    assert _optional_features(root) == {
        "splent_feature_notes",
        "splent_feature_shop",
        "splent_feature_tags",
    }


def test_required_features_are_not_optional(tmp_path):
    root = _feature(tmp_path, 'features = ["auth", "theme"]\n')

    assert _optional_features(root) == set()


def test_a_feature_without_a_readable_pyproject_has_none(tmp_path):
    assert _optional_features(str(tmp_path / "missing")) == set()
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "pyproject.toml").write_text("[tool.splent\n")

    assert _optional_features(str(broken)) == set()
