"""
marketplace:index, Build the marketplace index from the real sources.

The index is a regenerable cache: every entry derives from a feature's
[tool.splent.contract] (read at its latest released tag on the forge, or from
the workspace in --local mode) plus the SPL lines the marketplace publishes
(or the models the workspace knows, in --local mode). Publishing a feature
is `splent feature:release`, which also lists a third-party feature in the
marketplace when the developer is logged in, and publishing an SPL is
`splent spl:publish`. This command just picks them up. Nothing is kept in sync by hand: when in
doubt, rebuild.
"""

import json
import os
from pathlib import Path

import click

from splent_cli.services import context, marketplace, marketplace_api, registry, remote
from splent_cli.services.marketplace_url import InvalidRegistryURL, resolve_registry
from splent_cli.utils.io_utils import load_toml


def _sources_from_registry_file(
    path: str,
) -> tuple[list[str], list[str], list[str]]:
    """Read orgs, repos and products from the [registry] table of a registry.toml.

    Organisations named here are read in full. Third-party features need not
    be named: a release lists them in the marketplace, and the index reads
    those listings on its own.
    """
    data = load_toml(path, what="registry file")
    reg = data.get("registry", {})
    orgs = [o for o in reg.get("orgs", []) if isinstance(o, str)]
    repos = [r for r in reg.get("repos", []) if isinstance(r, str) and "/" in r]
    products = [p for p in reg.get("products", []) if isinstance(p, str) and "/" in p]
    return orgs, repos, products


def _written(target: Path, key: str) -> list[dict]:
    """What the index about to be replaced has under *key*, or none."""
    try:
        entries = json.loads(target.read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError):
        return []
    return [e for e in entries or [] if isinstance(e, dict)]


@click.command(
    "marketplace:index",
    short_help="Build the marketplace index from feature contracts and the SPL models.",
)
@click.option(
    "--org",
    "orgs",
    multiple=True,
    help="Organisation to index, as acme or host/acme (repeatable). "
    "Default: splent-io.",
)
@click.option(
    "--repo",
    "repos",
    multiple=True,
    help="Extra feature to index, as org/repo or host/org/repo (repeatable, "
    "for third-party features).",
)
@click.option(
    "--product",
    "product_repos",
    multiple=True,
    help="Product outside the organisations, as org/repo or host/org/repo "
    "(repeatable).",
)
@click.option(
    "--registry",
    "registry_file",
    default=None,
    help="registry.toml listing the orgs, repos and products to index (curated source list).",
)
@click.option(
    "--local",
    is_flag=True,
    help="Index the editable features and SPL models in the workspace instead of "
    "the forge and the marketplace. SPL models missing from disk are downloaded by "
    "DOI when possible and skipped with a warning otherwise.",
)
@click.option(
    "--output",
    "output",
    default=None,
    help="Write the index to this path (default: .splent_cache/marketplace/index.json).",
)
@click.option(
    "--no-pypi",
    is_flag=True,
    help="Skip the PyPI publication check (faster, fewer network calls).",
)
def marketplace_index(
    orgs, repos, product_repos, registry_file, local, output, no_pypi
):
    """
    Build index.json for the SPLENT marketplace.

    \b
    The index is derived from:
      - [tool.splent.contract] of each feature at its latest released tag
        (or the workspace pyprojects with --local), for the organisations,
        the extra repos and the features listed in the marketplace
      - every SPL line the marketplace publishes, at the DOI it publishes
        (or every SPL model the workspace knows, with --local): UVL
        structure and constraints, and its releases, which are the tags of its
        repository that have a splent.line.toml
      - [tool.splent] of each product of the organisations at its latest
        release: its line and its features, with the README of its repository
      - computed relations: used_by (reverse deps) and provides collisions

    \b
    Examples:
      splent marketplace:index                     # index splent-io from the forge
      splent marketplace:index --local             # index the workspace
      splent marketplace:index --org my-org --repo other-org/splent_feature_x
      splent marketplace:index --org github.com/acme --repo gitlab.com/b/splent_feature_y
      splent marketplace:index --registry registry.toml --output ./index.json
    """
    workspace = str(context.workspace())

    org_list = list(orgs)
    repo_list = list(repos)
    product_list = list(product_repos)
    if registry_file:
        reg_orgs, reg_repos, reg_products = _sources_from_registry_file(registry_file)
        org_list.extend(o for o in reg_orgs if o not in org_list)
        repo_list.extend(r for r in reg_repos if r not in repo_list)
        product_list.extend(p for p in reg_products if p not in product_list)

    click.echo()
    click.echo(click.style("  marketplace:index", bold=True))
    click.echo(click.style(f"  {'─' * 60}", fg="bright_black"))

    problems: list[str] = []
    listed: list[str] = []
    products: list[dict] = []
    marketplace_url = None
    target = Path(output) if output else marketplace.index_cache_path(workspace)

    if local:
        click.echo("  source   workspace (editable features)")
        features = marketplace.build_workspace_features(workspace)
    else:
        try:
            marketplace_url = resolve_registry(None).url
            listed = marketplace_api.MarketplaceClient(
                marketplace_url
            ).list_feature_repositories()
        except (InvalidRegistryURL, marketplace_api.MarketplaceError) as e:
            # The listings are part of the catalog: an index without them
            # must never overwrite a good one.
            click.secho(f"  Could not read the listed features. {e}", fg="red")
            click.secho("  Index NOT written.", fg="red")
            raise SystemExit(1)
        if not org_list:
            org_list = [os.getenv("SPLENT_DEFAULT_ORG", "splent-io")]
        located = []
        for org in org_list:
            ns = remote.namespace(org)
            located.append(f"{ns.host}/{ns.name}")
        click.echo(f"  source   {', '.join(located)}")
        if repo_list:
            click.echo(f"  extra    {', '.join(repo_list)}")
        click.echo(f"  listed   {len(listed)} in {marketplace_url}")

        def _progress(msg: str):
            click.echo(click.style(f"  index    {msg}", dim=True))

        try:
            features, problems = marketplace.build_remote_features(
                org_list,
                repo_list,
                listed_repos=listed,
                check_pypi=not no_pypi,
                progress=_progress,
            )
            products, product_problems = marketplace.build_remote_products(
                org_list,
                product_list,
                previous=_written(target, "products"),
                progress=_progress,
            )
            problems.extend(product_problems)
        except remote.BadReference as e:
            click.secho(f"  {e}", fg="red")
            click.secho("  Index NOT written.", fg="red")
            raise SystemExit(1)
        except registry.RegistryError as e:
            # Abort BEFORE writing anything: a partial build must never
            # overwrite a good index. A forge error already says which host
            # failed and which variable would fix it; PyPI errors land here too.
            if e.rate_limited:
                click.secho("  API rate limit exceeded.", fg="red")
            elif e.status == 403:
                click.secho("  API access forbidden (HTTP 403).", fg="red")
            click.secho(f"  {e}", fg="red")
            click.secho("  Index NOT written.", fg="red")
            raise SystemExit(1)
        except marketplace.IndexSourceMissing as e:
            # Same rule: an index without a whole org is a truncated catalog
            # and must never replace a good one. A typo fails here loudly.
            click.secho(f"  {e}.", fg="red")
            click.secho(
                "  Check the org name and that your token for its host can see it.",
                fg="yellow",
            )
            click.secho("  Index NOT written.", fg="red")
            raise SystemExit(1)

    if local:
        spls = marketplace.build_spls(workspace, features)
    else:
        try:
            click.echo(f"  spls     marketplace: {marketplace_url}")
            lines = marketplace_api.MarketplaceClient(marketplace_url).list_spls()
        except marketplace_api.MarketplaceError as e:
            # Same rule as the features: an index without the product lines
            # must never overwrite a good one.
            click.secho(f"  ❌ Could not read the SPL lines. {e}", fg="red")
            click.secho("  Index NOT written.", fg="red")
            raise SystemExit(1)
        spls = marketplace.build_published_spls(workspace, lines, features)
        problems.extend(marketplace.add_releases(spls, _written(target, "spls")))

    index = marketplace.assemble_index(
        features,
        spls,
        sources={
            "orgs": org_list if not local else [],
            "repos": repo_list if not local else [],
            "products": product_list if not local else [],
            "listed": listed,
            "workspace": local,
            "marketplace": marketplace_url,
        },
        products=products,
    )

    marketplace.save_index(index, target)

    click.echo()
    click.echo(f"  features   {len(index['features'])}")
    click.echo(f"  spls       {len(index['spls'])}")
    click.echo(f"  products   {len(index['products'])}")
    if index["collisions"]:
        click.secho(
            f"  collisions {len(index['collisions'])} "
            "(features providing the same route/service/model)",
            fg="yellow",
        )
        for c in index["collisions"]:
            click.echo(
                click.style(
                    f"    {c['kind']}: {c['item']} ← {', '.join(c['features'])}",
                    fg="yellow",
                )
            )
    if problems:
        click.echo()
        click.secho(
            f"  ⚠  {len(problems)} source(s) could not be indexed:", fg="yellow"
        )
        for p in problems:
            click.echo(click.style(f"    - {p}", fg="yellow"))

    click.echo()
    click.secho(f"  ✅ Index written to {target}", fg="green")
    click.echo()


cli_command = marketplace_index
