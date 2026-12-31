"""
splent feature:impact

Shows the full dependency impact of a feature within the active product:
what it requires, what depends on it, and what would break if removed.

What it requires is read from each feature's contract and the product's UVL
constraints.

With --products it answers another question, before a release: which of the
products that use the feature would a version of it break. Each one is
tested with that version in containers of its own (services/release_impact).
"""

import json
import os

import click

from splent_cli.utils.feature_utils import get_normalize_feature_name_in_splent_format
from splent_cli.services import context
from splent_cli.commands.feature.feature_order import (
    _uvl_path,
    _build_requires_map,
    _build_reverse_map,
    _closure,
    _parse_entry,
)
from splent_framework.utils.pyproject_reader import PyprojectReader
from splent_cli.utils.refinement_facts import load_order_facts
from splent_cli.utils.refs import short_name


_COLUMNS = ("UVL and contracts", "Install", "Migrations", "Tests")
_VERDICT_COLOR = {"safe": "green", "broken": "red"}


def _candidate(workspace, index, package, version):
    """The version to test: its entry, its working copy and how to name it."""
    from splent_cli.services import marketplace
    from splent_cli.services.neutral_app import NeutralAppError, published_version
    from splent_cli.utils.feature_utils import editable_feature_dirs

    copies = {n: (ns, p) for ns, n, p in editable_feature_dirs(str(workspace))}
    released = marketplace.find_feature(index, package) or {}
    if version is None and package in copies:
        namespace, path = copies[package]
        org = namespace.replace("_", "-")
        return org, f"{org}/{package}", path, "your working copy"
    org = released.get("org") or (
        copies[package][0].replace("_", "-") if package in copies else "splent-io"
    )
    if version is None:
        try:
            version = published_version(workspace, org.replace("-", "_"), package)
        except NeutralAppError as e:
            raise click.ClickException(str(e))
    elif version[:1].isdigit():
        version = f"v{version}"
    return org, f"{org}/{package}@{version}", None, version


def _across_products(feature_ref, version, only, levels, jobs, as_json):
    from pathlib import Path

    from splent_cli.services import line_matrix, release_impact, test_lab
    from splent_cli.utils.feature_utils import (
        editable_feature_dir,
        parse_feature_entry,
    )

    workspace = context.workspace()
    package = get_normalize_feature_name_in_splent_format(
        parse_feature_entry(feature_ref)[1]
    )
    index = line_matrix.index_for(workspace)
    org, entry, copy, label = _candidate(workspace, index, package, version)

    # The workspace's copy of a product stands for the published one.
    targets = {t.name: t for t in release_impact.published_targets(index, org, package)}
    targets |= {t.name: t for t in release_impact.workspace_targets(workspace, package)}
    unknown = sorted(set(only) - set(targets))
    if unknown:
        raise click.ClickException(
            f"{', '.join(unknown)} is not a product that uses {package}."
        )
    chosen = [t for name, t in sorted(targets.items()) if not only or name in only]
    current = [t for t in chosen if copy is None and t.pinned == label]
    chosen = [t for t in chosen if t not in current]

    say = (lambda *a, **k: None) if as_json else click.secho
    say("")
    say(f"  feature:impact  {short_name(package)}, {label}", bold=True)
    if current:
        say(f"  Already on it: {', '.join(t.name for t in current)}", dim=True)
    if not chosen:
        if as_json:
            click.echo(
                json.dumps({"feature": package, "version": label, "products": []})
            )
        else:
            click.echo("  No other product uses it, so there is nothing to test.\n")
        return

    jobs = min(jobs or test_lab.default_jobs(), len(chosen))
    logs = test_lab.log_dir(workspace, "impact", package)
    say(f"  {len(chosen)} product(s) to test, {jobs} at a time", dim=True)
    say(f"  Logs in {logs}", dim=True)
    say("")

    def in_use(target):
        if target.pinned is not None:
            return None
        editable = editable_feature_dir(str(workspace), package)
        return Path(editable) if editable else None

    with test_lab.Lab(logs, jobs) as lab:
        found = release_impact.assess(
            lab,
            chosen,
            package,
            entry,
            Path(copy) if copy else None,
            in_use,
            levels,
            test_lab.test_jobs(jobs),
            say=lambda text: say(f"  {text}", dim=True),
        )

    if as_json:
        click.echo(json.dumps(_impact_json(package, label, found), indent=2))
    else:
        _print_impact(found)
    if any(i.verdict != release_impact.SAFE for i in found):
        raise SystemExit(1)


def _impact_json(package, label, found) -> dict:
    return {
        "feature": package,
        "version": label,
        "products": [
            {
                "product": i.target.name,
                "from": i.target.pinned,
                "checks": {c: i.check(c) for c in _COLUMNS},
                "verdict": i.verdict,
                "why": i.why,
                "moved": i.moved,
                "failed": i.new_failures,
                "log": str(i.result.log or ""),
            }
            for i in found
        ],
    }


def _print_impact(found) -> None:
    from splent_cli.services.release_impact import BROKEN

    width = max(len(i.target.name) for i in found) + 2
    pinned = max(len(i.target.pinned or "working copy") for i in found) + 2
    head = f"  {'Product':<{width}}{'Now':<{pinned}}"
    head += "".join(f"{c:<{len(c) + 2}}" for c in _COLUMNS) + "Verdict"
    click.echo()
    click.secho(head, dim=True)
    colors = {"pass": "green", "FAIL": "red", "-": "bright_black"}
    for i in found:
        line = (
            f"  {i.target.name:<{width}}{i.target.pinned or 'working copy':<{pinned}}"
        )
        for column in _COLUMNS:
            state = i.check(column)
            line += click.style(f"{state:<{len(column) + 2}}", fg=colors[state])
        line += click.style(
            i.verdict, fg=_VERDICT_COLOR.get(i.verdict, "yellow"), bold=True
        )
        click.echo(line)
        if i.why:
            click.secho(f"    {i.why}", fg="bright_black")
        for moved in i.moved:
            click.secho(f"    ⚠ {moved}", fg="yellow")
    if any(i.moved and i.verdict == BROKEN for i in found):
        click.echo()
        click.secho(
            "  ⚠ What fails there may come from that move and not from the "
            "feature.\n    Move the product to that version first, and ask again.",
            fg="yellow",
        )
    click.echo()


@click.command(
    "feature:impact",
    short_help="Show what a feature affects, in a product or in every product.",
)
@click.argument("feature_ref", required=True)
@click.option(
    "--products",
    "across",
    is_flag=True,
    help="Test every product that uses the feature with a version of it.",
)
@click.option(
    "--to",
    "version",
    default=None,
    metavar="VERSION",
    help="With --products, the release to test. Default, your working copy, "
    "or the newest release without one.",
)
@click.option(
    "--product",
    "only",
    multiple=True,
    help="With --products, test this product only. Can be repeated.",
)
@click.option(
    "--level",
    "levels",
    multiple=True,
    type=click.Choice(("unit", "integration", "functional")),
    help="With --products, run this level only. Can be repeated.",
)
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=None,
    help="With --products, products at a time. Default, one for every eight "
    "CPUs, up to 4, while they fit in memory.",
)
@click.option(
    "--json", "as_json", is_flag=True, help="With --products, print it as JSON."
)
def feature_impact(feature_ref, across, version, only, levels, jobs, as_json):
    """
    Show what FEATURE_REF depends on and what depends on it.

    Reads the product's UVL constraints to build a bidirectional dependency
    graph and shows:

    \b
      1. Dependencies, features this one requires to work.
      2. Dependents, features that require this one.
      3. Impact, transitive set of features that would break
                        if this feature were removed.

    FEATURE_REF can be a short name (auth) or full package name
    (splent_feature_auth).

    \b
    With --products it tests, instead, what a version of the feature does to
    every product that uses it: the ones in your workspace and the ones in
    the marketplace. Each is put together as it is released, with only that
    feature moved, in containers of its own, and goes through the checks its
    own CI makes. A product that fails is run again as it is, to tell what
    the version breaks from what was failing already.

    \b
    Examples:
        splent feature:impact auth
        splent feature:impact splent_feature_mail
        splent feature:impact mail --products
        splent feature:impact mail --products --to v1.5.0 --product my_app
    """
    if across:
        _across_products(feature_ref, version, only, levels, jobs, as_json)
        return
    if version or only or levels or jobs or as_json:
        raise click.UsageError(
            "--to, --product, --level, --jobs and --json go with --products."
        )
    product = context.require_app()
    workspace = str(context.workspace())
    product_dir = os.path.join(workspace, product)

    try:
        reader = PyprojectReader.for_product(product_dir)
        env = os.getenv("SPLENT_ENV")
        features_raw = reader.features_for_env(env)
    except FileNotFoundError:
        click.secho("  pyproject.toml not found.", fg="red")
        raise SystemExit(1)

    uvl = _uvl_path(product_dir, workspace)
    if not uvl or not os.path.isfile(uvl):
        click.secho("  No UVL file found, cannot compute impact.", fg="red")
        raise SystemExit(1)

    # Normalize input: accept "auth" or "splent_feature_auth"
    target = feature_ref
    if target.startswith("splent_feature_"):
        target = target[len("splent_feature_") :]
    pkg_target = get_normalize_feature_name_in_splent_format(target)

    # Build declared feature set
    declared_pkgs = set()
    for entry in features_raw:
        _, name, _ = _parse_entry(entry)
        declared_pkgs.add(name)

    if pkg_target not in declared_pkgs:
        click.secho(f"  '{feature_ref}' is not declared in this product.", fg="red")
        raise SystemExit(1)

    # Build dependency graphs
    requires_map = _build_requires_map(
        uvl, load_order_facts(product_dir, features_raw).get("requires")
    )
    reverse_map = _build_reverse_map(requires_map)

    # Direct dependencies (what I need)
    direct_deps = requires_map.get(pkg_target, [])

    # Full dependency closure (transitive: what I need, and what they need, etc.)
    all_deps = _closure(pkg_target, requires_map, declared_pkgs)

    # Direct dependents (who needs me)
    direct_dependents = reverse_map.get(pkg_target, [])

    # Full reverse closure (transitive: who breaks if I'm removed)
    all_affected = _closure(pkg_target, reverse_map, declared_pkgs)

    # ── Output ────────────────────────────────────────────────────────

    click.echo()
    click.secho(f"  feature:impact · {target}", bold=True)
    click.echo(click.style(f"  Product: {product}", fg="bright_black"))
    click.echo(click.style(f"  UVL:     {os.path.basename(uvl)}", fg="bright_black"))

    # Section 1: What I depend on
    click.echo()
    click.secho("  Depends on", bold=True)

    if not all_deps:
        click.echo(click.style("    (none), this feature is independent", fg="green"))
    else:
        direct_set = set(direct_deps)
        for dep in all_deps:
            marker = "direct" if dep in direct_set else "transitive"
            icon = "→" if marker == "direct" else "  →"
            color = "cyan" if marker == "direct" else "bright_black"
            click.echo(
                f"    {icon} {click.style(short_name(dep), fg=color)}  ({marker})"
            )

    # Section 2: Who depends on me + impact
    click.echo()
    click.secho("  Depended on by", bold=True)

    if not all_affected:
        click.echo(click.style("    (none), safe to remove", fg="green"))
    else:
        direct_set = set(direct_dependents)
        for dep in all_affected:
            marker = "direct" if dep in direct_set else "transitive"
            icon = "←" if marker == "direct" else "  ←"
            color = "red" if marker == "direct" else "yellow"
            click.echo(
                f"    {icon} {click.style(short_name(dep), fg=color)}  ({marker})"
            )

    # Section 3: Summary
    click.echo()
    if all_affected:
        click.secho(
            f"  Removing {target} would break {len(all_affected)} feature(s).",
            fg="red",
            bold=True,
        )
    else:
        click.secho(
            f"  Removing {target} has no impact on other features.",
            fg="green",
            bold=True,
        )
    click.echo()


cli_command = feature_impact
