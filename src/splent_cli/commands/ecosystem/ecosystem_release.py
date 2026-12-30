"""
ecosystem:release, Bring features to the newest framework and release them.

The features are the ones checked out at the workspace root. Each one goes on
its own: what does not pass its tests is left as it was, and the rest goes on.
"""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import click

from splent_cli.commands.ecosystem.ecosystem_status import newest
from splent_cli.services import context, published_status, release, remote
from splent_cli.utils import workspace_entities as entities
from splent_cli.utils.feature_ci import ci_file
from splent_cli.utils.git import GIT_NETWORK_TIMEOUT, git, git_out, is_ancestor
from splent_cli.utils.proc import run

#: What a release does not carry to whoever uses the feature: the hidden files
#: at the root, the CI of any host among them, and the page of the repository.
_NOT_SHIPPED = (":(exclude,glob).*", ":(exclude,glob).*/**", ":(exclude)README.md")

_FLOOR = re.compile(r"""(["']splent_framework\s*>=\s*)([0-9][0-9.]*)(["'])""")


@dataclass
class _Plan:
    """What one feature gets, or why it is left alone."""

    feature: entities.Feature
    floor: str | None = None
    ci: bool = False
    commits: int = 0
    bump: str = "patch"
    problem: str | None = None
    #: Where the clean copy moves first, when origin is ahead of it.
    pull: str | None = None

    @property
    def edits(self) -> bool:
        return bool(self.floor or self.ci)

    @property
    def said(self) -> str:
        said = []
        if self.pull:
            said.append(f"pull {self.pull}")
        if self.floor:
            said.append(f"framework {self.floor}")
        if self.ci:
            said.append("its CI")
        if self.commits:
            said.append(f"{self.commits} unreleased commit(s)")
        return "; ".join(said)


def _problem(path) -> str | None:
    """Why this copy cannot be released as it is."""
    status = git(path, "status", "--porcelain")
    if status.returncode != 0:
        return "it is not a git repository"
    if status.stdout.strip():
        return "it has changes without a commit"
    branch = release.release_branch(str(path))
    if git_out(path, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        return f"it is not on {branch}"
    try:
        fetched = git(
            path,
            "fetch",
            "--quiet",
            "--tags",
            "origin",
            env=remote.batch_env(),
            timeout=GIT_NETWORK_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return "origin does not answer"
    if fetched.returncode != 0:
        return "origin cannot be read"
    if not _joins(path, f"origin/{branch}"):
        return f"it and origin/{branch} have different commits"
    return None


def _joins(path, upstream: str) -> bool:
    """Whether one of the two holds everything the other has."""
    return is_ancestor(path, upstream, "HEAD") or is_ancestor(path, "HEAD", upstream)


def _unreleased(path) -> tuple[int, str]:
    """The commits since the newest tag that change what the feature ships,
    and the bump they ask for."""
    tag = release.local_latest_tag(str(path))
    since = f"{tag}..HEAD" if tag else "HEAD"
    said = git_out(path, "log", "--format=%s", since, "--", ".", *_NOT_SHIPPED)
    subjects = [line for line in (said or "").splitlines() if line]
    new = any(re.match(r"feat(\(.*\))?!?:", subject) for subject in subjects)
    return len(subjects), "minor" if new else "patch"


def _plan(feature: entities.Feature, framework: str) -> _Plan:
    plan = _Plan(feature, problem=_problem(feature.path))
    if plan.problem:
        return plan
    upstream = f"origin/{release.release_branch(str(feature.path))}"
    if is_ancestor(feature.path, upstream, "HEAD"):
        _read(plan, feature.path, framework)
        return plan
    # The plan changes nothing, so what origin has is read in a copy of it.
    plan.pull = upstream
    with tempfile.TemporaryDirectory() as folder:
        there = Path(folder) / feature.folder
        git(
            feature.path,
            *("worktree", "add", "--quiet", "--detach", str(there), upstream),
            check=True,
        )
        try:
            _read(plan, there, framework)
        finally:
            git(feature.path, "worktree", "remove", "--force", str(there))
    return plan


def _read(plan: _Plan, path: Path, framework: str) -> None:
    """Fill the plan with what the feature needs as it is in PATH."""
    text = (path / "pyproject.toml").read_text(encoding="utf-8")
    floor = _FLOOR.search(text)
    if floor and published_status.older(floor[2], framework):
        plan.floor = f"{floor[2]} -> {framework}"
    ci = ci_file(path, plan.feature.name)
    plan.ci = not ci.edited and not _is(ci.path, ci.text)
    plan.commits, plan.bump = _unreleased(path)


def _is(path: Path, text: str) -> bool:
    return path.is_file() and path.read_text(encoding="utf-8") == text


def _edit(plan: _Plan, framework: str) -> None:
    """Write the new floor and the CI file, in one commit."""
    path = plan.feature.path
    if plan.floor:
        project = path / "pyproject.toml"
        text = project.read_text(encoding="utf-8")
        text = _FLOOR.sub(rf"\g<1>{framework}\g<3>", text, count=1)
        project.write_text(text, encoding="utf-8", newline="\n")
    if plan.ci:
        ci_file(path, plan.feature.name).write()
    git(path, "add", "--all", check=True)
    message = f"chore: use splent_framework {framework}"
    if not plan.floor:
        message = "ci: use the current template"
    git(path, "commit", "--quiet", "-m", message, check=True)


def _ref(feature: entities.Feature) -> str:
    return f"{feature.namespace}/{feature.name}"


def _release(plan: _Plan, framework: str) -> str | None:
    """Release one feature. What went wrong, or None."""
    path = plan.feature.path
    if plan.pull:
        git(path, "merge", "--quiet", "--ff-only", plan.pull, check=True)
    before = git_out(path, "rev-parse", "HEAD")
    after = before
    try:
        if plan.edits:
            _edit(plan, framework)
            after = git_out(path, "rev-parse", "HEAD")
        done = run(
            [sys.executable, "-m", "splent_cli", "feature:release"]
            + [_ref(plan.feature), "--bump", plan.bump, "--neutral"],
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode == 0:
            return None
        problem = "it does not pass, so it stays as it was"
    except click.ClickException as e:
        problem = e.format_message()
    # The release commits only once every check has passed, and from there it
    # is finished with release:resume. Before that, nothing of ours stays.
    if git_out(path, "rev-parse", "HEAD") not in (before, after):
        return f"it stopped halfway, splent release:resume {plan.feature.name}"
    git(path, "reset", "--quiet", "--hard", before, check=True)
    return problem


def _wanted(names) -> list[entities.Feature]:
    features = entities.editable_features(context.workspace())
    if not names:
        return features
    chosen = []
    for name in names:
        short = name.rsplit("/", 1)[-1]
        found = [f for f in features if short in (f.short, f.name)]
        if not found:
            raise click.ClickException(
                f"{name} is not checked out at the workspace root."
            )
        chosen += [f for f in found if f not in chosen]
    return chosen


def _show(title: str, rows: list[tuple[str, str]], colour: str | None = None) -> None:
    if not rows:
        return
    click.echo()
    click.secho(f"  {title}", bold=True)
    width = max(len(name) for name, _ in rows) + 2
    for name, said in rows:
        click.secho(f"    {name:<{width}}{said}", fg=colour)


@click.command(
    "ecosystem:release",
    short_help="Bring features to the newest framework and release them.",
)
@click.argument("names", nargs=-1, metavar="[FEATURE]...")
@click.option("--yes", is_flag=True, help="Do it. Without it, only the plan.")
def ecosystem_release(names, yes):
    """
    Show which features at the workspace root are not up to date and, with
    --yes, bring each one to the newest framework and release it.

    \b
    A feature gets the newest framework as the lowest it accepts and the
    current CI file. Its tests run in a neutral app. If they pass it is
    released, and if they fail it is left as it was.

    \b
    Without a FEATURE it takes every one at the workspace root.

    \b
    Examples:
        splent ecosystem:release
        splent ecosystem:release notes mail --yes
    """
    features = _wanted(names)
    if not features:
        raise click.ClickException("There is no feature at the workspace root.")
    if yes and context.is_detached():
        # feature:release needs one, and would refuse every feature in turn.
        raise click.ClickException(
            "No product selected. Run: splent product:select <name>"
        )
    framework = newest("splent_framework")
    if not framework:
        raise click.ClickException("PyPI does not say which framework is the newest.")
    framework = framework.lstrip("v")

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        plans = list(pool.map(lambda f: _plan(f, framework), features))
    held = [p for p in plans if p.problem]
    ready = [p for p in plans if not p.problem and (p.floor or p.commits)]
    current = len(plans) - len(held) - len(ready)

    click.echo()
    click.secho("  ecosystem:release", bold=True)
    click.echo(f"  The newest framework is {framework}")
    _show("To release", [(p.feature.short, f"{p.bump}  {p.said}") for p in ready])
    _show("Left alone", [(p.feature.short, p.problem) for p in held], "yellow")
    click.echo(f"\n  {current} of {len(plans)} are up to date\n")
    if not ready:
        return
    if not yes:
        click.echo("  Nothing was changed. --yes releases them.\n")
        return

    released, failed = [], []
    for number, plan in enumerate(ready, 1):
        click.secho(f"  [{number}/{len(ready)}] {plan.feature.short}", bold=True)
        problem = _release(plan, framework)
        if problem:
            failed.append((plan.feature.short, problem))
        else:
            said = release.read_project_version(
                str(plan.feature.path / "pyproject.toml")
            )
            released.append((plan.feature.short, f"v{said}"))
    _show("Released", released, "green")
    _show("Not released", failed, "red")
    click.echo()
    if failed:
        raise SystemExit(1)


cli_command = ecosystem_release
