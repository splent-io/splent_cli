"""spl:ci, The forge workflow that tests a line and releases it."""

import click

from splent_cli.services import context, host_ci, spl_store
from splent_cli.utils.dependency_overrides import CLI_OVERRIDES
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.template_drift import (
    generated_untouched,
    render_template,
    stamp_generated,
)


def workflow(name: str, runner: str, jobs: int, schedule: str, host) -> str:
    return stamp_generated(
        render_template(
            host_ci.line_file(host)[1],
            {
                "name": name,
                "folder": spl_store.working_copy_dirname(name),
                "runner": runner,
                "jobs": jobs,
                "schedule": schedule,
                **host_ci.context(host),
                "cli_overrides": CLI_OVERRIDES,
            },
        )
    )


@click.command("spl:ci", short_help="Write the workflow that tests a line.")
@click.argument("spl_name")
@click.option(
    "--runner",
    default=None,
    help="Label, or tag, of the runner that gives its jobs Docker "
    "(default: the one your host has, or lab).",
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
    default="37 5 * * 1",
    show_default=True,
    help="When it looks for a new release, as cron says it, in UTC. Where the "
    "host keeps schedules in the project, set it there.",
)
@click.option("--force", is_flag=True, help="Write it over your own changes.")
def spl_ci(spl_name, runner, jobs, schedule, force):
    """Write the forge workflow of SPL_NAME in its folder.

    \b
    It tests the line when its model changes. Every Monday it looks for newer
    versions, tests them with spl:release and publishes the ones that pass.
    The others go to an issue, and a major waits in a pull request.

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
    host = host_ci.host_of(folder)
    runner = runner or host_ci.docker_runner(host)
    path = folder / host_ci.line_file(host)[0]
    text = workflow(spl_name, runner, jobs, schedule, host)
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
    note = host_ci.connect(folder)
    if note:
        click.echo(f"  {note}")
    if runner:
        click.echo(f"  Commit it. It needs a runner with the label {runner}.")
    else:
        click.echo("  Commit it. It needs a runner that lets its jobs start Docker.")
    if not host_ci.schedules_itself(host):
        click.echo(
            f"  Add a schedule to the project, {schedule} for example, and a project\n"
            "  access token with the scopes api and write_repository as the CI/CD variable\n"
            "  SPLENT_CI_TOKEN. The next release comes from there."
        )


cli_command = spl_ci
