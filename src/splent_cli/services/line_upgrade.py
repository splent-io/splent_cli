"""Moving a product to a release of its line.

For product:upgrade a release of the line is one upgrade, tried on the running
product like any other. Here is what makes it one: the release to go to, and
the pyproject.toml that follows it.
"""

import copy
import tomllib
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import click
from splent_framework.utils.product_line import (
    LINE_FILE,
    LineError,
    as_choice,
    follows_a_line,
    selection,
    with_release,
)

from splent_cli.commands.feature import feature_upgrade
from splent_cli.services import context, line_release, remote, spl_store
from splent_cli.utils.feature_utils import normalize_namespace, parse_feature_entry
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import FEATURE_LIST_KEYS
from splent_cli.utils.toml_edit import edit_toml


def published(name: str, repository: str | None, version: str | None = None) -> str:
    """``splent.line.toml`` of the release VERSION of the line, or its newest."""
    repo = remote.lookup(
        repository or f"splent-io/{spl_store.working_copy_dirname(name)}"
    )
    tag = f"v{version.removeprefix('v')}" if version else repo.latest(strict=True)
    if not tag:
        raise click.ClickException(
            f"{name} has no release in {repo.path}. Put one together with "
            f"splent spl:release {name}, commit it and tag it."
        )
    text = repo.read_file(LINE_FILE, rev=tag)
    if text is None:
        raise click.ClickException(f"{repo.path} has no {LINE_FILE} at {tag}.")
    return text


def followed(text: str, release_text: str) -> str:
    """The pyproject.toml *text*, following the release.

    A version the product pinned itself goes when the line has reached it,
    and stays when it is newer. A working copy stays too.
    """
    try:
        return _followed(text, release_text)
    except LineError as e:
        raise click.ClickException(str(e)) from e


def _followed(text: str, release_text: str) -> str:
    release = tomllib.loads(release_text)
    line, features = release["line"], release["features"]
    raw = tomllib.loads(text)
    splent = raw["tool"]["splent"]
    names = {}
    for name, feature in features.items():
        namespace, package, _ = parse_feature_entry(feature["package"])
        names[namespace, package] = name

    written = copy.deepcopy(raw)
    target = written["tool"]["splent"]
    target["line"] = f"{line['name']}@{line['version']}"
    if not follows_a_line(raw):
        for key in ("spl", "spl_model", *FEATURE_LIST_KEYS):
            target.pop(key, None)
        own = {
            key: value
            for key, value in target.pop("runtime", {}).items()
            if key not in ("splent_framework", "splent_cli")
            and release.get("runtime", {}).get(key) != value
        }
        if own:
            target["runtime"] = own

    wanted = (
        selection(release, splent.get("select") or []) if follows_a_line(raw) else []
    )
    data = copy.deepcopy(written)
    lists: dict[str, list[str]] = {key: [] for key in FEATURE_LIST_KEYS}
    own = set()
    for key in FEATURE_LIST_KEYS:
        for entry in splent.get(key) or []:
            namespace, package, version = parse_feature_entry(entry)
            name = names.get((normalize_namespace(namespace), package))
            if (
                name
                and version
                and line_release.reached(features[name]["version"], version)
            ):
                wanted.append(name)
            else:
                lists[key].append(entry)
                own.add(name)
    for name in dict.fromkeys(wanted):
        if name not in own:
            env = features[name].get("env")
            lists[f"features_{env}" if env else "features"].append(
                f"{features[name]['package']}@{features[name]['version']}"
            )
    data["tool"]["splent"].update(lists)
    return edit_toml(text, as_choice(data, written, release))


@dataclass
class LinePlan(feature_upgrade.Plan):
    """The plan of product:upgrade when what moves is the line."""

    release_text: str = ""

    def fetch(self, item) -> None:
        text = followed(
            self.pyproject_path.read_text(encoding="utf-8"), self.release_text
        )
        data = with_release(tomllib.loads(text), tomllib.loads(self.release_text))
        for key in FEATURE_LIST_KEYS:
            for entry in data["tool"]["splent"].get(key) or []:
                namespace, package, version = parse_feature_entry(entry)
                if version:
                    feature_upgrade._clone_if_missing(
                        namespace, package, version, self.cache_root
                    )

    def validated(self, upgrades):
        """product:validate says it, with the release in place."""
        return upgrades, {}

    def apply(self, upgrades) -> bool:
        text = self.pyproject_path.read_text(encoding="utf-8")
        edited = followed(text, self.release_text)
        atomic_write(str(self.product_path / LINE_FILE), self.release_text)
        atomic_write(str(self.pyproject_path), edited)
        return True


def plan(product_path: Path, cache_root: Path, ref: str | None) -> LinePlan | None:
    """The plan that takes the product to the release *ref* names
    (``wiki_spl`` or ``wiki_spl@1.2.0``), or to the newest of its line. None,
    said already, when it is there."""
    pyproject = product_path / "pyproject.toml"
    splent = tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["splent"]
    current = splent.get("line")
    name, _, version = (ref or current).partition("@")
    if not ref:
        version = ""
    has, _, at = (current or splent.get("spl") or "").partition("@")
    if has and has != name:
        raise click.ClickException(f"{product_path.name} is of {has}, not of {name}.")
    path = product_path / LINE_FILE
    before = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    repository = (before or {}).get("line", {}).get("repository")
    text = published(name, repository, version or None)
    release = tomllib.loads(text)
    target = release["line"]["version"]

    click.echo()
    click.secho(f"  product:upgrade  {product_path.name}", bold=True)
    if at == target:
        click.echo(f"  It follows {name} {target}, the newest release.\n")
        return None
    click.echo(f"  {name} {at or '(not followed yet)'} -> {target}")
    if before and at:
        changed = line_release.changes(before, release)
        for upgrade in changed.upgrades:
            click.echo(f"    {upgrade.name} {upgrade.old} -> {upgrade.new}")
        for feature in changed.added:
            click.echo(f"    {feature}, new in the line")
        for feature in changed.removed:
            click.secho(f"    {feature}, no longer in the line", fg="yellow")
    item = SimpleNamespace(
        feature=SimpleNamespace(name=name, short=name, ns_fs="", version=at),
        pinned=at or "-",
        target=target,
        status="upgrade",
        refused=False,
        requires=(),
    )
    return LinePlan(
        product=product_path.name,
        product_path=product_path,
        pyproject_path=pyproject,
        cache_root=cache_root,
        items=[item],
        release_text=text,
    )


def followed_by(product: str) -> bool:
    """Whether the product takes its versions from a release of its line."""
    path = context.workspace() / product / "pyproject.toml"
    if not path.is_file():
        return False
    return follows_a_line(tomllib.loads(path.read_text(encoding="utf-8")))


def pin_newest(*, dry_run: bool, yes: bool) -> None:
    """Leave the active product on the newest release of its line, when it
    validates there. The product need not be running."""
    workspace, product = context.workspace(), context.require_app()
    found = plan(workspace / product, features_cache(workspace), None)
    if found is None or dry_run:
        return
    item = found.items[0]
    if not yes:
        click.confirm(
            f"  Move {product} to {item.feature.name} {item.target}?", abort=True
        )
    found.fetch(item)
    files = (found.pyproject_path, found.product_path / LINE_FILE)
    before = {f: f.read_text(encoding="utf-8") for f in files if f.is_file()}
    found.apply(found.items)
    valid, problems = feature_upgrade.validates(product)
    if not valid:
        for file in files:
            if file in before:
                atomic_write(str(file), before[file])
            else:
                file.unlink(missing_ok=True)
        for problem in problems:
            click.secho(f"    {problem}", fg="red")
        raise click.ClickException(
            f"{product} does not validate with {item.feature.name} {item.target}, "
            "so nothing was changed."
        )
    click.echo(f"  {product} follows {item.feature.name} {item.target}.")
    click.echo("  splent product:derive installs it.")
