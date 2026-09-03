import os
import urllib.request
import urllib.error
import json
import click

from splent_cli.utils import forge


@click.command(
    "check:github",
    short_help="Verify forge credentials from .env (GITHUB_USER / forge token)",
)
def check_github():
    # The command keeps its name, but the forge it checks is whatever the
    # workspace is configured against: github.com by default, a self-hosted
    # Forgejo when SPLENT_FORGE_HOST says so.
    forge_host = forge.host()
    token_var = forge.token_env_name()

    click.echo(click.style(f"\n{forge_host} Credentials Check\n", fg="cyan", bold=True))

    user = os.getenv("GITHUB_USER", "").strip()
    # Resolved through forge so a self-hosted forge reads SPLENT_FORGE_TOKEN
    # while GitHub keeps reading GITHUB_TOKEN, as it always has.
    token = (forge.token() or "").strip()

    # --- presence checks ---
    if not user:
        click.echo(click.style("[✖] ", fg="red") + "GITHUB_USER not set in .env")
        click.secho(
            "   Run 'splent tokens:setup' for setup instructions.", fg="bright_black"
        )
        raise SystemExit(1)
    click.echo(click.style("[✔] ", fg="green") + f"GITHUB_USER = {user}")

    if not token:
        click.echo(click.style("[✖] ", fg="red") + f"{token_var} not set in .env")
        click.secho(
            "   Run 'splent tokens:setup' for setup instructions.", fg="bright_black"
        )
        raise SystemExit(1)

    masked = token[:4] + "*" * (len(token) - 8) + token[-4:]
    click.echo(click.style("[✔] ", fg="green") + f"{token_var} = {masked}")

    # --- API call ---
    # Vendor media types are GitHub's own; a Gitea-compatible forge does not
    # know them and answers plain JSON, so they are only sent to GitHub.
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/json",
        "User-Agent": "splent-cli",
    }
    if forge.is_github():
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"

    click.echo(f"\nContacting the {forge_host} API...")
    req = urllib.request.Request(f"{forge.api_base()}/user", headers=headers)

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            rate_remaining = resp.headers.get("X-RateLimit-Remaining", "?")
            rate_limit = resp.headers.get("X-RateLimit-Limit", "?")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            click.echo(
                click.style("[✖] ", fg="red")
                + "Token invalid or expired (401 Unauthorized)"
            )
            click.secho(
                "   Run 'splent tokens:setup' for instructions on obtaining a valid token.",
                fg="bright_black",
            )
        elif e.code == 403:
            click.echo(
                click.style("[✖] ", fg="red")
                + "Token lacks required permissions (403 Forbidden)"
            )
            scope = "repo" if forge.is_github() else "write:repository"
            click.secho(
                f"   Run 'splent tokens:setup', the token needs the '{scope}' scope.",
                fg="bright_black",
            )
        else:
            click.echo(
                click.style("[✖] ", fg="red") + f"{forge_host} API error: HTTP {e.code}"
            )
        raise SystemExit(1)
    except urllib.error.URLError as e:
        click.echo(click.style("[✖] ", fg="red") + f"Network error: {e.reason}")
        raise SystemExit(1)

    # --- validate identity ---
    api_login = data.get("login", "")
    if api_login.lower() != user.lower():
        click.echo(
            click.style("[⚠] ", fg="yellow")
            + f"Token belongs to '{api_login}', but GITHUB_USER is '{user}'"
        )
    else:
        click.echo(click.style("[✔] ", fg="green") + f"Authenticated as {api_login}")

    # GitHub calls the display name "name"; a Gitea-compatible forge calls it
    # "full_name", so without the fallback every Forgejo check reported "-".
    name = data.get("name") or data.get("full_name") or "-"
    click.echo(click.style("[✔] ", fg="green") + f"Name: {name}")

    # The plan and the rate limit headers are GitHub's alone. A Gitea-compatible
    # forge answers /user without either, and printing "-" and "?/? remaining"
    # would read as a fault rather than as an absence.
    if forge.is_github():
        plan = (data.get("plan") or {}).get("name", "-")
        click.echo(click.style("[✔] ", fg="green") + f"Plan: {plan}")
        click.echo(
            click.style("[✔] ", fg="green")
            + f"Rate limit: {rate_remaining}/{rate_limit} remaining"
        )

    click.echo()
    click.secho(f"Credentials for {forge_host} OK.", fg="green")


cli_command = check_github
