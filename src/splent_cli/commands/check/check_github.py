import click

from splent_cli.services import remote
from splent_cli.utils.redact import mask_value

_SETUP = "   Run 'splent tokens:setup' for setup instructions."


def _ok(text: str) -> None:
    click.echo(click.style("[✔] ", fg="green") + text)


def _fail(text: str, hint: str = "") -> None:
    click.echo(click.style("[✖] ", fg="red") + text)
    if hint:
        click.secho(hint, fg="bright_black")


def _warn(text: str, hint: str = "") -> None:
    click.echo(click.style("[⚠] ", fg="yellow") + text)
    if hint:
        click.secho(hint, fg="bright_black")


def _check_account(acct: remote.Account) -> bool:
    """Check the user and token of one host. ``False`` when they do not work."""
    click.echo(click.style(f"\n{acct.host} Credentials Check\n", fg="cyan", bold=True))

    user = (acct.user or "").strip()
    token = (acct.token or "").strip()

    # The default host is where features are published, so it needs both.
    # Any other host only reads, and reading works anonymously on a public one.
    if not acct.is_default and not token:
        _warn(
            f"{acct.token_var} not set, {acct.host} is read anonymously",
            f"   Set it to read private repositories on {acct.name}.",
        )
        return True

    if not user:
        if acct.is_default:
            _fail(f"{acct.user_var} not set in .env", _SETUP)
            return False
        _warn(f"{acct.user_var} not set in .env")
    else:
        _ok(f"{acct.user_var} = {user}")

    if not token:
        _fail(f"{acct.token_var} not set in .env", _SETUP)
        return False
    _ok(f"{acct.token_var} = {mask_value(token)}")

    click.echo(f"\nContacting {acct.name}...")
    try:
        data = acct.whoami()
    except remote.RemoteError as e:
        if e.status == 401:
            _fail(
                "Token invalid or expired (401 Unauthorized)",
                "   Run 'splent tokens:setup' for instructions on obtaining a valid token.",
            )
        elif e.status == 403 and not e.rate_limited:
            _fail(
                "Token lacks required permissions (403 Forbidden)",
                f"   Run 'splent tokens:setup', the token needs the "
                f"'{acct.write_scope}' scope.",
            )
        elif e.status is None:
            _unusable_answer(acct, e.message[:1].lower() + e.message[1:])
        else:
            _unusable_answer(acct, f"HTTP {e.status}")
        return False
    except (ValueError, UnicodeDecodeError):
        # A login page or a proxy's error page, not the host's API.
        _unusable_answer(acct, "the answer is not a JSON document")
        return False
    except OSError as e:
        _unusable_answer(acct, f"network error: {e or type(e).__name__}")
        return False

    if not isinstance(data, dict):
        _unusable_answer(acct, "the answer is not a user record")
        return False

    login = data.get("login") or data.get("username") or ""
    if user and login.lower() != user.lower():
        _warn(f"Token belongs to '{login}', but {acct.user_var} is '{user}'")
    else:
        _ok(f"Authenticated as {login}")

    name = data.get("name") or data.get("full_name") or "-"
    _ok(f"Name: {name}")

    # Only some hosts report a plan or a rate limit. An absence is not a fault.
    plan = data.get("plan")
    plan = plan.get("name") if isinstance(plan, dict) else None
    if plan:
        _ok(f"Plan: {plan}")
    try:
        limits = acct.rate_limit()
    except (remote.RemoteError, ValueError, OSError):
        limits = None
    if limits and limits.get("limit") is not None:
        _ok(f"Rate limit: {limits.get('remaining')}/{limits.get('limit')} remaining")

    click.secho(
        f"   Publishing releases needs the '{acct.write_scope}' scope.",
        fg="bright_black",
    )
    click.echo()
    click.secho(f"Credentials for {acct.host} OK.", fg="green")
    return True


def _unusable_answer(acct: remote.Account, reason: str) -> None:
    _fail(
        f"No usable answer from {acct.api}, {reason}",
        "   Check SPLENT_FORGE_HOST (and SPLENT_FORGE_API if set) in .env.",
    )


def _check_all() -> None:
    results = [_check_account(acct) for acct in remote.accounts()]
    if not all(results):
        raise SystemExit(1)


@click.command(
    "check:forge",
    short_help="Verify the credentials of every host the features live on.",
)
def check_forge():
    """Check that the user and token of each host work against its API.

    The default host (git.splent.io unless SPLENT_FORGE_HOST says otherwise)
    needs both. Any other host the product uses is checked when it has a token.
    """
    _check_all()


# The name it had before features moved off a single vendor. Kept so scripts
# and older docs keep working, but out of the help listing.
@click.command("check:github", hidden=True)
def check_forge_alias():
    """Alias of check:forge."""
    _check_all()


cli_commands = [check_forge, check_forge_alias]
