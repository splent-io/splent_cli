"""check:images lists the images the product would deploy by a tag.

It reads the compose file the build uses, the product's and each declared
feature's, at the copy the product runs. It reports and exits 0, and
--strict exits 1, which the product's CI runs without failing the job.
"""

from click.testing import CliRunner

from splent_cli.commands.check.check_images import check_images
from tests.conftest import link_pinned_feature

DIGEST = "@sha256:" + "c" * 64


def _product(workspace, features):
    entries = ", ".join(f'"{e}"' for e in features)
    (workspace / "test_app" / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{entries}]\n"
    )


def _pinned(workspace, compose):
    link = link_pinned_feature(workspace, "test_app", "splent_feature_redis@v1.0.0")
    (link / "docker").mkdir(exist_ok=True)
    (link / "docker" / "docker-compose.prod.yml").write_text(compose)


def test_a_floating_image_is_listed_under_its_feature(product_workspace):
    _product(product_workspace, ["splent_io/splent_feature_redis@v1.0.0"])
    _pinned(product_workspace, "services:\n  redis:\n    image: redis:7.4\n")

    result = CliRunner().invoke(check_images, [])

    assert result.exit_code == 0, result.output
    assert "splent_feature_redis@v1.0.0" in result.output
    assert "redis: redis:7.4 (tag 7.4 without a digest)" in result.output
    assert "splent feature:outdated" in result.output


def test_strict_fails_when_one_floats(product_workspace):
    _product(product_workspace, ["splent_io/splent_feature_redis@v1.0.0"])
    _pinned(product_workspace, "services:\n  redis:\n    image: redis\n")

    assert CliRunner().invoke(check_images, ["--strict"]).exit_code == 1


def test_a_pinned_product_passes_strict(product_workspace):
    _product(product_workspace, ["splent_io/splent_feature_redis@v1.0.0"])
    _pinned(
        product_workspace,
        "services:\n  redis:\n    image: redis:7.4.12" + DIGEST + "\n",
    )

    result = CliRunner().invoke(check_images, ["--strict"])

    assert result.exit_code == 0, result.output
    assert "Every image is pinned by digest" in result.output


def test_a_feature_with_no_local_copy_is_said(product_workspace):
    _product(product_workspace, ["splent_io/splent_feature_gone@v1.0.0"])

    result = CliRunner().invoke(check_images, ["--strict"])

    assert result.exit_code == 0, result.output
    assert "Not read, no local copy: splent_feature_gone@v1.0.0" in result.output
