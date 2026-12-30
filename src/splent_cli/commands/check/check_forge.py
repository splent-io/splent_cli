import click

from splent_cli.services import remote
from splent_cli.utils.redact import mask_value
from splent_cli.utils.check_tally import Tally

_SETUP = "   Run 'splent env:tokens' for setup instructions."


# Only printed: nothing reads its counts.
_tally = Tally(indent="")


def _check_account(acct: remote.Account) -> bool:
    """Check the user and token of one host. ``False`` when they do not work."""
    click.echo(click.style(f"\n{acct.host} Credentials Check\n", fg="cyan", bold=True))

    user = (acct.user or "").strip()
    token = (acct.token or "").strip()

    # The default host is where features are published, so it needs both.
    # Any other host only reads, and reading works anonymously on a public one.
    if not acct.is_default and not token:
        _tally.warn(
            f"{acct.token_var} not set, {acct.host} is read anonymously",
            f"   Set it to read private repositories on {acct.name}.",
        )
        return True

    if not user:
        if acct.is_default:
            _tally.fail(f"{acct.user_var} not set in .env", _SETUP)
            return False
        _tally.warn(f"{acct.user_var} not set in .env")
    else:
        _tally.ok(f"{acct.user_var} = {user}")

    if not token:
        _tally.fail(f"{acct.token_var} not set in .env", _SETUP)
        return False
    _tally.ok(f"{acct.token_var} = {mask_value(token)}")

    click.echo(f"\nContacting {acct.name}...")
    try:
        data = acct.whoami()
    except remote.RemoteError as e:
        if e.status == 401:
            _tally.fail(
                "Token invalid or expired (401 Unauthorized)",
                "   Run 'splent env:tokens' for instructions on obtaining a valid token.",
            )
        elif e.status == 403 and not e.rate_limited:
            _tally.fail(
                "Token lacks required permissions (403 Forbidden)",
                f"   Run 'splent env:tokens', the token needs the "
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
        _tally.warn(f"Token belongs to '{login}', but {acct.user_var} is '{user}'")
    else:
        _tally.ok(f"Authenticated as {login}")

    name = data.get("name") or data.get("full_name") or "-"
    _tally.ok(f"Name: {name}")

    # Only some hosts report a plan or a rate limit. An absence is not a fault.
    plan = data.get("plan")
    plan = plan.get("name") if isinstance(plan, dict) else None
    if plan:
        _tally.ok(f"Plan: {plan}")
    try:
        limits = acct.rate_limit()
    except (remote.RemoteError, ValueError, OSError):
        limits = None
    if limits and limits.get("limit") is not None:
        _tally.ok(
            f"Rate limit: {limits.get('remaining')}/{limits.get('limit')} remaining"
        )

    click.secho(
        f"   Publishing releases needs the '{acct.write_scope}' scope.",
        fg="bright_black",
    )
    click.echo()
    click.secho(f"Credentials for {acct.host} OK.", fg="green")
    return True


def _unusable_answer(acct: remote.Account, reason: str) -> None:
    _tally.fail(
        f"No usable answer from {acct.api}, {reason}",
        "   Check the name of the host, and its details in [tool.splent.forges].",
    )


def _check_all() -> None:
    chosen = remote.chosen_by_variable()
    if chosen:
        _tally.warn(
            f"SPLENT_FORGE_HOST makes {chosen} the host of everything that does "
            "not say its own",
            "   It will stop being read. Take it out of .env, the marketplace "
            "says where each feature lives.",
        )
    results = [_check_account(acct) for acct in remote.accounts()]
    if not all(results):
        raise SystemExit(1)


@click.command(
    "check:forge",
    short_help="Verify the credentials of every host the features live on.",
)
def check_forge():
    """Check that the user and token of each host work against its API.

    The default host, git.splent.io, needs both. Any other host the product uses is checked when it has a token.
    """
    _check_all()


cli_command = check_forge
