import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
import click
from dotenv import dotenv_values
from sqlalchemy.engine import make_url
from splent_cli.utils.dynamic_imports import get_current_app_config_value
from splent_cli.utils.proc import run
from splent_cli.utils.feature_utils import (
    editable_feature_dir,
    get_features_from_pyproject,
    get_normalize_feature_name_in_splent_format,
    parse_feature_entry,
)
from splent_cli.services import context, neutral_app, test_runs, web_container
from splent_cli.utils.cache_utils import cache_dir, features_cache
from splent_cli.utils.refs import short_name, unpinned


# Test levels in execution order (default = first three)
TEST_LEVELS = ("unit", "integration", "functional", "e2e", "load")
DEFAULT_LEVELS = ("unit", "integration", "functional")


# Shared with every command that needs the product's app (see cli.py).
_is_product_container = web_container.is_product_container
_container_running = web_container.running


_PASSTHROUGH_ENV = (
    "PYTEST_ADDOPTS",
    "PYTHONDONTWRITEBYTECODE",
    test_runs.JOBS_VARIABLE,
    # Where product:test-profile's plugin writes what it measured.
    "SPLENT_TEST_PROFILE_DIR",
)

# One test run at a time in a product's container: the runs share its test
# database, and two at once fail each other's tests.
TEST_LOCK = "/tmp/splent-feature-test.lock"


def _tied_to_the_cli(command: str, lock: str = TEST_LOCK) -> str:
    """``command`` as a script that stops when the CLI that started it does.

    A docker exec without a terminal forwards no signal, so a Ctrl-C, or a
    release stopped halfway, used to kill only the CLI. The tests went on in
    the container against the test database, and the next run, started
    beside them, failed in ways the code under test had nothing to do with.

    The CLI holds the exec's stdin open while it runs (see
    _delegate_to_web_container). When the CLI goes, stdin closes, and the
    watcher stops the whole run. A run that finds another one holding the
    lock waits for it instead of running beside it. The lock is opened for
    reading, which flock needs no more than: a run as the workspace's user
    shares the file a run as root created.
    """
    return f"""set -m
exec 3<&0
if command -v flock >/dev/null 2>&1; then
  [ -e {lock} ] || : > {lock}
  exec 9<{lock}
  if ! flock -n 9; then
    echo "  Another test run is using this product's test database. Waiting for it to finish..."
    flock 9
  fi
fi
( {command} ) </dev/null &
run=$!
( exec 9>&-; cat <&3 >/dev/null; kill -TERM -- -$run 2>/dev/null ) &
watch=$!
wait $run
rc=$?
kill -- -$watch 2>/dev/null
exit $rc"""


def _delegate_to_web_container(argv: list[str]) -> None:
    """Re-run this command inside the product's web container, and exit.

    A feature's tests import the feature, and therefore everything it declares
    as a dependency. Those live in the product's image, never in the CLI's, so
    running pytest here found the sources on PYTHONPATH and then died on the
    first third-party import a feature makes. That read as twenty broken tests
    when the only thing wrong was the interpreter they ran in.

    The web container is also where the product itself runs, so a suite that
    passes there is a suite that passes where it matters.
    """
    raise SystemExit(
        run_tests_in_web_container(context.require_app(), ["feature:test", *argv])
    )


# Moved to services/web_container.py, which every command that runs something
# in the product's container shares; named here still for the callers and
# tests that reach them through this module.
workspace_user = web_container.workspace_user
_account_name = web_container._account_name
_workspace_owner = web_container._workspace_owner


def run_tests_in_web_container(product: str, argv: list[str], env=()) -> int:
    """Run ``splent <argv>`` in PRODUCT's web container, as a test run.

    Returns its exit code, or 1 when the container is not running. The run
    waits for any other test run in that container and stops when this
    process does (see :func:`_tied_to_the_cli`), and runs as the workspace's
    owner (:func:`workspace_user`). feature:test runs there this way, and so
    do the product's own tests (product:test) and the release gate, which
    runs feature:test. ``env`` names more variables of this process's
    environment for the run (product:test's [tool.splent.test] env).
    """
    name = web_container.name(product)
    if not _container_running(name):
        click.secho(
            f"  {name} is not running, so the tests would run against the CLI's own\n"
            f"  environment, where the features' dependencies are not installed.\n\n"
            f"  Start the product first:\n"
            f"    splent product:up --dev",
            fg="red",
        )
        return 1

    command = " ".join(shlex.quote(a) for a in ["splent", *argv])
    # What the caller set for pytest and Python has to reach them, in the
    # container. feature:release --dry-run relies on it to leave no cache and
    # no bytecode behind in the feature it rehearses.
    passthrough = []
    for var in _PASSTHROUGH_ENV:
        value = os.environ.get(var)
        if value:
            passthrough += ["-e", f"{var}={value}"]
    # By name alone: docker reads each value from this process's
    # environment, so a password never shows in the exec's arguments.
    for var in env:
        if var in os.environ:
            passthrough += ["-e", var]
    # The exec reads a pipe only this process writes to, so it sees the end
    # of its input exactly when this process ends, however it ends.
    read_end, write_end = os.pipe()
    try:
        result = run(
            [
                "docker",
                "exec",
                "-i",
                *workspace_user(name),
                *web_container.app_env(product),
                *passthrough,
                name,
                "bash",
                "-lc",
                _tied_to_the_cli(command),
            ],
            check=False,
            stdin=read_end,
        )
    finally:
        os.close(read_end)
        os.close(write_end)
    return result.returncode


def _passthrough_args(
    feature_ref, keyword, verbose, levels_flags, with_features=(), jobs=None, cov=False
) -> list[str]:
    """This invocation's arguments, as the container should receive them."""
    argv = [feature_ref] if feature_ref else []
    if cov:
        argv.append("--cov")
    if keyword:
        argv += ["-k", keyword]
    if verbose:
        argv.append("-v")
    if jobs:
        argv += ["-j", str(jobs)]
    argv += [f"--{flag}" for flag, on in levels_flags if on]
    for ref in with_features:
        argv += ["--with", ref]
    return argv


def _is_prod(value) -> bool:
    """SPLENT_ENV read the way production_active() reads it."""
    return context.normalize_env(value) == "prod"


def _is_prod_active(product: str | None = None) -> bool:
    """Check if a product is running in prod mode.

    ``product`` defaults to the active one (SPLENT_APP). Checks three sources:
    1. SPLENT_ENV in this process, when it runs inside that product's web
       container (the container's own environment is the deployment's)
    2. SPLENT_ENV in the product's docker/.env, parsed like any .env (quotes,
       ``export``), so a hand-edited ``SPLENT_ENV="prod"`` still counts
    3. SPLENT_ENV from the product's running web container
    """
    product = product or context.active_app()
    if not product:
        return False

    if (
        _is_product_container()
        and product == context.active_app()
        and _is_prod(os.getenv("SPLENT_ENV"))
    ):
        return True

    # Check .env file
    workspace = os.getenv("WORKING_DIR", "/workspace")
    product_env_path = os.path.join(workspace, product, "docker", ".env")
    if os.path.isfile(product_env_path):
        try:
            values = dotenv_values(product_env_path)
        except Exception:
            values = {}
        if _is_prod(values.get("SPLENT_ENV")):
            return True

    # Check running container
    try:
        result = subprocess.run(
            ["docker", "exec", web_container.name(product), "printenv", "SPLENT_ENV"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if _is_prod(result.stdout):
            return True
    except Exception:
        pass

    return False


def _safe_db_url(db_url) -> str:
    """The database URI with the password masked, fit for a log."""
    try:
        return make_url(db_url).render_as_string(hide_password=True)
    except Exception:
        return _hide_secrets(str(db_url))


def _hide_secrets(text: str) -> str:
    """Mask passwords in free text, such as a driver error that quotes the URI."""
    text = re.sub(r"(://[^:/@\s]*:)[^@\s]+@", r"\1***@", text)
    password = os.getenv("MARIADB_PASSWORD")
    if password:
        text = text.replace(password, "***")
    return text


def _database_name(db_url) -> str:
    try:
        return make_url(db_url).database or ""
    except Exception:
        return ""


def _refuse_production() -> None:
    if _is_prod_active():
        click.secho(
            "❌ Cannot run tests in production.\n"
            "   A production deployment is active.\n\n"
            "   Stop the deployment and start dev:\n"
            "     splent product:deploy --down\n"
            "     splent product:derive --dev",
            fg="red",
        )
        raise SystemExit(1)


def _validate_testing_environment():
    _refuse_production()

    try:
        env = get_current_app_config_value("TESTING")
        db_url = get_current_app_config_value("SQLALCHEMY_DATABASE_URI")
    except Exception as e:
        click.secho(
            f"❌ Cannot connect to the test database.\n"
            f"   {_hide_secrets(str(e))}\n\n"
            f"   If a production deployment is running, stop it first:\n"
            f"     splent product:deploy --down\n\n"
            f"   Then start development:\n"
            f"     splent product:up --dev\n"
            f"     splent product:run --dev",
            fg="red",
        )
        raise SystemExit(1)

    if not env:
        click.secho(
            f"❌ TESTING mode is not active.\n"
            f"   Current DB: {_safe_db_url(db_url)}\n\n"
            f"   Make sure you are running in the development environment.",
            fg="red",
        )
        raise SystemExit(1)

    if not db_url:
        click.secho(
            "❌ Could not determine the active database (SQLALCHEMY_DATABASE_URI is unset).\n\n"
            "   Make sure you are running in the development environment:\n"
            "     splent product:up --dev\n"
            "     splent product:run --dev",
            fg="red",
        )
        raise SystemExit(1)

    # The database NAME must say test. The URI also carries the user, the
    # password and the host, and the env template derives all three from the
    # product name, so any product called *test* passed a check on the URI.
    database = _database_name(db_url)
    dev_database = os.getenv("MARIADB_DATABASE")
    if "test" not in database.lower() or (dev_database and database == dev_database):
        click.secho(
            f"❌ Non-test database in use: {database or '(unknown)'}\n"
            f"   URI: {_safe_db_url(db_url)}\n\n"
            f"   Tests require a database with 'test' in its name, other than\n"
            f"   the development database (MARIADB_DATABASE).\n"
            f"   If a production deployment is running, stop it first:\n"
            f"     splent product:deploy --down",
            fg="red",
        )
        raise SystemExit(1)


def _pkg_name(ref: str) -> str:
    name = ref.split("/")[-1]
    name = unpinned(name)
    return name


def _linked_feature_dir(workspace: Path, product: str, ref: str) -> Path | None:
    """The product's link to the feature REF declares, as the app resolves it.

    ``<product>/features/<namespace>/<name>@<version>``, or ``<name>`` for an
    editable one. When that link is missing, the first other version linked,
    as the framework's FeatureLinkResolver falls back. None when there is no
    link at all: the app does not load the feature from the workspace then.
    """
    namespace, name, version = parse_feature_entry(ref)
    linked = workspace / product / "features" / namespace
    link = linked / (f"{name}@{version}" if version else name)
    if link.exists():
        return link
    others = sorted(linked.glob(f"{name}@*")) if linked.is_dir() else []
    return others[0] if others else None


def _find_feature_root(ref: str, workspace: Path, product: str) -> Path | None:
    """The copy of the feature REF declares whose tests run: the one the
    product loads.

    1. The copy the product links: the version it pins, or the working copy
       of an editable declaration.
    2. That version in the cache, when the product has no link to it yet.
    3. For an editable declaration with no link yet, its working copy at the
       workspace root, found by what it holds, whatever its folder is called.

    A pinned feature is never tested from a working copy unasked: a workspace
    holds a working copy of every feature workspace:sync clones, and testing
    those tested code the product does not run. ``--with`` asks for it.
    Never another version that happens to be in the cache either: the cache
    keeps every release any product of the workspace has used.
    """
    namespace, name, version = parse_feature_entry(ref)
    link = _linked_feature_dir(workspace, product, ref)
    if link is not None and (version is None or link.name == f"{name}@{version}"):
        return link.resolve()

    if version:
        cached = features_cache(workspace, namespace, f"{name}@{version}")
        if cached.is_dir():
            return cached
        return None

    path = editable_feature_dir(workspace, name, namespace)
    return Path(path) if path else None


def _with_working_copies(feature_roots, extra_sources):
    """FEATURE_ROOTS, with each feature ``--with`` names tested from its
    working copy instead of the copy the product declares."""
    working = dict(extra_sources)
    return [(pkg, working.get(pkg, root)) for pkg, root in feature_roots]


def _select_declared(feature_ref: str, raw_refs: list[str], product: str) -> list[str]:
    """The declared ref FEATURE_REF names, or exit.

    FEATURE_REF may be written as the product declares it: short (``auth``),
    full (``splent_feature_auth``), namespaced and/or versioned. A namespace or
    version that is given has to match the declaration; it is never ignored.
    """
    ns_given = "/" in unpinned(feature_ref)
    namespace, _, version = parse_feature_entry(feature_ref)
    name = get_normalize_feature_name_in_splent_format(_pkg_name(feature_ref))

    matches = [r for r in raw_refs if _pkg_name(r) == name]
    if not matches:
        # The app loads only declared features (the framework puts nothing
        # else on its path), so these tests would run against an app without
        # the feature, and fail on whatever it should have registered.
        click.secho(
            f"❌ Feature '{name}' is not declared in {product}.\n"
            f"   The app loads only the features its pyproject.toml declares.\n"
            f"   Declare it first, for example with\n"
            f"     splent feature:add <namespace>/{name}",
            fg="red",
        )
        raise SystemExit(1)

    declared = matches[0]
    declared_ns, _, declared_version = parse_feature_entry(declared)
    if ns_given and namespace != declared_ns:
        click.secho(
            f"❌ {product} declares {name} under {declared_ns}, not {namespace}.",
            fg="red",
        )
        raise SystemExit(1)
    if version and version != declared_version:
        pinned = f"pinned at {declared_version}" if declared_version else "unpinned"
        click.secho(
            f"❌ {product} declares {name} {pinned}, not {version}.\n"
            f"   feature:test runs the declared version. Leave the version out,\n"
            f"   or change the declaration first.",
            fg="red",
        )
        raise SystemExit(1)
    return matches


def _get_feature_roots(feature_ref=None) -> list[tuple[str, Path]]:
    workspace = context.workspace()
    splent_app = context.require_app()

    raw_refs = get_features_from_pyproject()
    if not raw_refs:
        click.secho(
            f"⚠️  No features declared in {splent_app}/pyproject.toml.", fg="yellow"
        )
        raise SystemExit(1)

    if feature_ref:
        raw_refs = _select_declared(feature_ref, raw_refs, splent_app)

    workspace_root = workspace.resolve()
    result = []
    for ref in raw_refs:
        pkg = _pkg_name(ref)
        root = _find_feature_root(ref, workspace, splent_app)
        if root:
            # Guard against a feature ref / symlink resolving outside the workspace.
            try:
                resolved = root.resolve()
                resolved.relative_to(workspace_root)
            except ValueError:
                click.secho(
                    f"  ⚠️  {pkg} resolves outside the workspace "
                    f"({resolved}), skipping.",
                    fg="yellow",
                )
                continue
            result.append((pkg, root))
        else:
            click.secho(f"  ⚠️  {pkg} not found on disk, skipping.", fg="yellow")
    return result


def _working_copies(with_refs) -> list[tuple[str, Path]]:
    """The working copies ``--with`` names, as ``(package, root)``, or exit.

    The app under test loads every other feature from the copy the product
    links, the pinned snapshot for a pinned one. A test that crosses into
    another feature (profile's tests creating accounts through auth) then
    ran against the released auth, never against changes made to auth
    alongside. Each feature named here loads from its working copy at the
    workspace root instead. It has to be declared in the product, since the
    app loads nothing else.
    """
    if not with_refs:
        return []
    workspace = context.workspace()
    product = context.require_app()
    declared = {_pkg_name(ref): ref for ref in get_features_from_pyproject()}
    copies: list[tuple[str, Path]] = []
    for ref in with_refs:
        name = get_normalize_feature_name_in_splent_format(_pkg_name(ref))
        if name not in declared:
            click.secho(
                f"❌ --with {ref}, but {name} is not declared in {product}.\n"
                "   The app loads only the features its pyproject.toml declares,\n"
                "   so a working copy of any other would never be imported.",
                fg="red",
            )
            raise SystemExit(1)
        path = editable_feature_dir(workspace, name)
        if path is None:
            short = short_name(name)
            click.secho(
                f"❌ --with {ref}, but {name} has no working copy at the workspace root.\n"
                f"   Run 'splent feature:unlock {short}' to make one.",
                fg="red",
            )
            raise SystemExit(1)
        root = Path(path)
        if any(existing == name for existing, _ in copies):
            continue
        copies.append((name, root))
        entry = declared[name]
        pinned = entry.split("@", 1)[1] if "@" in entry else ""
        click.secho(
            f"  Loading {name} from its working copy in {root.name}/"
            + (f" instead of {pinned}, the version {product} pins." if pinned else "."),
            dim=True,
        )
    return copies


def _collect_test_paths(
    feature_roots: list[tuple[str, Path]],
) -> list[tuple[str, Path, Path]]:
    result = []
    for pkg, root in feature_roots:
        src = root / "src"
        if not src.is_dir():
            continue
        found = list(src.glob(f"*/{pkg}/tests")) + list(src.glob(f"{pkg}/tests"))
        for test_dir in found:
            if test_dir.is_dir():
                result.append((pkg, test_dir, src))
                break
    return result


def feature_src_dirs(sources: list[tuple[str, Path]] = ()) -> list[str]:
    """The src/ directories a test run imports features from, first one first.

    First the copies SOURCES names, as ``(package, root)``: the copy the
    tests come from, then the working copies --with names. Then each other
    feature the product declares for SPLENT_ENV, through the product's link,
    so at the version it pins (the working copy, for an editable one). That
    is the set the app under test puts on sys.path, one copy of each
    feature, the one it resolves (SPLENT_FEATURE_SOURCES for the first
    ones), and nothing else: not another version from the cache, not an
    undeclared working copy at the workspace root. Not the app's order,
    which inserts each feature ahead of the last, but with one copy of each
    feature on the path the order among them decides nothing.

    It has to be exactly that because pytest imports conftest.py, and with
    it every feature the conftest names, before the app exists. The path
    used to hold the src/ of every feature at the workspace root and every
    version in the cache, in directory order, so a test of featuremodel
    imported a cached auth v1.17.0 ahead of the v1.20.0 the product pins,
    and the app then failed on a module only the pinned auth has.
    """
    workspace = context.workspace()
    product = context.active_app()
    dirs: list[str] = []
    seen: set[str] = set()
    for name, root in sources:
        if name not in seen:
            seen.add(name)
            dirs.append(str(Path(root) / "src"))
    for ref in get_features_from_pyproject():
        _, name, _ = parse_feature_entry(ref)
        if name in seen:
            continue
        seen.add(name)
        link = _linked_feature_dir(workspace, product, ref) if product else None
        if link is not None and (link / "src").is_dir():
            dirs.append(str(link / "src"))
    return dirs


def with_import_path(dirs: list[str], env: dict) -> str:
    """PYTHONPATH with DIRS ahead of what ENV already has (the product's src/).

    An entry of ENV's that DIRS names too is kept once, where DIRS puts it.
    """
    existing = env.get("PYTHONPATH", "").split(os.pathsep)
    return os.pathsep.join([*dirs, *(p for p in existing if p and p not in dirs)])


# ── The neutral app ───────────────────────────────────────────────────


def declaring_product(feature_ref: str) -> str | None:
    """The active product when it declares the feature FEATURE_REF names.

    None when it does not: its tests then run in the neutral app, since the
    product's app does not load the feature. None as well in a job of the
    feature's own CI, which has no product.
    """
    if _is_product_container() and not context.active_app():
        return None
    product = context.require_app()
    name = get_normalize_feature_name_in_splent_format(_pkg_name(feature_ref))
    declared = any(_pkg_name(ref) == name for ref in get_features_from_pyproject())
    return product if declared else None


def _neutral_refusal(text: str) -> None:
    click.secho(f"❌ {text}", fg="red")
    raise SystemExit(1)


def _feature_under_test(feature_ref: str, workspace: Path) -> neutral_app.Member:
    """The copy of FEATURE_REF whose tests the neutral app runs.

    Its working copy at the workspace root, or the release FEATURE_REF names
    (``recaptcha@v0.2.2``), from the cache.
    """
    from splent_cli.utils.feature_resolution import resolve_feature_ref

    found = resolve_feature_ref(feature_ref, workspace)
    name = get_normalize_feature_name_in_splent_format(_pkg_name(feature_ref))
    if found is None:
        _neutral_refusal(
            f"There is no copy of {name} in the workspace to test: no working\n"
            f"   copy at its root and no release in .splent_cache.\n"
            f"   Clone one first, for example with\n"
            f"     splent feature:clone splent-io/{name}"
        )
    root, namespace, name = found
    version = root.name.partition("@")[2] or None
    return neutral_app.Member(namespace, name, version, root, "under test")


def _tests_dir(member: neutral_app.Member) -> Path | None:
    found = _collect_test_paths([(member.name, member.root)])
    return found[0][1] if found else None


def _neutral_working_copies(with_refs, workspace: Path) -> list[tuple[str, Path]]:
    """The working copies --with names, for the neutral app.

    Unlike in the product's app, a feature need not be declared anywhere:
    the neutral app loads it from its working copy, in place of its release
    when the feature under test requires it, and in addition otherwise.
    """
    copies: list[tuple[str, Path]] = []
    for ref in with_refs:
        name = get_normalize_feature_name_in_splent_format(_pkg_name(ref))
        path = editable_feature_dir(workspace, name)
        if path is None:
            short = short_name(name)
            _neutral_refusal(
                f"--with {ref}, but {name} has no working copy at the workspace root.\n"
                f"   Run 'splent feature:unlock {short}' to make one."
            )
        if all(existing != name for existing, _ in copies):
            copies.append((name, Path(path)))
    return copies


def neutral_plan(feature_ref: str, with_refs=()) -> list[neutral_app.Member]:
    """The features of the neutral app for FEATURE_REF's tests, printed.

    Every release is fetched into the cache here, so the run in the
    product's container finds them all.
    """
    workspace = context.workspace()
    product = context.active_app()
    feature = _feature_under_test(feature_ref, workspace)
    if product and declaring_product(feature_ref) is None:
        click.secho(
            f"  {feature.name} is not declared in {product}, so its tests run "
            "in a neutral app.",
            fg="yellow",
        )
    copies = _neutral_working_copies(with_refs, workspace)
    try:
        members = neutral_app.plan(
            workspace, feature, _tests_dir(feature), copies, say=click.echo
        )
    except neutral_app.NeutralAppError as e:
        _neutral_refusal(f"The neutral app cannot be put together: {e}")
    click.echo(
        "  Neutral app: the framework, these features and their default configuration."
    )
    if product:
        click.echo(f"  Nothing of {product} reaches it but its test database.")
    for line in neutral_app.describe(members):
        click.echo(line)
    return members


def _run_neutral(
    feature_ref, member_entries, with_refs, levels, keyword, verbose, jobs=1
) -> None:
    """Run FEATURE_REF's tests in the neutral app, in this container."""
    if "e2e" in levels:
        _neutral_refusal(
            "End-to-end tests drive the product's running server, and the\n"
            "   neutral app is never served. Run them in a product that declares\n"
            "   the feature, without --neutral."
        )
    workspace = context.workspace()
    try:
        members = (
            neutral_app.parse_members(workspace, member_entries)
            if member_entries
            else neutral_plan(feature_ref, with_refs)
        )
    except neutral_app.NeutralAppError as e:
        _neutral_refusal(str(e))
    name = get_normalize_feature_name_in_splent_format(_pkg_name(feature_ref))
    feature = next((m for m in members if m.name == name), None)
    if feature is None:
        _neutral_refusal(f"The neutral app given does not hold {name}.")

    _refuse_production()
    problem = neutral_app.database_problem(dict(os.environ))
    if problem:
        _neutral_refusal(problem)
    product = context.active_app()
    here = f"{product}'s container" if product else "this environment"
    unmet = neutral_app.unmet_requirements(members)
    from_workspace = [str(u) for u in unmet if not u.installable]
    if from_workspace:
        # The framework, the CLI and the features are the workspace's
        # copies, which a run never replaces with a release.
        _neutral_refusal(
            f"The neutral app needs SPLENT packages that {here}\n"
            "   does not have at the version asked for:\n"
            + "\n".join(f"     {line}" for line in from_workspace)
            + (
                "\n   The container has the workspace's copies of them. Update the\n"
                "   working copy, or run the tests in a product that declares the\n"
                "   feature."
                if product
                else "\n   Install them here first."
            )
        )

    test_paths = _collect_test_paths([(feature.name, feature.root)])
    if not test_paths:
        click.secho("⚠️  No test directories found.", fg="yellow")
        return

    with tempfile.TemporaryDirectory(prefix="splent-neutral-") as tmp:
        venv_dir = None
        if unmet:
            click.echo(
                f"  {here} lacks what these need, so the run installs "
                "it in a\n  virtual environment of its own, removed after it:"
            )
            for line in unmet:
                click.echo(f"    {line}")
            try:
                venv_dir = neutral_app.install_requirements(Path(tmp), unmet)
            except neutral_app.NeutralAppError as e:
                _neutral_refusal(
                    f"{e}\n   Install them in the container, or run the tests "
                    "in a product\n   that declares the feature."
                )
        click.secho(
            f"\n🧪 Running tests for {feature_ref} in a neutral app "
            f"[{', '.join(levels)}]...",
            fg="cyan",
        )
        neutral_app.write_app(Path(tmp), members)
        env = neutral_app.environment(Path(tmp), members, venv_dir=venv_dir)
        python = str(venv_dir / "bin" / "python") if venv_dir else None
        _run_pytest(
            test_paths,
            levels,
            keyword,
            verbose,
            environment=env,
            python=python,
            jobs=jobs,
        )


def _resolve_levels(unit, integration, functional, e2e, load) -> tuple[str, ...]:
    """Determine which test levels to run based on CLI flags."""
    explicit = []
    if unit:
        explicit.append("unit")
    if integration:
        explicit.append("integration")
    if functional:
        explicit.append("functional")
    if e2e:
        explicit.append("e2e")
    if load:
        explicit.append("load")
    return tuple(explicit) if explicit else DEFAULT_LEVELS


_LEVEL_COLOR = {
    "unit": "green",
    "integration": "yellow",
    "functional": "blue",
    "e2e": "magenta",
    "load": "red",
}

# Levels that drive something only one run may use at a time (the product's
# server, a load generator), which never run beside other levels.
_SERIAL_LEVELS = ("e2e", "load")


def _plan_units(
    test_paths, levels, extra_sources, environment, split
) -> list[test_runs.Unit]:
    """The pytest runs for TEST_PATHS, in report order.

    A feature's unit, integration and functional tests share one run, which
    builds the app once, unless SPLIT asks for one run per level (fewer
    features than workers) or two of their modules would clash. End-to-end
    and load tests always run on their own.
    """
    units: list[test_runs.Unit] = []
    for pkg, test_dir, src_dir in test_paths:
        # The app under test imports the copy these tests come from, even
        # when the product pins another version of the feature (framework
        # 1.18 resolves the feature to it), and the working copies --with
        # names for the others. pytest imports from the same copies, then
        # from the versions the product pins.
        sources = [(pkg, Path(src_dir).parent)] + [
            (name, Path(root)) for name, root in extra_sources if name != pkg
        ]
        if environment is not None:
            env = dict(environment)
        else:
            env = os.environ.copy()
            env["PYTHONPATH"] = with_import_path(feature_src_dirs(sources), env)
            env["SPLENT_FEATURE_SOURCES"] = ",".join(
                f"{name}={root}" for name, root in sources
            )

        notes: list[str] = []
        chosen: list[tuple[str, Path]] = []
        for level in levels:
            level_dir = test_dir / level
            if not level_dir.is_dir():
                continue
            if not list(level_dir.glob("test_*.py")):
                note = f"     {level}  skipped, no test_*.py files"
                if level == "load":
                    short = short_name(pkg)
                    note += f". Run the Locust file with splent product:locust {short}"
                notes.append(note)
                continue
            chosen.append((level, level_dir))

        together = [(lv, d) for lv, d in chosen if lv not in _SERIAL_LEVELS]
        if split or not test_runs.share_a_run([d for _, d in together]):
            groups = [[c] for c in chosen]
        else:
            groups = ([together] if together else []) + [
                [c] for c in chosen if c[0] in _SERIAL_LEVELS
            ]

        first = len(units)
        for group in groups:
            units.append(
                test_runs.Unit(
                    pkg=pkg,
                    levels=tuple(lv for lv, _ in group),
                    dirs=[d for _, d in group],
                    cwd=Path(src_dir),
                    env=env,
                    weight=sum(test_runs.weight(lv, d) for lv, d in group),
                )
            )
        if notes:
            if len(units) > first:
                units[first].notes = notes
            else:
                units.append(
                    test_runs.Unit(pkg, (), [], Path(src_dir), env, notes=notes)
                )
    return units


def _pytest_command(
    unit, keyword, verbose, python, color=False, cov_rc=None
) -> list[str]:
    cmd = [
        *([python, "-m", "pytest"] if python else ["pytest"]),
        *(str(d) for d in unit.dirs),
        "--rootdir=.",
        "-W",
        "ignore::DeprecationWarning",
    ]
    if cov_rc is not None:
        # The feature's own code, from the copy the tests import; its tests
        # are left out by the rc file. No report per run: the runs of every
        # feature are combined and reported once, at the end.
        cmd += [f"--cov={unit.cwd}", f"--cov-config={cov_rc}", "--cov-report="]
    if color:
        cmd.append("--color=yes")
    if verbose:
        cmd.append("-v")
    if keyword:
        cmd.extend(["-k", keyword])
    return cmd


def _header(unit, previous) -> None:
    """The feature's name, when it changes, and the levels of UNIT."""
    if previous is None or previous.pkg != unit.pkg:
        click.secho(f"\n  ▶  {unit.pkg}", fg="cyan", bold=True)
    for note in unit.notes:
        click.secho(note, fg="yellow")
    if unit.levels:
        labels = ", ".join(
            click.style(lv, fg=_LEVEL_COLOR.get(lv, "white"), bold=True)
            for lv in unit.levels
        )
        if unit.part:
            labels += click.style(f"  part {unit.part[0]} of {unit.part[1]}", dim=True)
        click.echo(f"     {labels}")


def _timings() -> dict[str, float]:
    """The seconds per test file product:test-profile kept for this product."""
    workspace = context.workspace_in_reach()
    folder = context.active_app()
    if not workspace or not folder:
        return {}
    return test_runs.load_timings(
        cache_dir(workspace, "test_timings", f"{folder}.json")
    )


COVERAGE_RC = """\
[run]
{data_file}omit =
    */tests/*
    */migrations/*
    */conftest.py

[report]
skip_empty = true
"""

# A feature's file, wherever its copy is: src/<org>/<feature>/...
_FEATURE_OF_PATH = re.compile(r"/src/[^/]+/([^/]+)/")


def coverage_dir_for(workspace: Path, product: str | None) -> Path:
    """Where feature:test --cov keeps the data and the report of PRODUCT."""
    return cache_dir(workspace, "coverage", product or "neutral")


def _prepare_coverage(folder: Path) -> Path:
    """FOLDER emptied of an earlier run's data, with the rc file in it."""
    folder.mkdir(parents=True, exist_ok=True)
    for old in [*folder.glob(".coverage*"), *folder.glob("coveragerc.*")]:
        old.unlink()
    rc = folder / "coveragerc"
    rc.write_text(COVERAGE_RC.format(data_file=""))
    return rc


def _run_rc(folder: Path, number: int) -> Path:
    """The rc file of run NUMBER, which names its data file: pytest-cov
    writes where the rc file says, not where COVERAGE_FILE does, and the
    runs going at once must not write the same file."""
    rc = folder / f"coveragerc.{number}"
    data = folder / f".coverage.{number}"
    rc.write_text(COVERAGE_RC.format(data_file=f"data_file = {data}\n"))
    return rc


def coverage_by_feature(report: dict) -> dict[str, tuple[int, int]]:
    """``{feature: (statements, missed)}`` from coverage.py's JSON report."""
    totals: dict[str, list[int]] = {}
    for path, info in report.get("files", {}).items():
        found = _FEATURE_OF_PATH.findall(path.replace(os.sep, "/"))
        if not found:
            continue
        feature = unpinned(found[-1])
        summary = info.get("summary", {})
        entry = totals.setdefault(feature, [0, 0])
        entry[0] += summary.get("num_statements", 0)
        entry[1] += summary.get("missing_lines", 0)
    return {name: (stmts, missed) for name, (stmts, missed) in totals.items()}


def _percent(statements: int, missed: int) -> float:
    return 100.0 * (statements - missed) / statements if statements else 100.0


def _report_coverage(folder: Path, python: str | None) -> None:
    """Combine the runs' data in FOLDER and print the coverage per feature,
    lowest first, with the total; the whole report stays there as JSON and
    HTML."""
    import json

    exe = python or sys.executable
    rc, data = folder / "coveragerc", folder / ".coverage"
    parts = sorted(str(p) for p in folder.glob(".coverage.*"))
    if not parts:
        click.secho("  coverage: no data was written.", fg="yellow")
        return
    common = [f"--rcfile={rc}", f"--data-file={data}"]
    steps = (
        ["combine", "-q", *common, *parts],
        ["json", "-q", *common, "-o", str(folder / "coverage.json")],
        ["html", "-q", *common, "-d", str(folder / "html")],
    )
    for step in steps:
        done = subprocess.run(
            [exe, "-m", "coverage", *step], capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            click.secho(
                f"  coverage {step[0]} failed: {done.stderr.strip() or done.stdout.strip()}",
                fg="yellow",
            )
            return

    report = json.loads((folder / "coverage.json").read_text())
    features = coverage_by_feature(report)
    click.echo()
    click.secho("  Coverage of the features' code (tests left out)", bold=True)
    width = max((len(short_name(n)) for n in features), default=0)
    for name, (stmts, missed) in sorted(
        features.items(), key=lambda item: _percent(*item[1])
    ):
        short = short_name(name)
        click.echo(
            f"    {short:<{width}}  {_percent(stmts, missed):5.1f}%  "
            + click.style(f"{stmts - missed}/{stmts} lines", dim=True)
        )
    stmts = sum(s for s, _ in features.values())
    missed = sum(m for _, m in features.values())
    click.secho(
        f"    {'total':<{width}}  {_percent(stmts, missed):5.1f}%  "
        f"{stmts - missed}/{stmts} lines",
        bold=True,
    )
    click.echo(
        click.style("  report   ", dim=True)
        + f"{folder / 'html' / 'index.html'}, {folder / 'coverage.json'}"
    )


def _run_pytest(
    test_paths: list[tuple[str, Path, Path]],
    levels: tuple[str, ...],
    keyword: str | None,
    verbose: bool,
    extra_sources: list[tuple[str, Path]] = (),
    environment: dict | None = None,
    python: str | None = None,
    jobs: int = 1,
    coverage_dir: Path | None = None,
):
    """Run the features' tests, JOBS runs at a time, and exit 1 if any failed.

    With COVERAGE_DIR every run measures the coverage of its feature's code
    into a data file of its own there, and the report per feature follows
    the runs (_report_coverage).

    ENVIRONMENT, when given, is the whole environment of every run (the
    neutral app's). Otherwise each run gets this process's, with the import
    path and the feature sources of the active product. PYTHON, when given,
    is the interpreter that runs pytest (the neutral app's virtual
    environment).

    With one job, or one run, pytest prints straight to the terminal. With
    more, each worker gets a test database of its own (services/test_runs)
    and every run's output is shown whole as soon as it ends.
    """
    if any(level in _SERIAL_LEVELS for level in levels):
        jobs = 1
    features = len(test_paths)
    units = _plan_units(
        test_paths,
        levels,
        extra_sources,
        environment,
        split=1 < jobs and features < jobs,
    )
    runnable = test_runs.balance([u for u in units if u.dirs], jobs, _timings())
    workers = min(jobs, len(runnable))

    run_rcs: dict[int, Path] = {}
    if coverage_dir is not None:
        _prepare_coverage(coverage_dir)
        for number, unit in enumerate(runnable, start=1):
            run_rcs[id(unit)] = _run_rc(coverage_dir, number)

    databases: list[str] = []
    if workers > 1:
        env = environment if environment is not None else os.environ
        databases, problem = test_runs.prepare_worker_databases(env, workers)
        if not databases:
            click.secho(f"  Running the tests one at a time: {problem}.", dim=True)
            workers = 1

    passed = failed = skipped = 0

    def count(code: int) -> None:
        nonlocal passed, failed, skipped
        if code == 0:
            passed += 1
        elif code == 5:
            # pytest exit code 5 = no tests collected (not a failure)
            skipped += 1
        else:
            failed += 1

    if workers > 1:
        click.secho(
            f"  {len(runnable)} test runs on {workers} workers, each with its own "
            "test database.",
            dim=True,
        )
        shown = {"last": None}

        def show(_, unit, code, output):
            _header(unit, shown["last"])
            shown["last"] = unit
            click.echo(output, nl=False)
            count(code)

        color = sys.stdout.isatty()
        test_runs.run_parallel(
            runnable,
            databases,
            lambda u: _pytest_command(
                u, keyword, verbose, python, color, run_rcs.get(id(u))
            ),
            show,
        )
        # A feature whose levels all lacked test files still says so.
        for unit in units:
            if not unit.dirs:
                _header(unit, None)
    else:
        previous = None
        for unit in units:
            _header(unit, previous)
            previous = unit
            if not unit.dirs:
                continue
            result = run(
                _pytest_command(
                    unit, keyword, verbose, python, cov_rc=run_rcs.get(id(unit))
                ),
                check=False,
                env=unit.env,
                cwd=unit.cwd,
                tool_hint=(
                    "Install pytest in the active environment, e.g.:\n"
                    "  pip install pytest"
                ),
            )
            count(result.returncode)

    if coverage_dir is not None and passed + failed:
        _report_coverage(coverage_dir, python)

    click.echo()
    if passed + failed + skipped == 0:
        click.secho(
            "⚠️  No tests ran. No test_*.py files at the selected levels.",
            fg="yellow",
        )
        return

    # These count pytest runs, not tests: pytest already printed the test
    # counts, and "1 passed" under "3 passed in 0.06s" reads as if two tests
    # went missing.
    parts = [f"{passed} passed"]
    if skipped:
        parts.append(f"{skipped} skipped")
    if failed:
        parts.append(f"{failed} failed")
    summary = "Test runs: " + ", ".join(parts)

    if failed == 0:
        click.secho(f"✅ {summary}.", fg="green")
    else:
        click.secho(f"❌ {summary}.", fg="red")
        raise SystemExit(1)


@click.command(
    "feature:test",
    short_help="Run pytest on one or all features of the active product.",
)
@click.argument("feature_ref", required=False, metavar="FEATURE_REF")
@click.option(
    "-k", "keyword", help="Only run tests matching this keyword (passed to pytest)."
)
@click.option("-v", "verbose", is_flag=True, help="Verbose pytest output.")
@click.option("--unit", is_flag=True, help="Run only unit tests.")
@click.option("--integration", is_flag=True, help="Run only integration tests.")
@click.option("--functional", is_flag=True, help="Run only functional tests.")
@click.option("--e2e", is_flag=True, help="Run only end-to-end (Selenium) tests.")
@click.option(
    "--load",
    is_flag=True,
    help="Run only test_*.py files under tests/load (Locust files run with 'splent product:locust').",
)
@click.option(
    "--with",
    "with_features",
    multiple=True,
    metavar="FEATURE",
    help="Load FEATURE from its working copy at the workspace root too, instead "
    "of the version the product pins. Repeatable.",
)
@click.option(
    "--neutral",
    is_flag=True,
    help="Run the tests in a neutral app instead of the product's: the "
    "framework, the feature, the releases of what it requires and the "
    "default configuration. Automatic for a feature the product does not "
    "declare.",
)
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    help="Test runs at a time, each on its own test database. Defaults to "
    "SPLENT_TEST_JOBS, or every CPU but two, up to 12.",
)
@click.option(
    "--cov",
    "cov",
    is_flag=True,
    help="Measure the coverage of the features' code (their tests left out) "
    "and print it per feature, with an HTML and a JSON report.",
)
# The neutral app as the CLI container resolved it, for the run in the
# product's container, which then fetches nothing.
@click.option("--neutral-member", "neutral_members", multiple=True, hidden=True)
def feature_test(
    feature_ref,
    keyword,
    verbose,
    unit,
    integration,
    functional,
    e2e,
    load,
    with_features,
    neutral,
    jobs,
    cov,
    neutral_members,
):
    """
    Run the test suite for features declared in the active product.

    \b
    By default, runs unit + integration + functional tests.
    Use flags to select specific levels.

    \b
    Examples:
        splent feature:test                    # all features, default levels
        splent feature:test auth               # only auth feature
        splent feature:test --unit             # only unit tests
        splent feature:test auth --functional  # functional tests for auth
        splent feature:test -k test_login -v   # keyword filter, verbose
        splent feature:test -j 1               # one test run at a time
        splent feature:test profile --with auth  # profile's tests, auth's working copy
        splent feature:test recaptcha          # not in the product: a neutral app
        splent feature:test theme --neutral    # in the product, tested without it
        splent feature:test --cov              # and the coverage per feature

    \b
    The app under test loads the feature whose tests run from the copy those
    tests come from. --with does the same for other features the tests
    cross into, so changes made to two features together are tested
    together.

    A feature's unit, integration and functional tests share one pytest
    run, and several runs go at once (--jobs), each on a test database of
    its own: MARIADB_TEST_DATABASE for the first worker, <that name>_2 and
    so on for the others, created when missing.

    A feature the product does not declare is tested in a neutral app, and
    --neutral chooses it for one the product declares. The neutral app is a
    new product holding the framework, the feature, the newest releases of
    what it requires and of what its tests import, and their default
    configuration. Nothing of the product's templates, config.py or .env
    reaches it, only its test database. --with puts a working copy in place
    of a release there.
    """
    levels_flags = (
        ("unit", unit),
        ("integration", integration),
        ("functional", functional),
        ("e2e", e2e),
        ("load", load),
    )
    neutral = neutral or bool(neutral_members)
    if neutral and not feature_ref:
        raise click.UsageError(
            "--neutral builds the app for one feature. Name it: "
            "splent feature:test <feature> --neutral"
        )
    if not _is_product_container():
        argv = _passthrough_args(
            feature_ref, keyword, verbose, levels_flags, with_features, jobs, cov
        )
        if feature_ref and (neutral or declaring_product(feature_ref) is None):
            members = neutral_plan(feature_ref, with_features)
            argv.append("--neutral")
            for member in members:
                argv += ["--neutral-member", member.entry]
        _delegate_to_web_container(argv)

    jobs = jobs or test_runs.default_jobs()
    if feature_ref and (neutral or declaring_product(feature_ref) is None):
        if cov:
            click.secho(
                "  --cov measures a product's app; this neutral run is not measured.",
                fg="yellow",
            )
        _run_neutral(
            feature_ref,
            neutral_members,
            with_features,
            _resolve_levels(unit, integration, functional, e2e, load),
            keyword,
            verbose,
            jobs,
        )
        return

    # Look the feature up first: an undeclared one is refused before the
    # guard builds an app that could not load it anyway.
    feature_roots = _get_feature_roots(feature_ref)
    extra_sources = _working_copies(with_features)
    feature_roots = _with_working_copies(feature_roots, extra_sources)

    _validate_testing_environment()

    levels = _resolve_levels(unit, integration, functional, e2e, load)

    test_paths = _collect_test_paths(feature_roots)

    if not test_paths:
        click.secho("⚠️  No test directories found.", fg="yellow")
        return

    label = feature_ref or f"{len(test_paths)} feature(s)"
    level_labels = ", ".join(levels)
    click.secho(f"\n🧪 Running tests for {label} [{level_labels}]...", fg="cyan")

    coverage_dir = (
        coverage_dir_for(context.workspace(), context.active_app()) if cov else None
    )
    _run_pytest(
        test_paths,
        levels,
        keyword,
        verbose,
        extra_sources,
        jobs=jobs,
        coverage_dir=coverage_dir,
    )


cli_command = feature_test
