"""
check:product, Product-level health checks.

Validates that the active product is correctly wired:
  1. Required env vars from feature contracts are set, and the app.config
     keys the contracts read (requires.config_keys) are listed, set or not
  2. Feature symlinks resolve to real directories
  3. Config overwrites are flagged
  4. Features that loaded but registered no blueprints are warned
  5. Product templates that link a static file that does not exist are warned
"""

import os
import re
import tomllib

import click

from splent_cli.services import context
from splent_cli.utils.workspace_entities import package_of
from splent_cli.utils.feature_utils import (
    load_product_features,
    parse_feature_entry,
)
from splent_cli.utils import project_toml


def _load_feature_toml(path, counters):
    """Parse one feature pyproject.toml, or report it as a failure."""
    try:
        with open(path, "rb") as f:
            return project_toml.load(f)
    except tomllib.TOMLDecodeError as e:
        reason = f"not valid TOML: {e}"
    except OSError as e:
        reason = f"could not be read: {e}"
    click.echo(click.style(f"  ✖  {path} is {reason}", fg="red"))
    if counters is not None:
        counters["fail"] += 1
    return None


def _resolve_feature_pyproject(
    workspace, product_path, ns_safe, name, version, counters=None
):
    """Find and load a feature's pyproject.toml. Returns dict or None.

    A file that is there but cannot be parsed is reported as a failure in
    ``counters`` and yields None, so the other features are still checked.
    """
    # 1. Editable at workspace root
    candidate = os.path.join(workspace, name, "pyproject.toml")
    if os.path.isfile(candidate):
        return _load_feature_toml(candidate, counters)

    # 2. Product symlink
    dir_name = f"{name}@{version}" if version else name
    candidate = os.path.join(
        product_path, "features", ns_safe, dir_name, "pyproject.toml"
    )
    if os.path.isfile(candidate):
        return _load_feature_toml(candidate, counters)

    # 3. Cache
    candidate = os.path.join(
        workspace, ".splent_cache", "features", ns_safe, dir_name, "pyproject.toml"
    )
    if os.path.isfile(candidate):
        return _load_feature_toml(candidate, counters)

    return None


def _load_product_env(product_path: str) -> dict[str, str]:
    """Load the product's docker/.env into a dict."""
    env_file = os.path.join(product_path, "docker", ".env")
    env_vars = {}
    if not os.path.isfile(env_file):
        return env_vars
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env_vars[k.strip()] = v.strip()
    return env_vars


def _short(name: str) -> str:
    return name.removeprefix("splent_feature_")


# ── Env vars ─────────────────────────────────────────────────────────────────


def _check_env_vars(workspace, product_path, features, counters):
    """Check required env vars from feature contracts."""
    click.echo()
    click.secho("  Env Vars", bold=True, fg="cyan")
    click.echo()

    product_env = _load_product_env(product_path)
    if not product_env:
        click.echo(click.style("  ⚠  No docker/.env found", fg="yellow"))
        counters["warn"] += 1
        return

    # Collect required vars per feature
    per_feature: dict[str, list[str]] = {}
    for entry in features:
        ns_safe, name, version = parse_feature_entry(entry)
        data = _resolve_feature_pyproject(
            workspace, product_path, ns_safe, name, version, counters
        )
        if not data:
            continue
        env_vars = (
            data.get("tool", {})
            .get("splent", {})
            .get("contract", {})
            .get("requires", {})
            .get("env_vars", [])
        )
        if env_vars:
            per_feature[name] = env_vars

    if not per_feature:
        click.echo("  No env vars required by any feature contract.")
        return

    # Get injected keys from config trace
    injected_keys: set[str] = set()
    try:
        from splent_cli.utils.dynamic_imports import get_app

        app = get_app()
        trace = app.extensions.get("splent_config_trace", {})
        injected_keys = set(trace.keys())
    except Exception:
        pass

    # Group by variable: var → list of feature short names
    var_features: dict[str, list[str]] = {}
    for name, vars_list in per_feature.items():
        for var in vars_list:
            var_features.setdefault(var, []).append(_short(name))

    # Table
    col_var = 30
    col_feat = 25
    col_src = 14

    click.echo(
        f"  {'Variable':<{col_var}}  {'Feature(s)':<{col_feat}}  {'Source':<{col_src}}  Status"
    )
    click.echo(f"  {'-' * col_var}  {'-' * col_feat}  {'-' * col_src}  {'-' * 10}")

    has_missing = False
    for var in sorted(var_features):
        feats = ", ".join(sorted(var_features[var]))

        if var in product_env:
            src = "docker/.env"
            status = click.style("✔", fg="green")
        elif var in injected_keys:
            src = "inject_config"
            status = click.style("✔", fg="green")
        else:
            src = "-"
            status = click.style("✖ missing", fg="red")
            has_missing = True
            counters["fail"] += 1

        click.echo(
            f"  {var:<{col_var}}  {feats:<{col_feat}}  {src:<{col_src}}  {status}"
        )

    if not has_missing:
        counters["ok"] += 1


def _check_config_keys(workspace, product_path, features):
    """List the app.config keys the features read and no feature sets.

    ``requires.config_keys`` of each contract. They are not environment
    variables: a feature reads most of them with a default, and a list or a
    table (theme's SITE_NAV) can only come from the product's config.py. So
    a key the product leaves alone is shown, never counted as a failure,
    which is what made check:product fail for every product once the
    contracts of auth and theme listed them among the env_vars.
    """
    var_features: dict[str, list[str]] = {}
    for entry in features:
        ns_safe, name, version = parse_feature_entry(entry)
        data = _resolve_feature_pyproject(
            workspace, product_path, ns_safe, name, version, None
        )
        keys = (
            (data or {})
            .get("tool", {})
            .get("splent", {})
            .get("contract", {})
            .get("requires", {})
            .get("config_keys", [])
        )
        for key in keys if isinstance(keys, list) else []:
            var_features.setdefault(str(key), []).append(_short(name))
    if not var_features:
        return

    click.echo()
    click.secho("  Config Keys", bold=True, fg="cyan")
    click.echo()

    config = None
    try:
        from splent_cli.utils.dynamic_imports import get_app

        config = get_app().config
    except Exception:
        pass

    col_var = 30
    col_feat = 25
    click.echo(f"  {'Key':<{col_var}}  {'Feature(s)':<{col_feat}}  Status")
    click.echo(f"  {'-' * col_var}  {'-' * col_feat}  {'-' * 24}")
    for key in sorted(var_features):
        feats = ", ".join(sorted(var_features[key]))
        if config is None:
            status = click.style("? app not built", fg="bright_black")
        elif key in config:
            status = click.style("✔ set", fg="green")
        else:
            status = click.style("· the feature's default", fg="bright_black")
        click.echo(f"  {key:<{col_var}}  {feats:<{col_feat}}  {status}")


# ── Symlinks ─────────────────────────────────────────────────────────────────


def _check_symlinks(product_path, features, counters):
    """Check that feature symlinks resolve correctly."""
    click.echo()
    click.secho("  Symlinks", bold=True, fg="cyan")
    click.echo()

    features_dir = os.path.join(product_path, "features")
    if not os.path.isdir(features_dir):
        click.echo(click.style("  ⚠  No features/ directory", fg="yellow"))
        counters["warn"] += 1
        return

    col_feat = 25
    click.echo(f"  {'Feature':<{col_feat}}  Status")
    click.echo(f"  {'-' * col_feat}  {'-' * 10}")

    broken_count = 0
    for entry in features:
        ns_safe, name, version = parse_feature_entry(entry)
        dir_name = f"{name}@{version}" if version else name
        link = os.path.join(features_dir, ns_safe, dir_name)

        feat_label = _short(name)
        if version:
            feat_label += f"@{version}"

        if os.path.islink(link) and not os.path.exists(link):
            click.echo(
                f"  {feat_label:<{col_feat}}  {click.style('✖ broken', fg='red')}"
            )
            broken_count += 1
        elif os.path.exists(link):
            click.echo(f"  {feat_label:<{col_feat}}  {click.style('✔', fg='green')}")
        else:
            click.echo(
                f"  {feat_label:<{col_feat}}  {click.style('not linked', fg='bright_black')}"
            )

    if broken_count:
        counters["fail"] += broken_count
    else:
        counters["ok"] += 1


# ── Config overwrites ────────────────────────────────────────────────────────


def _check_config_overwrites(counters):
    """Check for config overwrites between features."""
    click.echo()
    click.secho("  Config Overwrites", bold=True, fg="cyan")
    click.echo()

    try:
        from splent_cli.utils.dynamic_imports import get_app

        app = get_app()
    except Exception:
        click.echo(click.style("  ⚠  Could not boot app, skipping", fg="yellow"))
        counters["warn"] += 1
        return

    trace = app.extensions.get("splent_config_trace", {})
    overwrites = {k: v for k, v in trace.items() if v.get("action") == "overwritten"}

    if not overwrites:
        click.echo("  No config key overwrites detected.")
        counters["ok"] += 1
    else:
        col_key = 25
        col_orig = 25

        click.echo(f"  {'Key':<{col_key}}  {'Set by':<{col_orig}}  Overwritten by")
        click.echo(f"  {'-' * col_key}  {'-' * col_orig}  {'-' * 25}")

        for key, info in sorted(overwrites.items()):
            prev_src = info.get("prev_source", "?")
            source = info.get("source", "?")
            if "." in prev_src:
                prev_src = _short(prev_src.rsplit(".", 1)[1])
            if "." in source:
                source = _short(source.rsplit(".", 1)[1])
            click.echo(
                f"  {key:<{col_key}}  {prev_src:<{col_orig}}  "
                f"{click.style(source, fg='yellow')}"
            )

        counters["warn"] += len(overwrites)


# ── Blueprints ───────────────────────────────────────────────────────────────


def _check_blueprints(counters):
    """Check blueprint registration."""
    click.echo()
    click.secho("  Blueprints", bold=True, fg="cyan")
    click.echo()

    try:
        from splent_cli.utils.dynamic_imports import get_app

        app = get_app()
    except Exception:
        click.echo(click.style("  ⚠  Could not boot app, skipping", fg="yellow"))
        counters["warn"] += 1
        return

    bp_trace = app.extensions.get("splent_blueprint_trace", {})

    if not bp_trace:
        click.echo("  No blueprints registered.")
        return

    col_bp = 20
    col_feat = 25

    click.echo(f"  {'Blueprint':<{col_bp}}  Feature")
    click.echo(f"  {'-' * col_bp}  {'-' * col_feat}")

    for bp_name, source in sorted(bp_trace.items()):
        feat = _short(source.rsplit(".", 1)[-1]) if "." in source else source
        click.echo(f"  {bp_name:<{col_bp}}  {feat}")

    counters["ok"] += 1


# ── Static links ─────────────────────────────────────────────────────────────

# A literal filename only. One built at render time ('img/' ~ name) cannot be
# checked without rendering, so it is left alone.
_STATIC_LINK = re.compile(
    r"""url_for\(\s*['"]static['"]\s*,\s*filename\s*=\s*['"]([^'"{}~]+)['"]\s*\)"""
)
# The icon a broken icon link should point at instead, best first: the
# scaffold's favicon.svg, then what products that replaced it tend to ship.
_FAVICONS = (
    ("favicon.svg", "image/svg+xml"),
    ("favicon.ico", "image/x-icon"),
    ("favicon-32.png", "image/png"),
    ("favicon.png", "image/png"),
)


def _favicon_line(static: str) -> str | None:
    for filename, mime in _FAVICONS:
        if os.path.isfile(os.path.join(static, filename)):
            return (
                f'<link rel="icon" type="{mime}" '
                f"href=\"{{{{ url_for('static', filename='{filename}') }}}}\">"
            )
    return None


def _broken_static_links(product_path: str) -> list[tuple]:
    """(template, line number, line, filename) for each link to a missing file.

    Only the product's own templates and the app's static folder, which is
    what url_for('static', ...) serves. A feature's templates link their
    blueprint's static folder and ship with the feature.
    """
    package = os.path.join(product_path, "src", package_of(product_path))
    templates = os.path.join(package, "templates")
    static = os.path.join(package, "static")
    broken = []
    if not os.path.isdir(templates):
        return broken
    for root, dirs, files in os.walk(templates):
        dirs.sort()
        for name in sorted(files):
            if not name.endswith((".html", ".j2", ".jinja", ".jinja2")):
                continue
            path = os.path.join(root, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            rel = os.path.relpath(path, package).replace(os.sep, "/")
            for number, line in enumerate(lines, start=1):
                for filename in _STATIC_LINK.findall(line):
                    target = os.path.join(static, *filename.strip("/").split("/"))
                    if not os.path.isfile(target):
                        broken.append((rel, number, line.strip(), filename))
    return broken


def _check_static_links(product_path, product, counters):
    """Warn about product templates linking a static file that is not there."""
    click.echo()
    click.secho("  Static links", bold=True, fg="cyan")
    click.echo()

    broken = _broken_static_links(product_path)
    if not broken:
        click.echo("  All static links in the product templates resolve.")
        counters["ok"] += 1
        return

    package = package_of(product_path)
    favicon_line = _favicon_line(os.path.join(product_path, "src", package, "static"))
    for rel, number, line, filename in broken:
        click.echo(
            click.style("  ⚠  ", fg="yellow")
            + f"{rel} line {number} links static/{filename}, which does not exist."
        )
        if favicon_line and re.search(r"rel=['\"](shortcut )?icon['\"]", line):
            click.echo(f"     Replace that line with {favicon_line}")
        else:
            click.echo(
                f"     Add the file under src/{package}/static or point the link "
                "at a file that exists there."
            )
    counters["warn"] += len(broken)


# ── Command ──────────────────────────────────────────────────────────────────


@click.command(
    "check:product",
    short_help="Quick health check: env vars, symlinks, and config files.",
)
@context.requires_product
def check_product():
    """Run product-level health checks."""
    product = context.require_app()
    workspace = str(context.workspace())
    product_path = os.path.join(workspace, product)

    counters = {"ok": 0, "fail": 0, "warn": 0}

    click.echo()
    click.secho(f"  check:product · {product}", bold=True, fg="cyan")

    try:
        features = load_product_features(product_path, context.resolve_env())
    except FileNotFoundError:
        click.secho("  pyproject.toml not found", fg="red")
        raise SystemExit(1)

    _check_static_links(product_path, product, counters)

    if not features:
        click.secho("  No features declared.", fg="yellow")
        _print_summary(counters)
        return

    # Report stale contracts before reading them. A check never rewrites a
    # feature's pyproject.toml (doctor runs this too), so it only prints the
    # 'splent feature:contract <feature> --write' hint.
    from splent_cli.utils.contract_freshness import check_and_refresh_contracts

    check_and_refresh_contracts(workspace, features, interactive=False)

    _check_env_vars(workspace, product_path, features, counters)
    _check_config_keys(workspace, product_path, features)
    _check_symlinks(product_path, features, counters)
    _check_config_overwrites(counters)
    _check_blueprints(counters)
    _print_summary(counters)

    if counters["fail"]:
        raise SystemExit(1)


def _print_summary(counters):
    click.echo()
    parts = []
    if counters["ok"]:
        parts.append(click.style(f"{counters['ok']} passed", fg="green"))
    if counters["warn"]:
        parts.append(click.style(f"{counters['warn']} warnings", fg="yellow"))
    if counters["fail"]:
        parts.append(click.style(f"{counters['fail']} failed", fg="red"))
    click.echo("  " + ", ".join(parts))
    click.echo()


cli_command = check_product
