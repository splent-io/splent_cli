"""
splent feature:contract

Infer the feature contract from source code at any time during development.

By default it is a dry-run: shows what the contract would look like and
highlights differences from what is currently written in pyproject.toml.

Use --write to actually update [tool.splent.contract] in pyproject.toml
without touching version, git tags, or PyPI.

Works with both editable features (no version) and versioned features (@v1.x.x).
"""

import os
import re
import tomllib

import click
from pathlib import Path

from splent_cli.utils.feature_package import package_dir
from splent_cli.utils.io_utils import read_env_file
from splent_cli.services import context
from splent_cli.commands.feature.feature_release import (
    REVISION_ID_MAX,
    _interactive,
    infer_contract,
    merge_preserved,
    requirement_problems,
    revision_id_problems,
    write_contract,
)
from splent_cli.utils.feature_resolution import package_identifier, resolve_feature_ref
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.contract_freshness import mark_contract_fresh
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils import project_toml
from splent_cli.utils.front_marks import MARKS
from splent_cli.utils.cache_utils import cache_dir


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


# ─────────────────────────────────────────────────────────────────────────────
# Public API — used by feature:release and others
# ─────────────────────────────────────────────────────────────────────────────


def update_contract(feature_path: str, namespace: str, feature_name: str) -> dict:
    """Infer the contract from source code and write it to pyproject.toml.

    Returns the inferred contract dict. Can be called from any command.
    """
    contract = infer_contract(feature_path, namespace, feature_name)
    pyproject_path = os.path.join(feature_path, "pyproject.toml")
    _refuse_unusable_jobs(pyproject_path, feature_name, contract.get("commands", []))
    write_contract(pyproject_path, contract, feature_name)
    return contract


def _refuse_unusable_jobs(pyproject_path: str, feature_name: str, commands) -> None:
    """Stop when [tool.splent.schedule] declares a job that cannot run: a
    command the feature does not contribute, a cron that cannot be read.
    The boot would leave it out with an error in the log, after a deploy."""
    from splent_cli.utils.schedule_check import feature_problems

    if not os.path.isfile(pyproject_path):
        return
    data = load_toml(pyproject_path, what="pyproject.toml")
    splent = data.get("tool", {}).get("splent", {})
    problems = feature_problems(
        feature_name, splent if isinstance(splent, dict) else {}, commands
    )
    if problems:
        raise click.ClickException(
            "[tool.splent.schedule] declares jobs that cannot run:\n  "
            + "\n  ".join(problems)
        )


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _resolve_feature(feature_ref: str, workspace: str) -> tuple[Path, str, str]:
    """Resolve a feature as feature:drift does, see
    :mod:`splent_cli.utils.feature_resolution`, or exit naming where it was
    looked for."""
    found = resolve_feature_ref(feature_ref, Path(workspace))
    if found is None:
        identifier = package_identifier(local_ref(feature_ref))
        base, at, version = identifier.partition("@")
        ns_raw, slash, name = base.rpartition("/")
        ns = normalize_namespace(ns_raw) if slash else DEFAULT_NAMESPACE
        wanted = f"{name}@{version}" if at else name
        raise SystemExit(
            f"❌ Feature not found: {wanted}\n"
            f"   Looked for it at the workspace root and in "
            f".splent_cache/features/{ns}/.\n"
            f"   Run: splent feature:clone {ns.replace('_', '-')}/{name}"
        )
    path, ns, name = found
    return path, ns, name


def _in_cache(path: Path, workspace: str) -> bool:
    """Is ``path`` inside the workspace's .splent_cache?

    Everything there is a copy fetched for products to use: a pinned
    ``name@version`` snapshot, or a legacy unversioned clone. Neither is
    where a feature is edited.
    """
    cache_root = (cache_dir(workspace)).resolve()
    try:
        path.resolve().relative_to(cache_root)
    except ValueError:
        return False
    return True


def _written_contract(pyproject_path: Path) -> dict:
    """The ``[tool.splent.contract]`` table as written, or empty."""
    if not pyproject_path.exists():
        return {}
    data = load_toml(pyproject_path, what="pyproject.toml")
    raw = data.get("tool", {}).get("splent", {}).get("contract", {})
    return raw if isinstance(raw, dict) else {}


def _read_current_contract(pyproject_path: Path) -> dict:
    """Read the contract block currently written in pyproject.toml."""
    if not pyproject_path.exists():
        return {}
    data = load_toml(pyproject_path, what="pyproject.toml")
    raw = data.get("tool", {}).get("splent", {}).get("contract", {})
    ext = raw.get("extensible", {})
    return {
        "archetype": raw.get("archetype"),
        "category": raw.get("category"),
        "tags": raw.get("tags", []),
        "routes": raw.get("provides", {}).get("routes", []),
        "blueprints": raw.get("provides", {}).get("blueprints", []),
        "models": raw.get("provides", {}).get("models", []),
        "commands": raw.get("provides", {}).get("commands", []),
        "commands_help": raw.get("provides", {}).get("commands_help", {}),
        "hooks": raw.get("provides", {}).get("hooks", []),
        "services": raw.get("provides", {}).get("services", []),
        "signals": raw.get("provides", {}).get("signals", []),
        "translations": raw.get("provides", {}).get("translations", []),
        "docker": raw.get("provides", {}).get("docker", []),
        "requires_features": raw.get("requires", {}).get("features", []),
        "routes_manual": raw.get("provides", {}).get("routes_manual", []),
        "requires_features_manual": raw.get("requires", {}).get("features_manual", []),
        "requires_features_optional": raw.get("requires", {}).get(
            "features_optional", []
        ),
        "env_vars": raw.get("requires", {}).get("env_vars", []),
        "config_keys": raw.get("requires", {}).get("config_keys", []),
        "requires_signals": raw.get("requires", {}).get("signals", []),
        "extensible_services": ext.get("services", []),
        "extensible_templates": ext.get("templates", []),
        "extensible_models": ext.get("models", []),
        "extensible_hooks": ext.get("hooks", []),
        "extensible_routes": ext.get("routes", False),
        "docker_services": raw.get("docker", {}).get("services", []),
        "docker_ports": raw.get("docker", {}).get("ports", []),
        "docker_volumes": raw.get("docker", {}).get("volumes", []),
        "docker_networks": raw.get("docker", {}).get("networks", []),
        **{f"front_{mark}": raw.get("front", {}).get(mark, []) for mark in MARKS},
    }


def _diff_field(label: str, old: list, new: list) -> list[str]:
    """Return lines describing added/removed items in a contract field."""
    lines = []
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    for item in added:
        lines.append(click.style(f"    + {label}: {item}", fg="green"))
    for item in removed:
        lines.append(click.style(f"    - {label}: {item}", fg="red"))
    return lines


def _help_entries(table) -> dict[str, tuple[str, str]]:
    """``provides.commands_help`` as ``{name: (usage, help)}``."""
    if not isinstance(table, dict):
        return {}
    entries = {}
    for name, entry in table.items():
        entry = entry if isinstance(entry, dict) else {}
        entries[str(name)] = (
            str(entry.get("usage", "") or ""),
            str(entry.get("help", "") or ""),
        )
    return entries


def _diff_commands_help(old_table, new_table) -> list[str]:
    """What a rewrite changes in ``provides.commands_help``: the usage and
    the help line of each command, which come from its decorators and its
    docstring."""
    old, new = _help_entries(old_table), _help_entries(new_table)
    label = "provides.commands_help"
    lines = []
    for name in sorted(set(old) | set(new)):
        if name not in old:
            lines.append(click.style(f"    + {label}: {name}", fg="green"))
        elif name not in new:
            lines.append(click.style(f"    - {label}: {name}", fg="red"))
        else:
            for field, before, after in zip(("usage", "help"), old[name], new[name]):
                if before != after:
                    lines.append(
                        click.style(
                            f"    ~ {label}.{name}.{field}: {before!r} → {after!r}",
                            fg="green",
                        )
                    )
    return lines


def _print_contract(contract: dict, feature_name: str) -> None:
    """Pretty-print an inferred contract dict."""

    def _fmt(items: list) -> str:
        if not items:
            return "[]"
        return "[" + ", ".join(f'"{i}"' for i in items) + "]"

    click.echo()
    if contract.get("archetype"):
        click.echo(click.style("  [tool.splent.contract]", fg="bright_black"))
        click.echo(f'  archetype  = "{contract["archetype"]}"')
        click.echo()
    click.echo(click.style("  [tool.splent.contract.provides]", fg="bright_black"))
    click.echo(f"  routes     = {_fmt(contract['routes'])}")
    click.echo(f"  blueprints = {_fmt(contract['blueprints'])}")
    click.echo(f"  models     = {_fmt(contract['models'])}")
    click.echo(f"  commands   = {_fmt(contract['commands'])}")
    click.echo(f"  hooks      = {_fmt(contract['hooks'])}")
    click.echo(f"  services   = {_fmt(contract['services'])}")
    click.echo(f"  signals    = {_fmt(contract.get('signals', []))}")
    click.echo(f"  translations = {_fmt(contract.get('translations', []))}")
    click.echo(f"  docker     = {_fmt(contract['docker'])}")
    click.echo()
    click.echo(click.style("  [tool.splent.contract.requires]", fg="bright_black"))
    click.echo(f"  features   = {_fmt(contract['requires_features'])}")
    click.echo(
        f"  features_optional = {_fmt(contract.get('requires_features_optional', []))}"
    )
    click.echo(f"  env_vars   = {_fmt(contract['env_vars'])}")
    if contract.get("config_keys"):
        click.echo(f"  config_keys = {_fmt(contract['config_keys'])}")
    click.echo(f"  signals    = {_fmt(contract.get('requires_signals', []))}")
    click.echo()
    click.echo(click.style("  [tool.splent.contract.extensible]", fg="bright_black"))
    click.echo(f"  services   = {_fmt(contract.get('extensible_services', []))}")
    click.echo(f"  templates  = {_fmt(contract.get('extensible_templates', []))}")
    click.echo(f"  models     = {_fmt(contract.get('extensible_models', []))}")
    click.echo(f"  hooks      = {_fmt(contract.get('extensible_hooks', []))}")
    click.echo(f"  routes     = {contract.get('extensible_routes', False)}")

    if contract.get("front"):
        click.echo()
        click.echo(click.style("  [tool.splent.contract.front]", fg="bright_black"))
        for mark, rules in contract["front"].items():
            click.echo(f"  {mark} = {_fmt(rules)}")

    dc = contract.get("docker_contract", {})
    if dc.get("services"):
        click.echo()
        click.echo(click.style("  [tool.splent.contract.docker]", fg="bright_black"))
        click.echo(f"  services    = {_fmt(dc.get('services', []))}")
        click.echo(f"  ports       = {_fmt(dc.get('ports', []))}")
        click.echo(f"  volumes     = {_fmt(dc.get('volumes', []))}")
        click.echo(f"  networks    = {_fmt(dc.get('networks', []))}")
        click.echo(f"  build       = {dc.get('build', False)}")
        click.echo(f"  healthcheck = {dc.get('healthcheck', False)}")
        click.echo()
        click.echo(
            click.style("  [tool.splent.contract.docker.depends_on]", fg="bright_black")
        )
        click.echo(f"  services    = {_fmt(dc.get('depends_on_services', []))}")
    click.echo()


def _print_diff(current: dict, inferred: dict) -> bool:
    """
    Print a diff between current and inferred contract.
    Returns True if there are any changes.
    """
    FIELDS = [
        ("routes", "routes"),
        ("blueprints", "blueprints"),
        ("models", "models"),
        ("commands", "commands"),
        ("hooks", "hooks"),
        ("services", "services"),
        ("docker", "docker"),
        ("requires_features", "requires.features"),
        ("requires_features_optional", "requires.features_optional"),
        ("env_vars", "requires.env_vars"),
        ("config_keys", "requires.config_keys"),
        ("signals", "provides.signals"),
        ("translations", "provides.translations"),
        ("requires_signals", "requires.signals"),
        ("extensible_services", "extensible.services"),
        ("extensible_templates", "extensible.templates"),
        ("extensible_models", "extensible.models"),
        ("extensible_hooks", "extensible.hooks"),
        ("docker_services", "docker.services"),
        ("docker_ports", "docker.ports"),
        ("docker_volumes", "docker.volumes"),
        ("docker_networks", "docker.networks"),
        *((f"front_{mark}", f"front.{mark}") for mark in MARKS),
    ]

    diff_lines = []

    # archetype is a scalar, not a list — compare it directly
    old_arch = current.get("archetype")
    new_arch = inferred.get("archetype")
    if new_arch and old_arch != new_arch:
        if old_arch:
            diff_lines.append(click.style(f"    - archetype: {old_arch}", fg="red"))
        diff_lines.append(click.style(f"    + archetype: {new_arch}", fg="green"))

    # extensible.routes is a boolean; a flip alone is still a change to write
    old_routes = bool(current.get("extensible_routes", False))
    new_routes = bool(inferred.get("extensible_routes", False))
    if old_routes != new_routes:
        diff_lines.append(
            click.style(
                f"    ~ extensible.routes: {old_routes} → {new_routes}",
                fg="green" if new_routes else "red",
            )
        )

    for key, label in FIELDS:
        diff_lines.extend(
            _diff_field(label, current.get(key, []), inferred.get(key, []))
        )
    # A changed docstring changes only this table, which --write rewrites
    # too: compared here, or the contract never got it.
    diff_lines.extend(
        _diff_commands_help(
            current.get("commands_help", {}), inferred.get("commands_help", {})
        )
    )

    if not diff_lines:
        return False

    click.echo()
    click.echo(click.style("  Changes detected:", bold=True))
    for line in diff_lines:
        click.echo(f"  {line}")
    click.echo()
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Command
# ─────────────────────────────────────────────────────────────────────────────


@click.command(
    "feature:contract",
    short_help="Infer and optionally update the feature contract from source code.",
)
@click.argument("feature_ref")
@click.option(
    "--write",
    is_flag=True,
    help="Write the inferred contract to pyproject.toml (default: dry-run only).",
)
@click.option(
    "--inject-config/--no-inject-config",
    "inject_config",
    default=None,
    help="With --write, run feature:inject-config when config.py is missing or "
    "lacks a variable, without asking. Without a terminal and without either "
    "flag it is not run.",
)
@context.requires_product
def feature_contract(feature_ref, write, inject_config):
    """
    Infer the feature contract from source code at any time during development.

    \b
    By default this is a dry-run: it shows the inferred contract and highlights
    any differences from what is currently written in pyproject.toml.

    \b
    Use --write to update [tool.splent.contract] in pyproject.toml without
    touching version, git tags, or publishing anything.

    \b
    requires.env_vars lists the environment variables the feature reads
    (os.getenv, os.environ), which check:product expects a product to set.
    requires.config_keys lists the app.config keys it reads
    (current_app.config.get, app.config[...]) and sets nowhere itself,
    which a product's config.py may set. The keys of Flask, the framework,
    the extensions it sets up and other features are left out.

    \b
    When --write finds config.py missing, or missing a variable the feature
    reads, it offers feature:inject-config. --inject-config runs it without
    asking and --no-inject-config never does; without a terminal and
    without either flag it is not run, and the command says how to run it.

    \b
    FEATURE_REF is a short name (notes), a package name
    (splent_feature_notes), either one under a namespace (splent-io/notes),
    or a pinned snapshot (splent-io/notes@v1.2.0).

    \b
    Examples:
      splent feature:contract notes
      splent feature:contract splent_feature_notes --write
      splent feature:contract splent-io/splent_feature_notes --write
    """
    workspace = str(context.workspace())
    cache_path, ns, name = _resolve_feature(feature_ref, workspace)

    if write and _in_cache(cache_path, workspace):
        click.secho(
            f"❌ {cache_path.name} is a copy in .splent_cache, which products "
            "use as fetched and which is not edited in place.\n"
            f"   Run 'splent feature:unlock {name}' to create an editable copy "
            "at the workspace root, then write its contract there.",
            fg="red",
        )
        raise SystemExit(1)

    pyproject_path = cache_path / "pyproject.toml"

    click.echo()
    click.echo(click.style(f"  feature:contract · {name}", bold=True))
    click.echo(click.style(f"  {'─' * 60}", fg="bright_black"))

    # Infer contract from source
    click.echo("  🔍 Scanning source code…")
    inferred = infer_contract(str(cache_path), ns, name)

    # What --write keeps from the written contract (features_manual,
    # routes_manual, features_optional) is merged here the same way, so the
    # dry-run diff shows exactly what --write would produce, including real
    # drops of stale inferred deps.
    current = _read_current_contract(pyproject_path)
    scanned_optional = set(inferred.get("requires_features_optional", []))
    inferred = merge_preserved(inferred, _written_contract(pyproject_path))
    for label, values in (
        ("requires.features_manual", inferred["requires_features_manual"]),
        ("provides.routes_manual", inferred["routes_manual"]),
        (
            "requires.features_optional the scan does not find",
            sorted(set(inferred["requires_features_optional"]) - scanned_optional),
        ),
    ):
        if values:
            click.echo(
                click.style(f"  Preserving {label}: ", fg="bright_black")
                + ", ".join(values)
            )

    # A version specifier is written by hand after a name. One that is not
    # PEP 440 would break every reader of the contract, so it is refused
    # here, in the dry run too, before anyone publishes it.
    problems = requirement_problems(inferred)
    if problems:
        click.secho(
            "  ❌ These requirements are not valid, so the contract cannot be written:",
            fg="red",
        )
        for problem in problems:
            click.secho(f"     {problem}", fg="red")
        click.echo(
            '     Write a short name with an optional PEP 440 specifier, such as "notes>=1.20.0".'
        )
        raise SystemExit(1)

    # A migration no database can record: refused here, in the dry run too,
    # as feature:release refuses it, before anyone releases it.
    long_ids = revision_id_problems(str(cache_path), name)
    if long_ids:
        click.secho(
            f"  ❌ These revision ids are longer than the {REVISION_ID_MAX} "
            "characters alembic_version.version_num holds:",
            fg="red",
        )
        for problem in long_ids:
            click.secho(f"     {problem}", fg="red")
        click.echo(
            "     The upgrade would run the migration and then fail to record "
            "it.\n     Shorten the revision id, and every down_revision that "
            "names it."
        )
        raise SystemExit(1)

    # Show inferred contract
    click.echo(click.style("  Inferred contract:", bold=True))
    _print_contract(inferred, name)

    # Flatten docker_contract into top-level keys for diff comparison
    dc = inferred.get("docker_contract", {})
    inferred["docker_services"] = dc.get("services", [])
    inferred["docker_ports"] = dc.get("ports", [])
    inferred["docker_volumes"] = dc.get("volumes", [])
    inferred["docker_networks"] = dc.get("networks", [])
    for mark in MARKS:
        inferred[f"front_{mark}"] = inferred.get("front", {}).get(mark, [])

    # Compare with current
    has_changes = _print_diff(current, inferred)

    if not has_changes:
        click.secho("  ✅ Contract is already up to date.", fg="green")
        if write:
            mark_contract_fresh(str(cache_path))
        # Reported here too: a settings gap has nothing to do with whether
        # the contract changed, and an up to date contract is exactly when
        # nobody would think to look.
        _check_declared_config(cache_path, inferred)
        _report_config_keys(inferred)
        _report_params(cache_path, name)
        click.echo()
        return

    if not write:
        click.echo(
            click.style("  Dry-run, ", fg="yellow")
            + "run with "
            + click.style("--write", bold=True)
            + " to update pyproject.toml."
        )
        _check_declared_config(cache_path, inferred)
        _report_config_keys(inferred)
        _report_params(cache_path, name)
        click.echo()
        return

    # Write
    try:
        update_contract(str(cache_path), ns, name)
    except OSError as e:
        click.secho(f"❌ Could not write {pyproject_path}: {e}", fg="red")
        raise SystemExit(1)
    click.secho("  ✅ Contract written to pyproject.toml.", fg="green")

    # Check if config.py needs updating
    _check_config_py(cache_path, ns, name, inferred, inject_config)

    # And whether the settings it reads are declared where a product looks
    _check_declared_config(cache_path, inferred)
    _report_config_keys(inferred)
    _report_params(cache_path, name)

    click.echo()


# Variables whose value is a credential. A default for one of these does not
# belong in a committed file, so they are expected to be absent from the
# declaration and are not reported as missing.
_SECRET = re.compile(r"(SECRET|PASSWORD|API_KEY|TOKEN|_KEY$)")

# Set for every product by the framework and the compose files. A feature
# that reads one is asking where it is running, not offering a setting, so
# declaring a default for it would be claiming something it does not own.
_FRAMEWORK_VARS = {
    "FLASK_APP",
    "PYTHONPATH",
    "SPLENT_APP",
    "SPLENT_ENV",
    "SPLENT_HOST_PROJECT_DIR",
    "SPLENT_NETWORK",
    "WORKING_DIR",
}


def _check_declared_config(feature_path, inferred):
    """Report settings the feature reads but declares nowhere.

    A variable that appears only as an ``os.getenv`` fallback is invisible:
    a product cannot discover the knob exists, and nothing tells a reader of
    the pyproject what happens if it is left alone. ``[tool.splent.config]``
    is where that is written down, whether or not the feature ships a
    container. The keys read from app.config are not asked for here
    (:func:`_report_config_keys`): a line there becomes an environment
    variable, which the feature does not read, and a list or a table stops
    product:env --merge.
    """
    env_vars = [
        v
        for v in inferred.get("env_vars", [])
        if not _SECRET.search(v) and v not in _FRAMEWORK_VARS
    ]
    if not env_vars:
        return

    pyproject = feature_path / "pyproject.toml"
    try:
        with open(pyproject, "rb") as handle:
            data = project_toml.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return

    splent = data.get("tool", {}).get("splent", {})
    declared = set(splent.get("config", {})) | set(splent.get("config_schema", {}))
    # A feature that ships a service may state a default next to its compose
    # file instead, which is equally visible to product:env --merge.
    declared |= set(
        read_env_file(feature_path / "docker" / ".env.example", errors="replace")
    )

    missing = sorted(set(env_vars) - declared)
    if not missing:
        return

    click.echo()
    click.secho(
        f"  ⚠  {len(missing)} setting(s) read but not declared in "
        f"[tool.splent.config]: {', '.join(missing)}",
        fg="yellow",
    )
    click.secho(
        "     Add one line per variable, the value being its default, so a\n"
        "     product can see the knob and override only what it decides.",
        dim=True,
    )


def _report_config_keys(inferred):
    """Say which app.config keys the feature reads and no feature sets.

    A product's config.py sets them, or the feature falls back to the
    default it reads them with. That is the only way for a list or a table
    (theme's SITE_NAV): a line in [tool.splent.config] reaches the app as
    an environment variable, which holds a string, and product:env --merge
    stops on anything else. A scalar key becomes a parameter there only
    when the feature's config.py reads it with os.getenv.
    """
    keys = inferred.get("config_keys", [])
    if not keys:
        return
    click.echo()
    click.secho(
        f"  ℹ  {len(keys)} setting(s) read from app.config that no feature "
        f"sets (requires.config_keys): {', '.join(keys)}",
        fg="cyan",
    )
    click.secho(
        "     A product sets them in its config.py, the only place for a list\n"
        "     or a table. To make a scalar one a parameter a product sets in\n"
        "     [tool.splent.config], read it with os.getenv in the feature's\n"
        "     config.py and declare its default there.",
        dim=True,
    )


def _report_params(feature_path, name):
    """Say what [tool.splent.config_schema] declares, and what of it changed
    since the latest release in a way that breaks a product: feature:release
    refuses that change without a major bump (a minor one below 1.0.0)."""
    from splent_framework.params.schema import read_pyproject

    from splent_cli.services import feature_model
    from splent_cli.utils.feature_params import release_compatibility

    pyproject = feature_path / "pyproject.toml"
    try:
        with open(pyproject, "rb") as handle:
            declared = read_pyproject(name, project_toml.load(handle))
    except (OSError, tomllib.TOMLDecodeError):
        return
    if not declared.declared:
        return
    click.echo()
    count = len(declared.params)
    click.secho(
        f"  ℹ  {count} parameter{'s' if count != 1 else ''} declared in "
        "[tool.splent.config_schema]",
        fg="cyan",
    )
    for error in declared.errors:
        click.secho(f"  ❌ [tool.splent.config_schema] {error}", fg="red")
    for problem in feature_model.problems(feature_path, name):
        click.secho(f"  ❌ {feature_model.FEATURE_MODEL}: {problem}", fg="red")
    compat = release_compatibility(str(feature_path), name)
    if compat.changes:
        click.secho(
            f"  ⚠  Since {compat.previous}, changes that break a product that "
            "sets them:",
            fg="yellow",
        )
        for change in compat.changes:
            click.secho(f"     {change}", fg="yellow")
        click.secho(
            f"     The next release must be a {compat.required_bump()} version.",
            dim=True,
        )


def _wants_inject_config(question: str, name: str, inject: bool | None) -> bool:
    """Whether to run feature:inject-config: the flag when one was given,
    else the answer to QUESTION. Without a terminal nobody can answer, and
    click.confirm aborted the whole command after the contract was written,
    so it is not asked and not run."""
    if inject is not None:
        return inject
    if not _interactive():
        click.secho(
            f"     Not asked without a terminal. Run 'splent feature:inject-config "
            f"{name}', or pass --inject-config.",
            dim=True,
        )
        return False
    return click.confirm(question, default=True)


def _check_config_py(feature_path, ns, name, inferred, inject=None):
    """Warn if config.py is missing or stale relative to the inferred contract.

    ``inject`` is --inject-config (True), --no-inject-config (False) or
    neither (None), see :func:`_wants_inject_config`.
    """
    from splent_cli.commands.feature.feature_inject_config import (
        _is_regenerable,
        read_config_env_vars,
    )

    config_path = package_dir(feature_path, name, ns) / "config.py"

    # Only the environment variables: feature:inject-config writes os.getenv
    # reads, so offering it for a key read from app.config would change
    # nothing (_report_config_keys says what to do with those).
    env_vars = inferred.get("env_vars", [])
    if not env_vars:
        return

    if not config_path.exists():
        click.echo()
        click.secho(
            f"  ⚠  config.py not found, {len(env_vars)} env var(s) detected but not injected into app.config.",
            fg="yellow",
        )
        if _wants_inject_config(
            "     Run feature:inject-config to generate it?", name, inject
        ):
            from splent_cli.commands.feature.feature_inject_config import (
                feature_inject_config,
            )

            ctx = click.get_current_context()
            ctx.invoke(feature_inject_config, feature_ref=name, dry_run=False)
        return

    # Config exists: check for missing vars, whatever style it reads them in
    existing = read_config_env_vars(config_path)
    missing = sorted(set(env_vars) - existing)

    if missing:
        click.echo()
        click.secho(
            f"  ⚠  config.py is missing {len(missing)} env var(s): {', '.join(missing)}",
            fg="yellow",
        )
        text = config_path.read_text(encoding="utf-8", errors="replace")
        if not _is_regenerable(text):
            # Regenerating a hand-written config.py would discard what it
            # does besides reading variables, so it is not offered.
            click.secho(
                "     config.py was written by hand: add them to it, or run "
                f"'splent feature:inject-config {name} --force' to replace it.",
                dim=True,
            )
            return
        if _wants_inject_config(
            "     Run feature:inject-config to update it?", name, inject
        ):
            from splent_cli.commands.feature.feature_inject_config import (
                feature_inject_config,
            )

            ctx = click.get_current_context()
            ctx.invoke(feature_inject_config, feature_ref=name, dry_run=False)


cli_command = feature_contract
