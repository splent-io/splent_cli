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
    return f"{product}_web_deploy" if env == "prod" else f"{product}_web"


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
    """
    command = " ".join(shlex.quote(a) for a in ["splent", *argv])
    tty = ["-t"] if sys.stdin.isatty() and sys.stdout.isatty() else []
    result = run(
        [
            "docker",
            "exec",
            "-i",
            *tty,
            "-e",
            f"SPLENT_APP={product}",
            container or name(product),
            "bash",
            "-lc",
            command,
        ],
        check=False,
    )
    return result.returncode
