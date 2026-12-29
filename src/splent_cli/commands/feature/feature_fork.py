import os

import click
from splent_cli.commands.feature.feature_clone import feature_clone
from splent_cli.utils.cache_utils import make_feature_writable
from splent_cli.services import context, forking, remote
from splent_cli.utils.feature_utils import normalize_namespace, split_ref, with_host
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import unpinned


@click.command(
    "feature:fork",
    short_help="Fork a feature on the forge and clone it locally",
)
@click.argument("feature_name", required=True)
@click.option(
    "--version", "-v", default="v1.0.0", help="Feature version (default: v1.0.0)"
)
@click.option(
    "--org",
    default=None,
    help="Organization of yours that receives the fork (default: your account).",
)
def feature_fork(feature_name, version, org):
    """Fork [<host>/][<namespace>/]<feature> into your account and clone the fork.

    \b
    Without a namespace the feature comes from SPLENT_DEFAULT_ORG (splent-io).
    """
    try:
        local = unpinned(split_ref(feature_name, note=True)[1])
    except remote.BadReference as exc:
        click.secho(f"✖ {exc}", fg="red")
        raise SystemExit(1)
    if "/" in local:
        upstream_owner, feature_name = local.split("/", 1)
    else:
        upstream_owner = os.getenv("SPLENT_DEFAULT_ORG", "splent-io")

    fork = forking.fork(remote.lookup(upstream_owner, feature_name), org)

    click.secho("\n🚀 Cloning fork into local namespace...\n", fg="cyan")
    host = None if fork.account.is_default else fork.host
    ctx = click.get_current_context()
    ctx.invoke(
        feature_clone,
        full_name=with_host(host, f"{fork.namespace}/{feature_name}@{version}"),
    )

    # Forked features are meant to be edited, so unlock the cached copy.
    ns_safe = normalize_namespace(fork.namespace)
    workspace = str(context.workspace())
    forked_path = str(features_cache(workspace, ns_safe, f"{feature_name}@{version}"))
    if os.path.exists(forked_path):
        make_feature_writable(forked_path)
        click.secho("🔓 Fork unlocked for editing.", fg="green")
