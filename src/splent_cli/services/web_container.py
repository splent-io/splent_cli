"""Running a command inside the product's web container.

The product's app imports every feature, and therefore every third-party
package the features declare. Those are installed in the product's image,
never in the CLI's, which every product on the machine shares. A command
that builds the app in the CLI container died on the first such import
(identities needs authlib), so db:upgrade, db:seed and the features' own
commands only worked for products whose features needed nothing beyond the
framework. The web container is where the app already runs, with all of it.
"""

import os
import shlex
import sys

from splent_cli.services import context
from splent_cli.utils.proc import run


def is_product_container() -> bool:
    """Whether this process already runs inside the product's web container.

    SPLENT_CONTAINER is the explicit answer when set (the CLI container says
    "cli", product images say "product"); /.dockerenv covers containers older
    than the variable.
    """
    container = os.getenv("SPLENT_CONTAINER")
    if container:
        return container != "cli"
    return os.path.exists("/.dockerenv")


def name(product: str, env: str = "dev") -> str:
    """The product's web container: ``<product>_web`` in development, and
    ``<product>_web_deploy`` in production, as the prod compose names it."""
    from splent_cli.services import context

    docker = context.docker_name(product) or product
    return f"{docker}_web_deploy" if env == "prod" else f"{docker}_web"


def app_env(product: str) -> list[str]:
    """``docker exec`` flags that hand the product to a command in a container:
    its name in SPLENT_APP, which the framework imports, and its folder in
    SPLENT_APP_DIR, where every path starts."""
    from splent_cli.services import context

    name = context.product_name(product) or product
    return ["-e", f"SPLENT_APP={name}", "-e", f"SPLENT_APP_DIR={product}"]


def running(container: str) -> bool:
    result = run(
        ["docker", "ps", "-q", "-f", f"name=^{container}$"], check=False, capture=True
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def delegate(product: str, argv: list[str], container: str | None = None) -> int:
    """Run ``splent <argv>`` in the product's web container; its exit code.

    ``container`` names it when it is not the development one
    (:func:`name`). With a terminal the exec gets one too, so prompts,
    colours and Ctrl-C behave as they do here.

    In the development container the command runs as the workspace's owner
    (:func:`workspace_user`), as the tests do: a feature's command, db:seed
    or a product's own command run as root left root's bytecode and files
    in the working copies, which the next release could not rewrite. A
    container named by the caller (clear:uploads, which empties what the
    app wrote) keeps the image's user.
    """
    target = container or name(product)
    command = " ".join(shlex.quote(a) for a in ["splent", *argv])
    tty = ["-t"] if sys.stdin.isatty() and sys.stdout.isatty() else []
    user = workspace_user(target) if container is None else []
    result = run(
        [
            "docker",
            "exec",
            "-i",
            *tty,
            *user,
            *app_env(product),
            target,
            "bash",
            "-lc",
            command,
        ],
        check=False,
    )
    return result.returncode


def workspace_user(container: str) -> list[str]:
    """The docker exec options that run a command in CONTAINER as the user
    who owns the workspace.

    An exec runs as the image's user, root in a development image, and a
    test run writes into the working copies: bytecode, .pytest_cache, what
    the tests leave. As root they stayed root's, and the next release of
    the feature could not rewrite them. The owner is read from the
    workspace's files, whoever this process runs as. A development image
    has no account for that uid as a rule; Docker runs a bare uid all the
    same, and the exec then names it in USER and LOGNAME, which
    getpass.getuser() reads before the account it does not find (pymysql
    asks it), with HOME a directory of its own under /tmp. A workspace root
    owns stays root's, and so does a container where the account cannot be
    looked up.
    """
    owner = _workspace_owner()
    if owner is None or owner[0] == 0:
        return []
    uid, gid = owner
    found = run(
        ["docker", "exec", container, "getent", "passwd", str(uid)],
        check=False,
        capture=True,
    )
    if found.returncode not in (0, 2):
        # 2 is getent's "no such entry"; anything else is a container that
        # cannot answer, where the exec keeps the image's user.
        return []
    options = ["-u", f"{uid}:{gid}"]
    fields = (found.stdout or "").strip().split(":")
    if found.returncode != 0 or len(fields) < 6 or not fields[5]:
        user = _account_name(uid)
        options += [
            "-e",
            f"HOME=/tmp/splent-home-{uid}",
            "-e",
            f"USER={user}",
            "-e",
            f"LOGNAME={user}",
        ]
    return options


def _account_name(uid: int) -> str:
    """The name this machine gives UID, ``splent`` when it gives none."""
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return "splent"


def _workspace_owner() -> tuple[int, int] | None:
    """``(uid, gid)`` of the workspace's root directory, or None."""
    workspace = context.workspace_in_reach()
    if workspace is None:
        return None
    try:
        owner = workspace.stat()
    except OSError:
        return None
    return owner.st_uid, owner.st_gid
