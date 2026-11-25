"""
product:test, Run a product's tests: its features', then its own.

Works in both modes:
  - Attached: tests the active product (or override with --product).
  - Detached: requires --product.

Multiple --product flags can be passed to test several products in a single run.

A product's own tests are the test files under ``<product>/tests``. They
check the configuration the product is, such as the URLs it promises to keep
serving, which no feature's tests can, so a product that ships them has them
run wherever its features' tests run: here, in its release checks and in its
CI. A product without them is tested as before.

Its own tests may need what only the caller has, such as the address of a
throwaway server the caller started for them. The product names those
variables in ``[tool.splent.test] env`` and product:test hands them over
from the caller's environment, into the web container too. It never starts
anything for them.
"""

import os
import re
import sys
from pathlib import Path

import click

from splent_cli.services import context, ui_audit, web_container
from splent_cli.utils.feature_utils import (
    load_product_features,
    load_product_pyproject,
)
from splent_cli.utils.proc import run

# Where a product keeps its own tests, and the files pytest collects there
# by default.
OWN_TESTS_DIR = "tests"
_OWN_TEST_PATTERNS = ("test_*.py", "*_test.py")

# An entry of [tool.splent.test] env: a variable's name, or a prefix of
# names ending in *.
_ENV_ENTRY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\*?")
# Never handed over, whatever a pattern matches: the run sets SPLENT_APP and
# the like itself, and the tests use the web container's database settings,
# so a caller's MARIADB_DATABASE cannot point them at another database.
_NOT_HANDED = ("SPLENT_", "MARIADB_")


def declared_test_env(product_path) -> list[str]:
    """What ``[tool.splent.test] env`` of the product names; [] without it.

    Raises click.ClickException for an entry that is neither a variable's
    name nor a prefix ending in ``*``, so a typo is not a test that quietly
    goes without its server.
    """
    try:
        data = load_product_pyproject(str(product_path))
    except FileNotFoundError:
        return []
    entries = data.get("tool", {}).get("splent", {}).get("test", {}).get("env", [])
    if not isinstance(entries, list):
        raise click.ClickException(
            "[tool.splent.test] env is a list of variable names, such as "
            '["MY_TESTS_DB_HOST", "MY_TESTS_*"]'
        )
    for entry in entries:
        if not isinstance(entry, str) or not _ENV_ENTRY.fullmatch(entry):
            raise click.ClickException(
                f"[tool.splent.test] env names {entry!r}, which is neither a "
                "variable's name nor a prefix ending in *"
            )
    return entries


def handed_test_env(product_path, environ=None) -> list[str]:
    """The variables of ``environ`` (this process's) that the product's own
    tests are handed: the ones its ``[tool.splent.test] env`` names that are
    set, but for SPLENT_* and MARIADB_*."""
    environ = os.environ if environ is None else environ
    entries = declared_test_env(product_path)
    names = {e for e in entries if not e.endswith("*")}
    prefixes = tuple(e[:-1] for e in entries if e.endswith("*"))
    return sorted(
        name
        for name in environ
        if (name in names or (prefixes and name.startswith(prefixes)))
        and not name.startswith(_NOT_HANDED)
    )


def declared_config_env(workspace, product_path, environ=None) -> dict:
    """What the product decides in ``[tool.splent.config]``, as the variables
    its tests get where no .env carries it, less what ``environ`` sets.

    In development product:env merges that block into the product's .env and
    the web container starts with it, so its tests see the product's
    language, its switches and its names. The CI job stands in for that
    container without a .env, so the tests ran on the framework's and the
    features' defaults instead: a product answering in Spanish was tested in
    English. A variable already set wins, as it does over the .env."""
    from splent_cli.commands.product.product_env import _declared_config
    from splent_cli.utils.feature_params import product_params

    environ = os.environ if environ is None else environ
    try:
        data = load_product_pyproject(str(product_path))
    except FileNotFoundError:
        return {}
    declared = _declared_config(
        os.path.join(str(product_path), "pyproject.toml"),
        product_params(str(workspace), data, context.resolve_env()),
    )
    return {k: v for k, v in declared.items() if k not in environ}


def own_test_files(product_path) -> list[Path]:
    """The product's own test files, under ``<product>/tests``; [] without any."""
    tests = Path(product_path) / OWN_TESTS_DIR
    if not tests.is_dir():
        return []
    found = {path for pattern in _OWN_TEST_PATTERNS for path in tests.rglob(pattern)}
    return sorted(path for path in found if path.is_file())


def _folder_of(workspace: str, product: str) -> str:
    """The folder of the product *product* names, by its folder or its name."""
    from splent_cli.utils.workspace_entities import find_product

    found = find_product(workspace, product)
    return found.folder if found is not None else product


def _run_product_tests(
    product, workspace, levels, verbose, jobs=None, ui=True, cov=False
):
    """Run a product's tests, its features' then its own. Returns the exit code."""
    product_path = os.path.join(workspace, product)

    try:
        features = load_product_features(product_path, context.resolve_env())
    except FileNotFoundError:
        click.secho(f"❌ Product not found: {product}", fg="red")
        return 1

    own = own_test_files(product_path)

    env_vars = dict(os.environ)
    env_vars["SPLENT_APP"] = product
    if web_container.is_product_container():
        # The CI job, which has no .env; in the web container this adds
        # nothing, since the .env set every key already.
        env_vars.update(declared_config_env(workspace, product_path, env_vars))

    rc = 0
    if not features:
        click.secho(f"  ℹ️  {product}: no features declared.", fg="yellow")
    else:
        click.secho(
            f"\n  ▶  {product}  ({len(features)} features)",
            fg="cyan",
            bold=True,
        )

        cmd = [sys.executable, "-m", "splent_cli", "feature:test"]
        cmd.extend(levels)
        if verbose:
            cmd.append("-v")
        if jobs:
            cmd += ["-j", str(jobs)]
        if cov:
            cmd.append("--cov")

        rc = run(cmd, check=False, env=env_vars).returncode

    if levels:
        # A level flag asks for a quick, partial run. The product's tests
        # build its whole app and are not split by level, so they wait for
        # a full run, which is the one the release checks and the CI make.
        if own:
            click.secho(
                f"\n  {product}'s own tests ({OWN_TESTS_DIR}/) run only without a "
                "level flag.",
                dim=True,
            )
        return rc

    if own:
        click.secho(
            f"\n  ▶  {product}  its own tests ({len(own)} file(s) in {OWN_TESTS_DIR}/)",
            fg="cyan",
            bold=True,
        )
        cmd = [sys.executable, "-m", "splent_cli", "product:test", "--own-tests"]
        if verbose:
            cmd.append("-v")
        rc = run(cmd, check=False, env=env_vars).returncode or rc

    # The look of its pages, when the product asks for it and its stack is up.
    if ui and ui_audit.declared(product_path):
        cmd = [sys.executable, "-m", "splent_cli", "product:ui-audit", "--if-up"]
        rc = run(cmd, check=False, env=env_vars).returncode or rc
    return rc


def _run_own_tests(product, verbose) -> None:
    """Run PRODUCT's own tests, in its web container, and exit.

    PRODUCT is the one --product names, the active product without it.
    They build the product's app, which imports every feature it declares,
    and those are installed in the product's image, never in the CLI's. So
    from the CLI they run in the web container, as feature:test does, one
    test run at a time and stopped with the CLI. There, or in the CI job
    that stands in for it, they run against the test database and against
    the features as the product's app loads them, with the variables of
    this environment the product declares in ``[tool.splent.test] env``.
    """
    from splent_cli.commands.feature.feature_test import (
        _validate_testing_environment,
        feature_src_dirs,
        run_tests_in_web_container,
        with_import_path,
    )

    if product:
        # Everything below reads the product from SPLENT_APP, as the
        # container does, where the exec sets it.
        context.use_app(product)
    product = context.require_app()
    if not web_container.is_product_container():
        argv = ["product:test", "--own-tests"] + (["-v"] if verbose else [])
        # Here the variables a product declares are handed over by name; in
        # the container, and in the CI job, the whole environment is.
        handed = handed_test_env(context.workspace() / product)
        if handed:
            click.secho(
                f"     handing the tests {', '.join(handed)} ([tool.splent.test] env)",
                dim=True,
            )
        raise SystemExit(run_tests_in_web_container(product, argv, env=handed))

    _validate_testing_environment()

    env = os.environ.copy()
    # pytest imports the features the conftest names before the app exists,
    # so it gets them from where the app loads them: the version the product
    # pins, or the working copy of an editable feature, which is what the
    # product links. No other working copy stands in for one here.
    env.pop("SPLENT_FEATURE_SOURCES", None)
    # Then the product's own package. The web container has it on
    # PYTHONPATH already; the CI job that stands in for it does not, and
    # does not install the product either.
    product_src = str(context.workspace() / product / "src")
    env["PYTHONPATH"] = with_import_path([*feature_src_dirs(), product_src], env)

    cmd = ["pytest", OWN_TESTS_DIR, "--rootdir=.", "-W", "ignore::DeprecationWarning"]
    if verbose:
        cmd.append("-v")
    result = run(
        cmd,
        check=False,
        env=env,
        cwd=str(context.workspace() / product),
        tool_hint=(
            "Install pytest in the active environment, e.g.:\n  pip install pytest"
        ),
    )
    if result.returncode == 5:
        # pytest exit code 5 = no tests collected (not a failure)
        click.secho(f"     no tests collected in {OWN_TESTS_DIR}/", fg="yellow")
        raise SystemExit(0)
    raise SystemExit(result.returncode)


@click.command(
    "product:test",
    short_help="Run a product's tests: its features', then its own.",
)
@click.option(
    "--product",
    "products",
    multiple=True,
    help="Product(s) to test. Can be repeated. Defaults to active product.",
)
@click.option("--unit", "level_unit", is_flag=True, help="Run unit tests only.")
@click.option(
    "--integration",
    "level_integration",
    is_flag=True,
    help="Run integration tests only.",
)
@click.option(
    "--functional", "level_functional", is_flag=True, help="Run functional tests only."
)
@click.option("-v", "verbose", is_flag=True, help="Verbose output.")
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=None,
    help="Test runs at a time (see feature:test). Default SPLENT_TEST_JOBS, "
    "or every CPU but two, up to 12.",
)
@click.option(
    "--no-ui-audit",
    "no_ui_audit",
    is_flag=True,
    help="Leave out product:ui-audit, which a full run makes when the product "
    "declares [tool.splent.ui_audit].",
)
@click.option(
    "--cov",
    "cov",
    is_flag=True,
    help="Measure the coverage of the features' code (see feature:test --cov).",
)
@click.option(
    "--own-tests",
    "own_tests",
    is_flag=True,
    hidden=True,
    help="Run only the product's own tests, in its web container "
    "(used internally by product:test).",
)
def product_test(
    products,
    level_unit,
    level_integration,
    level_functional,
    verbose,
    jobs,
    no_ui_audit,
    cov,
    own_tests,
):
    """Run the tests of one or more products: every feature's, then its own.

    \b
    A product's own tests are the test files under <product>/tests. They
    run after the features', in the product's web container, against the
    features as its app loads them (the versions it pins, the working copy
    of an editable one), and only without a level flag. A product without a
    tests/ folder runs its features' tests alone. The variables of your
    environment the product names in [tool.splent.test] env reach them.

    \b
    Examples:
        splent product:test                              # active product
        splent product:test --product my_app             # explicit product
        splent product:test --product app_a --product app_b --unit
        splent product:test -j 1                         # one run at a time
    """
    if own_tests:
        if len(products) > 1:
            click.secho(
                "❌ --own-tests runs one product's tests. Pass one --product at most.",
                fg="red",
            )
            raise SystemExit(1)
        _run_own_tests(products[0] if products else None, verbose)

    if not products:
        active = context.active_app()
        if not active:
            click.secho(
                "❌ No product selected and no --product given.\n"
                "   Run: splent product:select <name>  or pass --product <name>",
                fg="red",
            )
            raise SystemExit(1)
        products = (active,)

    workspace = str(context.workspace())
    # A product may be named by its folder or by its name (uvlhub_splent,
    # checked out in uvlhub/): every path below is the folder's.
    products = tuple(_folder_of(workspace, p) for p in products)

    levels = []
    if level_unit:
        levels.append("--unit")
    if level_integration:
        levels.append("--integration")
    if level_functional:
        levels.append("--functional")

    # Check SPLENT_ENV of every product of the run before testing any of them.
    # The products tested are the ones that matter, not the active one: a
    # prod-marked active product must not block testing another, and a
    # prod-marked --product must be refused in detached mode too.
    from splent_cli.commands.feature.feature_test import _is_prod_active

    in_prod = [p for p in products if _is_prod_active(p)]
    if in_prod:
        click.secho(
            "❌ Cannot run tests in production.\n"
            f"   A production deployment is active for {', '.join(in_prod)}.\n\n"
            "   Stop the deployment and start dev:\n"
            "     splent product:deploy --down\n"
            "     splent product:derive --dev",
            fg="red",
        )
        raise SystemExit(1)

    click.secho(f"\n🧪 product:test · {len(products)} product(s)", bold=True)

    failed = []
    for product in products:
        rc = _run_product_tests(
            product, workspace, levels, verbose, jobs, ui=not no_ui_audit, cov=cov
        )
        if rc != 0:
            failed.append(product)

    click.echo()
    if not failed:
        click.secho(f"✅ All {len(products)} product(s) passed.", fg="green")
    else:
        click.secho(
            f"❌ {len(failed)}/{len(products)} product(s) failed: {', '.join(failed)}",
            fg="red",
        )
        raise SystemExit(1)


cli_command = product_test
