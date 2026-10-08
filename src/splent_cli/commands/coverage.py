import click
import os

from splent_cli.utils.path_utils import PathUtils
from splent_cli.utils.proc import run
from splent_cli.services import context


@click.command(
    "coverage",
    short_help="Run pytest with coverage reporting for a feature.",
)
@click.argument("module_name", required=False)
@click.option("--html", is_flag=True, help="Generates an HTML coverage report.")
@context.requires_product
def coverage(module_name, html):
    modules_dir = PathUtils.get_modules_dir()
    test_path = modules_dir

    # A product composed from features has no modules/ directory: its tests
    # live inside each feature, and feature:test and product:test run them.
    if not os.path.isdir(modules_dir):
        raise click.ClickException(
            f"{context.require_app()} has no modules/ directory, so there is "
            "nothing for coverage to run. Composed products keep their tests "
            "inside each feature.\n"
            "Run them with splent feature:test <feature> or splent product:test"
        )

    if module_name:
        test_path = os.path.join(modules_dir, module_name)
        if not os.path.exists(test_path):
            raise click.ClickException(f"Module '{module_name}' does not exist.")
        click.echo(f"Running coverage for the '{module_name}' module...")
    else:
        click.echo("Running coverage for all modules...")

    coverage_cmd = [
        "pytest",
        "--ignore-glob=*selenium*",
        "--cov=" + test_path,
        test_path,
    ]

    if html:
        coverage_cmd.extend(["--cov-report", "html"])

    result = run(
        coverage_cmd,
        check=False,
        tool_hint="Install it with: pip install pytest pytest-cov",
    )
    if result.returncode != 0:
        click.echo(
            click.style("❌ Coverage run failed (tests may be failing).", fg="red")
        )
        raise SystemExit(1)
