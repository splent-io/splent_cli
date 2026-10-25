"""The scaffold's shell shows what a view flashed before it redirected.

A product made with product:create starts with it, and so does the neutral
app a feature's tests run in, where a test that reads a flash after a
redirect found nothing to read.
"""

from pathlib import Path


def test_the_scaffold_shell_renders_flashed_messages():
    from splent_cli.utils.path_utils import PathUtils

    template = Path(PathUtils.get_splent_cli_templates_dir()) / (
        "product/product_base_template.html"
    )
    assert "get_flashed_messages(with_categories=true)" in template.read_text()
