"""spl:ci, The forge workflow that tests a line and releases it."""

import click

from splent_cli.services import context, spl_store
from splent_cli.utils.dependency_overrides import CLI_OVERRIDES
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.template_drift import (
    generated_untouched,
    render_template,
    stamp_generated,
)

WORKFLOW = ".forgejo/workflows/splent-line.yml"


def workflow(name: str, runner: str, jobs: int, schedule: str) -> str:
    from splent_cli.services import remote

    return stamp_generated(
        render_template(
            "spl/spl_ci.yml.j2",
            {
                "name": name,
                "folder": spl_store.working_copy_dirname(name),
                "runner": runner,
                "jobs": jobs,
                "schedule": schedule,
                "forge_host": remote.account().host,
                "cli_overrides": CLI_OVERRIDES,
            },
        )
    )


@click.command("spl:ci", short_help="Write the workflow that tests a line.")
@click.argument("spl_name")
@click.option(
    "--runner",
    default="lab",
    show_default=True,
    help="Label of the runner that gives its jobs Docker.",
)
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=2,
    show_default=True,
    help="Configurations at a time. Each one takes about 3 GB of memory.",
)
@click.option(
    "--schedule",
    default="0 2 * * 1",
    show_default=True,
    help="When it looks for a new release, as cron says it, in UTC.",
)
@click.option("--force", is_flag=True, help="Write it over your own changes.")
def spl_ci(spl_name, runner, jobs, schedule, force):
    """Write the forge workflow of SPL_NAME in its folder.

    \b
    It tests the line when its model changes. Every week it puts the next
    release together with spl:release and opens a pull request with it, and
    merging that pull request tags the release.

    \b
    Example:
        splent spl:ci wiki_spl
    """
    workspace = context.workspace()
    folder = spl_store.working_copy(workspace, spl_name)
    if folder is None:
        raise click.ClickException(
            f"There is no working copy of {spl_name} in {workspace}, so clone it first."
        )
    path = folder / WORKFLOW
    text = workflow(spl_name, runner, jobs, schedule)
    if path.is_file():
        there = path.read_text(encoding="utf-8")
        if there == text:
            click.echo(f"  {path} is up to date.")
            return
        if generated_untouched(there) is not True and not force:
            raise click.ClickException(
                f"{path} has changes of yours. --force writes over them."
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(str(path), text)
    click.secho(f"  Written {path}", fg="green")
    click.echo(f"  Commit it. It needs a runner with the label {runner}.")


cli_command = spl_ci
