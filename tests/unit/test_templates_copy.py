"""What the feature and product templates write is plain prose, no em dash.

The scaffold's example command said "Example command — replace with your
own.", and that first docstring line is what a contract publishes as the
command's help (commands_help), so it reached the marketplace card of every
feature that kept the example.
"""

from pathlib import Path

import pytest

from splent_cli.commands.feature.feature_release import infer_contract
from splent_cli.utils.template_drift import feature_ctx, render_template

TEMPLATES = Path(__file__).resolve().parents[2] / "src" / "splent_cli" / "templates"

# Third-party files shipped as they are (Bootstrap's own blockquote footer).
VENDORED = {"product/product_app.css"}


def _templates():
    for kind in ("feature", "product"):
        for path in sorted((TEMPLATES / kind).rglob("*")):
            rel = path.relative_to(TEMPLATES).as_posix()
            if path.is_file() and rel not in VENDORED:
                yield rel


@pytest.mark.parametrize("rel", list(_templates()))
def test_no_em_dash(rel):
    text = (TEMPLATES / rel).read_text(encoding="utf-8", errors="replace")
    assert "—" not in text, f"{rel} writes an em dash"


def test_the_example_commands_help_reads_as_a_sentence(tmp_path):
    name = "splent_feature_demo"
    src = tmp_path / name / "src" / "splent_io" / name
    src.mkdir(parents=True)
    (src / "commands.py").write_text(
        render_template(
            "feature/feature_commands.py.j2", feature_ctx("splent_io", name)
        )
    )

    contract = infer_contract(
        str(tmp_path / name),
        "splent_io",
        name,
        service_map={},
        table_map={},
        signal_map={},
        slot_map={},
    )

    assert contract["commands_help"]["hello"]["help"] == (
        "An example command. Replace it with your own."
    )


# commands.py exactly as feature:create wrote it up to CLI 1.35.
EARLIER_COMMANDS_PY = '''"""
CLI commands contributed by splent_feature_demo.

These commands are auto-discovered by the framework and exposed in the
SPLENT CLI under the ``feature:demo`` group.

Usage::

    splent feature:demo hello
"""

import click


@click.command("hello")
def hello():
    """Example command — replace with your own."""
    click.echo("  Hello from splent_feature_demo!")


cli_commands = [hello]
'''


def test_an_untouched_earlier_scaffold_is_still_a_scaffold(tmp_path):
    """feature:clean removes it and feature:refine overwrites it unasked."""
    from splent_cli.commands.feature.feature_clean import _is_stub_file

    src = tmp_path / "splent_feature_demo" / "src" / "splent_io"
    src = src / "splent_feature_demo"
    src.mkdir(parents=True)
    path = src / "commands.py"
    path.write_text(EARLIER_COMMANDS_PY)

    assert _is_stub_file(str(path), "commands.py")

    path.write_text(EARLIER_COMMANDS_PY.replace("hello", "greet"))
    assert not _is_stub_file(str(path), "commands.py")
