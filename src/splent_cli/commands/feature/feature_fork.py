import os
import time
import click
import requests
from splent_cli.commands.feature.feature_clone import feature_clone
from splent_cli.utils.cache_utils import make_feature_writable
from splent_cli.services import context
from splent_cli.utils import forge
from splent_cli.utils.feature_utils import normalize_namespace


def _forge_label() -> str:
    """How to name the forge in a message: the brand on GitHub, the host elsewhere."""
    return "GitHub" if forge.is_github() else forge.host()


@click.command(
    "feature:fork",
    short_help="Fork a feature on the forge and clone it locally",
)
@click.argument("feature_name", required=True)
@click.option(
    "--version", "-v", default="v1.0.0", help="Feature version (default: v1.0.0)"
)
def feature_fork(feature_name, version):
    token = forge.token()
    github_user = forge.user()

    if not token or not github_user:
        click.secho(
            f"✖ Error: {forge.token_env_name()} and {forge.user_env_name()} must be set",
            fg="red",
        )
        raise SystemExit(1)

    upstream_owner = os.getenv("SPLENT_DEFAULT_ORG", "splent-io")
    api_url = f"{forge.api_base()}/repos/{upstream_owner}/{feature_name}/forks"
    headers = {
        "Authorization": f"token {token}",
        "Accept": (
            "application/vnd.github+json" if forge.is_github() else "application/json"
        ),
    }

    # `default_branch_only` is a GitHub-only key. Gitea-compatible forges reject
    # nothing but understand nothing either, so they get an empty body.
    payload = {"default_branch_only": False} if forge.is_github() else {}

    click.secho(
        f"🔁 Forking {upstream_owner}/{feature_name} into {github_user}...", fg="cyan"
    )
    try:
        resp = requests.post(
            api_url,
            headers=headers,
            json=payload,
            timeout=30,
        )
    except requests.RequestException as e:
        click.secho(f"❌ Could not reach {_forge_label()}: {e}", fg="red")
        raise SystemExit(2)

    if resp.status_code in (403, 429):
        click.secho(
            f"⚠ {_forge_label()} API rate limit or access denied. "
            f"Set {forge.token_env_name()} to a token with repo scope and try again.",
            fg="yellow",
        )
        if os.getenv("SPLENT_DEBUG"):
            click.secho(f"   {resp.text[:300]}", fg="bright_black")
        raise SystemExit(2)
    if resp.status_code not in (201, 202):
        click.secho(f"❌ Fork failed (HTTP {resp.status_code}).", fg="red")
        if os.getenv("SPLENT_DEBUG"):
            click.secho(f"   {resp.text[:300]}", fg="bright_black")
        raise SystemExit(2)

    try:
        fork_html_url = resp.json().get("html_url")
    except ValueError:
        fork_html_url = None
    if not fork_html_url:
        click.secho(
            "❌ Fork response did not contain the expected repository URL.", fg="red"
        )
        if os.getenv("SPLENT_DEBUG"):
            click.secho(f"   {resp.text[:300]}", fg="bright_black")
        raise SystemExit(2)
    click.secho(f"🌐 Fork created: {fork_html_url}", fg="green")

    # Esperar a que la forja lo procese
    for i in range(5):
        try:
            r = requests.get(
                f"{forge.api_base()}/repos/{github_user}/{feature_name}",
                headers=headers,
                timeout=30,
            )
        except requests.RequestException as e:
            click.secho(
                f"⌛ Waiting for {_forge_label()} to process fork... ({e})", fg="yellow"
            )
            time.sleep(3)
            continue
        if r.status_code == 200:
            click.secho("✅ Fork is ready.", fg="green")
            break
        click.secho(f"⌛ Waiting for {_forge_label()} to process fork...", fg="yellow")
        time.sleep(3)
    else:
        click.secho("⚠ Fork may still be processing.", fg="yellow")

    # Llamar a clone automáticamente
    click.secho("\n🚀 Cloning fork into local namespace...\n", fg="cyan")
    ctx = click.get_current_context()
    ctx.invoke(feature_clone, full_name=f"{github_user}/{feature_name}@{version}")

    # Forked features are meant to be edited — unlock the cached copy
    ns_safe = normalize_namespace(github_user)
    workspace = str(context.workspace())
    forked_path = os.path.join(
        workspace, ".splent_cache", "features", ns_safe, f"{feature_name}@{version}"
    )
    if os.path.exists(forked_path):
        make_feature_writable(forked_path)
        click.secho("🔓 Fork unlocked for editing.", fg="green")
