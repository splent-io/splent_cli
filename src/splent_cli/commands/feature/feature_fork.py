import os
import time
import click
from splent_cli.commands.feature.feature_clone import feature_clone
from splent_cli.utils.cache_utils import make_feature_writable
from splent_cli.services import context, remote
from splent_cli.utils.feature_utils import normalize_namespace, split_ref, with_host


def _debug(error: Exception) -> None:
    if os.getenv("SPLENT_DEBUG"):
        click.secho(f"   {error!r}"[:300], fg="bright_black")


@click.command(
    "feature:fork",
    short_help="Fork a feature on the forge and clone it locally",
)
@click.argument("feature_name", required=True)
@click.option(
    "--version", "-v", default="v1.0.0", help="Feature version (default: v1.0.0)"
)
def feature_fork(feature_name, version):
    """Fork [<host>/][<namespace>/]<feature> into your account and clone the fork.

    \b
    Without a namespace the feature comes from SPLENT_DEFAULT_ORG (splent-io).
    """
    try:
        local = split_ref(feature_name, note=True)[1].partition("@")[0]
    except remote.BadReference as exc:
        click.secho(f"✖ {exc}", fg="red")
        raise SystemExit(1)
    if "/" in local:
        upstream_owner, feature_name = local.split("/", 1)
    else:
        upstream_owner = os.getenv("SPLENT_DEFAULT_ORG", "splent-io")

    upstream = remote.lookup(upstream_owner, feature_name)
    account = upstream.account
    forge_user = account.user

    if not account.token or not forge_user:
        click.secho(
            f"✖ Error: {account.token_var} and {account.user_var} must be set",
            fg="red",
        )
        raise SystemExit(1)

    click.secho(
        f"🔁 Forking {upstream.path} into {forge_user} on {account.name}...",
        fg="cyan",
    )
    try:
        fork = upstream.fork()
    except remote.RemoteError as e:
        if e.status is None and not e.rate_limited:
            click.secho(f"❌ Could not reach {account.name}: {e}", fg="red")
        elif e.rate_limited or e.status in (403, 429):
            click.secho(
                f"⚠ {account.name} API rate limit or access denied. "
                f"{account.scope_hint()}",
                fg="yellow",
            )
        else:
            click.secho(f"❌ Fork failed (HTTP {e.status}).", fg="red")
        _debug(e)
        raise SystemExit(2)

    click.secho(f"🌐 Fork created: {fork.web_url}", fg="green")

    # The host may take a moment to fill the new repository.
    for _ in range(5):
        try:
            ready = fork.exists()
        except remote.RemoteError as e:
            click.secho(
                f"⌛ Waiting for {account.name} to process fork... ({e.message})",
                fg="yellow",
            )
            time.sleep(3)
            continue
        if ready:
            click.secho("✅ Fork is ready.", fg="green")
            break
        click.secho(f"⌛ Waiting for {account.name} to process fork...", fg="yellow")
        time.sleep(3)
    else:
        click.secho("⚠ Fork may still be processing.", fg="yellow")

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
    forked_path = os.path.join(
        workspace, ".splent_cache", "features", ns_safe, f"{feature_name}@{version}"
    )
    if os.path.exists(forked_path):
        make_feature_writable(forked_path)
        click.secho("🔓 Fork unlocked for editing.", fg="green")
