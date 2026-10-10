"""product:build refuses to build releases the workspace has not resolved.

On the marketplace server the pinned releases were not in .splent_cache, so
the build read each feature's settings from the old checkouts at the
workspace root. The .env.deploy.example it wrote lost 36 settings, among them
UVLHUB_API_KEY and every spl_registry setting, and the image carried
features/ links naming the July versions. The build printed a yellow line per
feature and carried on. It now stops and says to run product:resolve.
"""

from click.testing import CliRunner

from splent_cli.commands.product.product_build import product_build, unresolved_pins
from tests.conftest import link_pinned_feature

APP = "test_app"


def _product(ws, features):
    listed = ", ".join(f'"{f}"' for f in features)
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n"
    )


def _cache_only(ws, name_ver):
    path = ws / ".splent_cache" / "features" / "splent_io" / name_ver
    path.mkdir(parents=True)
    (path / "pyproject.toml").write_text('[project]\nname = "x"\n')


class TestUnresolvedPins:
    def test_a_release_missing_from_the_cache(self, product_workspace):
        problems = unresolved_pins(
            str(product_workspace), APP, ["splent-io/splent_feature_auth@v1.19.1"]
        )
        assert problems == [("splent_feature_auth@v1.19.1", "not in .splent_cache")]

    def test_a_cached_release_the_product_does_not_link(self, product_workspace):
        _cache_only(product_workspace, "splent_feature_auth@v1.19.1")
        problems = unresolved_pins(
            str(product_workspace), APP, ["splent-io/splent_feature_auth@v1.19.1"]
        )
        assert problems == [
            ("splent_feature_auth@v1.19.1", f"not linked in {APP}/features/")
        ]

    def test_a_link_to_another_version_does_not_count(self, product_workspace):
        link_pinned_feature(product_workspace, APP, "splent_feature_auth@v1.6.2")
        _cache_only(product_workspace, "splent_feature_auth@v1.19.1")
        problems = unresolved_pins(
            str(product_workspace), APP, ["splent-io/splent_feature_auth@v1.19.1"]
        )
        assert [name for name, _ in problems] == ["splent_feature_auth@v1.19.1"]

    def test_a_resolved_release_passes(self, product_workspace):
        link_pinned_feature(product_workspace, APP, "splent_feature_auth@v1.19.1")
        assert (
            unresolved_pins(
                str(product_workspace),
                APP,
                ["splent-io/splent_feature_auth@v1.19.1"],
            )
            == []
        )

    def test_an_editable_feature_is_not_checked(self, product_workspace):
        assert (
            unresolved_pins(
                str(product_workspace), APP, ["splent-io/splent_feature_notes"]
            )
            == []
        )


class TestProductBuild:
    def test_it_stops_before_writing_anything(self, product_workspace):
        ws = product_workspace
        (ws / APP / "docker" / "docker-compose.prod.yml").write_text("services: {}")
        _product(
            ws,
            [
                "splent-io/splent_feature_auth@v1.19.1",
                "splent-io/splent_feature_apikeys@v0.2.1",
            ],
        )
        link_pinned_feature(ws, APP, "splent_feature_auth@v1.19.1")

        result = CliRunner(mix_stderr=False).invoke(
            product_build, ["--skip-preflight", "--no-image"]
        )

        assert result.exit_code == 1
        assert "splent_feature_apikeys@v0.2.1  not in .splent_cache" in result.output
        assert "splent_feature_auth" not in result.output.split("resolved")[-1]
        assert "Run splent product:resolve and build again." in result.output
        assert not (ws / APP / "docker" / ".env.deploy.example").exists()
