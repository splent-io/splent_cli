"""product:release refuses to run while any feature is editable.

The guard used to read [tool.splent].features alone, so an editable entry in
features_dev or features_prod passed and the release shipped an unpinned
feature in one of its environments. Every list is a list the product runs.
"""

import pytest

from splent_cli.commands.product.product_release import _guard_all_features_pinned


def _product(tmp_path, **lists):
    product = tmp_path / "my_app"
    product.mkdir()
    body = '[project]\nname = "my_app"\nversion = "1.0.0"\n\n[tool.splent]\n'
    for key, entries in lists.items():
        body += f"{key} = [" + ", ".join(f'"{e}"' for e in entries) + "]\n"
    (product / "pyproject.toml").write_text(body)
    return str(product)


class TestGuardAllFeaturesPinned:
    def test_pinned_in_every_list_passes(self, tmp_path):
        path = _product(
            tmp_path,
            features=["splent_io/splent_feature_auth@v1.0.0"],
            features_dev=["splent_io/splent_feature_debug@v0.1.0"],
            features_prod=["splent_io/splent_feature_cloudflare@v0.2.0"],
        )
        _guard_all_features_pinned(path)

    def test_no_features_at_all_passes(self, tmp_path):
        _guard_all_features_pinned(_product(tmp_path))

    @pytest.mark.parametrize("key", ["features", "features_dev", "features_prod"])
    def test_an_editable_entry_in_any_list_aborts_and_names_the_list(
        self, tmp_path, capsys, key
    ):
        lists = {"features": ["splent_io/splent_feature_auth@v1.0.0"]}
        lists[key] = lists.get(key, []) + ["splent_io/splent_feature_notes"]
        path = _product(tmp_path, **lists)

        with pytest.raises(SystemExit) as exc:
            _guard_all_features_pinned(path)

        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "Cannot release" in out
        assert "splent_io/splent_feature_notes" in out
        assert f"[tool.splent].{key}" in out
        # The pinned one is not reported.
        assert "splent_feature_auth" not in out
        assert "splent feature:attach" in out

    def test_the_legacy_features_list_is_still_checked(self, tmp_path, capsys):
        product = tmp_path / "my_app"
        product.mkdir()
        (product / "pyproject.toml").write_text(
            '[project]\nname = "my_app"\nversion = "1.0.0"\n'
            "[project.optional-dependencies]\n"
            'features = ["splent_io/splent_feature_notes"]\n'
        )

        with pytest.raises(SystemExit) as exc:
            _guard_all_features_pinned(str(product))

        assert exc.value.code == 1
        assert "splent_io/splent_feature_notes" in capsys.readouterr().out
