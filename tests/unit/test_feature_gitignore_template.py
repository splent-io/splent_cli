"""What the scaffold's .gitignore keeps out of a feature's repository.

It ignored every dist/ and every *.map, so the dist/ of a vendored npm
package, which is its source here and the path webpack resolves it through,
never reached the repository. dataset and hubfile un-ignored it by hand, and
feature:sync-template, which rewrites .gitignore, would have undone it.
"""

import shutil
import subprocess

import pytest

from splent_cli.utils.template_drift import feature_ctx, render_template

PACKAGE = "src/splent_io/splent_feature_demo"


@pytest.fixture
def ignored(tmp_path):
    """Which of some paths the rendered .gitignore makes git ignore."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(
        render_template(
            "feature/feature_.gitignore.j2",
            feature_ctx("splent_io", "splent_feature_demo"),
        )
    )

    def check(*paths):
        result = subprocess.run(
            ["git", "-C", str(tmp_path), "check-ignore", "--no-index", *paths],
            capture_output=True,
            text=True,
        )
        return set(result.stdout.split())

    return check


def test_the_package_build_and_the_webpack_output_stay_out(ignored):
    paths = [
        "dist/splent_feature_demo-1.0.0-py3-none-any.whl",
        "build/lib/x.py",
        f"{PACKAGE}/assets/dist/splent_feature_demo.bundle.js",
        f"{PACKAGE}/assets/dist/splent_feature_demo.bundle.js.map",
        f"{PACKAGE}/assets/node_modules/x/index.js",
    ]

    assert ignored(*paths) == set(paths)


def test_a_vendored_package_keeps_its_dist_and_its_maps(ignored):
    paths = [
        f"{PACKAGE}/assets/vendor/npm/antlr4/dist/antlr4.web.mjs",
        f"{PACKAGE}/assets/vendor/npm/@yaireo/tagify/dist/tagify.esm.js",
        f"{PACKAGE}/assets/vendor/npm/@yaireo/tagify/dist/tagify.esm.js.map",
        f"{PACKAGE}/assets/vendor/chart.umd.min.js.map",
        f"{PACKAGE}/assets/vendor/build/x.js",
    ]

    assert ignored(*paths) == set()
