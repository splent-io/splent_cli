import urllib.request
import urllib.error
import json
import click

from splent_cli.utils import forge
from splent_cli.utils.redact import mask_value


def _check_forge():
    # The forge checked is whatever the workspace is configured against:
    # git.splent.io by default, another Forgejo, Gitea or github.com when
    # SPLENT_FORGE_HOST says so.
    forge_host = forge.host()
    token_var = forge.token_env_name()
    user_var = forge.user_env_name()

    click.echo(click.style(f"\n{forge_host} Credentials Check\n", fg="cyan", bold=True))

    user = (forge.user() or "").strip()
    # Resolved through forge so a self-hosted forge reads SPLENT_FORGE_TOKEN
    # while GitHub keeps reading GITHUB_TOKEN, as it always has.
    token = (forge.token() or "").strip()

    # --- presence checks ---
    if not user:
        click.echo(click.style("[✖] ", fg="red") + f"{user_var} not set in .env")
        click.secho(
            "   Run 'splent tokens:setup' for setup instructions.", fg="bright_black"
        )
        raise SystemExit(1)
    click.echo(click.style("[✔] ", fg="green") + f"{user_var} = {user}")

    if not token:
        click.echo(click.style("[✖] ", fg="red") + f"{token_var} not set in .env")
        click.secho(
            "   Run 'splent tokens:setup' for setup instructions.", fg="bright_black"
        )
        raise SystemExit(1)

    click.echo(click.style("[✔] ", fg="green") + f"{token_var} = {mask_value(token)}")

    # --- API call ---
    # Vendor media types are GitHub's own; a Gitea-compatible forge does not
    # know them and answers plain JSON, so they are only sent to GitHub.
    headers = {
        "Accept": "application/json",
        "User-Agent": "splent-cli",
    }
    if forge.is_github():
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"

    click.echo(f"\nContacting the {forge_host} API...")
    api_url = f"{forge.api_base()}/user"
    req = urllib.request.Request(api_url, headers=headers)
    # Unredirected: urllib copies ordinary headers into a redirected request
    # whatever its host, and the token must only ever reach the forge.
    req.add_unredirected_header("Authorization", f"token {token}")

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
    except (json.JSONDecodeError, UnicodeDecodeError):
        # A login page, a proxy's error page: SPLENT_FORGE_HOST (or
        # SPLENT_FORGE_API) most likely points at something that is not a forge.
        _unusable_answer(api_url, "the answer is not a JSON document")
    except (TimeoutError, OSError) as e:
        _unusable_answer(api_url, f"network error: {e or type(e).__name__}")

    if not isinstance(data, dict):
        _unusable_answer(api_url, "the answer is not a user record")

    # --- validate identity ---
    api_login = data.get("login") or ""
    if api_login.lower() != user.lower():
        click.echo(
            click.style("[⚠] ", fg="yellow")
            + f"Token belongs to '{api_login}', but {user_var} is '{user}'"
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


def _unusable_answer(api_url: str, reason: str):
    click.echo(
        click.style("[✖] ", fg="red") + f"No usable answer from {api_url}, {reason}"
    )
    click.secho(
        "   Check SPLENT_FORGE_HOST (and SPLENT_FORGE_API if set) in .env.",
        fg="bright_black",
    )
    raise SystemExit(1)


@click.command(
    "check:forge",
    short_help="Verify the git forge credentials (SPLENT_FORGE_USER / token).",
)
def check_forge():
    """Check that the forge user and token in .env work against the forge's
    API (git.splent.io unless SPLENT_FORGE_HOST says otherwise)."""
    _check_forge()


# The name it had while the features lived on github.com. Kept so scripts and
# older docs keep working, but out of the help listing.
@click.command("check:github", hidden=True)
def check_github():
    """Alias of check:forge."""
    _check_forge()


cli_commands = [check_forge, check_github]
