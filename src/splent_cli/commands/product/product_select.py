import os

import click
from splent_cli.services import context
from splent_cli.utils.io_utils import atomic_write


@click.command(
    "product:select",
    short_help="Select the active product (sets SPLENT_APP in .env).",
)
@click.argument("app_name", required=True)
@click.option(
    "--shell", is_flag=True, help="Output shell commands instead of applying directly"
)
def select_app(app_name, shell):
    workspace = context.workspace()
    workspace_env_path = str(workspace / ".env")

    # A product is a folder of the workspace, named anything, whose
    # pyproject says it is one. A path ('..', '/abs', 'a/b') would make every
    # later command, the destructive ones included, act on a folder outside
    # the workspace.
    from splent_cli.utils.workspace_entities import find_product

    if "/" in app_name or "\\" in app_name or app_name in (".", ".."):
        click.echo(
            f"Error: '{app_name}' is a path. Give the folder or the name of a "
            f"product in {workspace}.",
            err=True,
        )
        raise SystemExit(1)

    product = find_product(workspace, app_name)
    if product is None:
        if (workspace / app_name).is_dir():
            click.echo(
                f"Error: '{app_name}' is not a SPLENT product: its "
                "pyproject.toml has no [tool.splent] table listing features "
                "or naming an spl.",
                err=True,
            )
        else:
            click.echo(
                f"Error: product '{app_name}' not found in {workspace}", err=True
            )
        raise SystemExit(1)
    # Ensure .env exists
    if not os.path.exists(workspace_env_path):
        from pathlib import Path

        Path(workspace_env_path).touch()

    # Update .env
    lines = []
    with open(workspace_env_path, "r") as f:
        lines = f.readlines()

    # SPLENT_APP is the product's name, SPLENT_APP_DIR the folder it is in.
    wanted = {"SPLENT_APP": product.name, "SPLENT_APP_DIR": product.folder}
    written = set()
    new_lines = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else None
        if key in wanted:
            if key not in written:
                new_lines.append(f"{key}={wanted[key]}\n")
                written.add(key)
            continue
        new_lines.append(line)
    if new_lines and not new_lines[-1].endswith("\n"):
        new_lines[-1] += "\n"
    for key, value in wanted.items():
        if key not in written:
            new_lines.append(f"{key}={value}\n")

    try:
        atomic_write(workspace_env_path, "".join(new_lines))
    except OSError as e:
        click.echo(
            f"Error: failed to update SPLENT_APP in {workspace_env_path}: {e}",
            err=True,
        )
        raise SystemExit(1)

    # If --shell, print commands for eval
    if shell:
        print(f"export SPLENT_APP={product.name}")
        print(f"export SPLENT_APP_DIR={product.folder}")
