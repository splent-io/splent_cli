"""
feature:upgrade, a consistent and safe upgrade of a product's features.

Plan first, then apply. The plan asks pip's resolver, against PyPI, for the
newest versions of the product's features that install together, with the
framework range and the newest splent_cli, which is what the production image
installs. A feature whose newest forge tag PyPI does not serve is reported,
and the plan offers the newest version PyPI does serve.

Every upgrade must continue the migration history of the pinned version: the
new version ships every revision the old one had, each with the same parent.
One that does not is refused, and pip is asked again with that feature held
where it is, so the rest of the plan still installs together. The migrations
an upgrade adds are listed, because db:upgrade will run them.

Editable features are left alone unless they are named. Pinning one to a
release drops whatever its copy has that the release does not, so a named
editable feature is pinned only when git says its copy holds nothing after
the release tag and nothing uncommitted.

Applying edits the pins of pyproject.toml in place, line by line, so every
comment and the layout stay. Then the product is validated (product:validate
config, compat and refinement) and the next steps are printed.
"""

import os
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import click
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from splent_cli.services import context, pypi_owner, registry, remote
from splent_cli.services import upgrade_trial
from splent_cli.utils import upgrade_plan
from splent_cli.utils.feature_requirements import satisfies
from splent_cli.utils.feature_utils import (
    editable_feature_dir,
    local_ref,
    prune_feature_links,
    with_version,
)
from splent_cli.utils.io_utils import atomic_write, load_toml
from splent_cli.utils.ci_workflow import keeps_ci_workflows
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import bare_name


# ── The forge ─────────────────────────────────────────────────────────


def _remote_versions(org: str, repo: str) -> list[str] | None:
    """Every version tag on the feature's host, newest first.

    None when the host could not be read, so an outage is never taken for a
    feature without releases.
    """
    repository = remote.lookup(org, repo)
    account = repository.account
    try:
        tags = repository.tags()
    except remote.RemoteError as e:
        if e.status == 403 or e.rate_limited:
            hint = account.hint("raise the limit") or account.scope_hint()
            click.secho(
                f"  The {account.name} rate limit stopped the check of {repo} "
                f"(HTTP {e.status or 403}). {hint}",
                fg="yellow",
            )
            return None
        click.secho(
            f"  {account.name} could not be read for {repo} ({e.message}).",
            fg="yellow",
        )
        return None
    return registry.semver_sorted(tags) or []


# ── Cache and links ───────────────────────────────────────────────────


def _clone_if_missing(ns_fs: str, name: str, version: str, cache_root: Path):
    target = cache_root / ns_fs / f"{name}@{version}"
    if target.exists():
        return
    ns_forge = ns_fs.replace("_", "-")

    click.echo(f"    cache    cloning {ns_fs}/{name}@{version}")
    # SSH first, then HTTPS. A version that does not exist stays an error
    # here, upgrade must not silently fall back to a different ref.
    outcome, _used, err = remote.lookup(ns_forge, name).clone(str(target), rev=version)
    if outcome != remote.CLONE_SUCCESS:
        raise click.ClickException(
            f"Could not clone {ns_fs}/{name}@{version} (tried SSH and HTTPS). {err}".strip()
        )
    from splent_cli.utils.cache_utils import make_feature_readonly

    make_feature_readonly(str(target))


def _update_symlink(
    product_path: Path, ns_fs: str, name: str, new_ver: str, cache_root: Path
):
    features_dir = product_path / "features" / ns_fs
    features_dir.mkdir(parents=True, exist_ok=True)
    new_link = features_dir / f"{name}@{new_ver}"
    target = cache_root / ns_fs / f"{name}@{new_ver}"
    if new_link.is_symlink():
        new_link.unlink()
    rel_target = os.path.relpath(str(target), str(features_dir))
    new_link.symlink_to(rel_target)
    # The link the previous declaration created, name@old for a pinned
    # feature or plain name for an editable one, and any other leftover.
    prune_feature_links(str(product_path), ns_fs, name, keep=new_link.name)


# ── The plan ──────────────────────────────────────────────────────────


@dataclass
class _Item:
    """What the plan does with one feature."""

    feature: upgrade_plan.DeclaredFeature
    status: str = "current"  # current, upgrade or kept
    target: str | None = None
    reason: str = ""
    # Kept because the upgrade pip proposed was not safe, as opposed to kept
    # because there is nothing pip can check (not on PyPI, editable).
    refused: bool = False
    notes: list[str] = field(default_factory=list)
    added: list[upgrade_plan.Migration] = field(default_factory=list)
    #: Short names of the features its contract requires at the target.
    requires: tuple[str, ...] = ()

    @property
    def pinned(self) -> str:
        return self.feature.version or "editable"

    @property
    def planned(self) -> str:
        return self.target if self.status == "upgrade" else self.pinned

    @property
    def stays(self) -> str:
        return (
            f"stays at {self.feature.version}"
            if self.feature.version
            else "stays editable"
        )


def _parse(version: str | None) -> Version | None:
    try:
        return Version(version.lstrip("v")) if version else None
    except InvalidVersion:
        return None


def _forge_notes(item: _Item, chosen: str, newest: str | None, on_pypi) -> None:
    """Why the plan does not take the newest tag on the forge, when it does not."""
    newest_v, chosen_v = _parse(newest), _parse(chosen)
    if newest_v is None or chosen_v is None or newest_v <= chosen_v:
        return
    tag = item.feature.tag_for(chosen)
    if not any(_parse(v) == newest_v for v in on_pypi or []):
        item.notes.append(
            f"{newest} is tagged on the forge and not on PyPI, so a production "
            f"image could only get it through the git fallback. pip takes {tag}."
        )
    else:
        item.notes.append(
            f"{newest} is on PyPI but does not install together with the rest, "
            f"so pip takes {tag}."
        )


def _continuity_refusal(
    item: _Item, continuity: upgrade_plan.Continuity, target: str
) -> str:
    feature = item.feature
    old = feature.version or "the editable copy"
    problems = []
    if continuity.missing:
        names = ", ".join(continuity.missing)
        problems.append(
            f"{target} does not ship migration {names}, which {old} has"
            if len(continuity.missing) == 1
            else f"{target} does not ship migrations {names}, which {old} has"
        )
    if continuity.reparented:
        names = ", ".join(continuity.reparented)
        problems.append(f"{target} gives {names} another parent revision")
    return (
        " and ".join(problems)
        + f". A database migrated with {old} would point at history the new "
        f"code does not have, so it {item.stays}."
    )


def _editable_refusal(item: _Item, target: str, ws) -> str | None:
    """Why the editable copy cannot be pinned to *target*, or None when it can.

    Pinning drops what the copy has after the release: commits the tag does
    not contain and uncommitted changes. A product's events had two commits
    after v0.3.0, the slots editions renders into, and pinning it to v0.3.0
    took them away while product:validate still passed.
    """
    feature = item.feature
    path = editable_feature_dir(ws, feature.name, feature.ns_fs)
    if not path:
        return None  # the migration check reports the missing copy
    try:
        work = upgrade_plan.editable_work(path, target)
    except upgrade_plan.LookupFailed as e:
        return f"{e}, so what pinning it would drop is unknown. It stays editable."
    if not work.unreleased:
        return None
    held = []
    if work.ahead:
        held.append(
            f"{work.ahead} commit{'s' if work.ahead != 1 else ''} after {target} "
            "that no release has"
        )
    if work.dirty:
        held.append("uncommitted changes")
    return (
        f"the editable copy has {' and '.join(held)}. Pinning it to {target} "
        "would drop them, so it stays editable. Release them first with "
        "splent feature:release."
    )


#: Newer tags tried for a feature, newest first, before it is held at its pin
#: because each of them conflicts with the rest of the set.
FORGE_TRIES = 3


def _plan(
    features,
    targets,
    releases,
    forge_tags,
    framework,
    cli_version,
    ws,
    *,
    pypi_only=False,
):
    """Resolve until every upgrade proposed is consistent and safe to apply.

    A feature moves to the newest version pip finds on PyPI or, unless
    *pypi_only*, to the newest tag on its forge when PyPI does not serve it:
    the development install reads tags, and a production build falls back to
    the tag. pip then gets that tag's dependencies instead of the package, so
    the version is checked all the same. Every version must also meet the
    version requirements the other features' contracts write
    (``auth>=1.20.0``), continue the migration history of its pin and, for an
    editable copy, drop no unreleased work.

    Returns ``(items, resolved, requirements)``. Raises PipFailed when pip
    finds no set at all.
    """
    cache_root = features_cache(ws)
    by_name = {f.name: f for f in features}
    by_short = {f.short: f for f in features}
    held: dict[str, str] = {}
    continuity_of: dict[tuple[str, str], object] = {}
    texts: dict[tuple[str, str | None], object] = {}

    def text_at(feature, tag):
        key = (feature.name, tag)
        if key not in texts:
            try:
                texts[key] = upgrade_plan.feature_pyproject(
                    feature, tag, workspace=ws, cache_root=cache_root
                )
            except upgrade_plan.LookupFailed as e:
                texts[key] = e
        found = texts[key]
        if isinstance(found, Exception):
            raise found
        return found

    def on_pypi(feature, tag) -> bool:
        wanted = _parse(tag)
        return any(_parse(v) == wanted for v in releases.get(feature.name) or [])

    def newer_tags(feature) -> list[str]:
        pin = _parse(feature.version)
        return [
            t
            for t in forge_tags.get(feature.name) or []
            if _parse(t) is not None and (pin is None or _parse(t) > pin)
        ]

    def moves_on_pypi(feature) -> bool:
        pin = _parse(feature.version)
        return any(
            pin is None or (_parse(v) is not None and _parse(v) >= pin)
            for v in releases.get(feature.name) or []
        )

    # The forge's newest tag, for each target PyPI does not serve it for.
    choice: dict[str, str] = {}
    if not pypi_only:
        for feature in features:
            if feature.name not in targets or feature.mixed_pins:
                continue
            tags = newer_tags(feature)
            if tags and not on_pypi(feature, tags[0]):
                choice[feature.name] = tags[0]

    def inline_for(chosen: dict[str, str]) -> tuple[dict[str, list[str]], dict]:
        """The features pip checks through their tag's dependencies."""
        lines: dict[str, list[str]] = {}
        unreadable: dict[str, str] = {}
        for feature in features:
            if feature.mixed_pins or feature.editable and feature.name not in targets:
                continue
            tag = chosen.get(feature.name)
            if tag is None:
                moving = (
                    feature.name in targets
                    and feature.name not in held
                    and moves_on_pypi(feature)
                )
                if pypi_only or moving or not feature.version:
                    continue
                if on_pypi(feature, feature.version):
                    continue
                tag = feature.version  # stays, checked through its tag
            try:
                lines[feature.name] = upgrade_plan.runtime_dependencies(
                    text_at(feature, tag), f"{feature.name} {tag}"
                )
            except upgrade_plan.LookupFailed as e:
                unreadable[feature.name] = str(e)
        return lines, unreadable

    def ask_pip(chosen: dict[str, str]):
        inline, unreadable = inline_for(chosen)
        reqs = upgrade_plan.build_requirements(
            features,
            targets=targets - set(held) - set(chosen),
            releases=releases,
            framework=framework,
            cli_version=cli_version,
            inline=inline,
        )
        for name, why in unreadable.items():
            reqs.excluded.setdefault(name, f"could not be read from the forge ({why})")
        return reqs, upgrade_plan.resolve_with_pip(reqs.lines)

    while True:
        active = {n: t for n, t in choice.items() if n not in held}
        try:
            reqs, resolved = ask_pip(active)
        except upgrade_plan.PipFailed as failure:
            if not active:
                raise
            # Which of the forge's tags does not install with the rest? Each
            # one is added alone to the set without them, newest tag first.
            try:
                ask_pip({})
            except upgrade_plan.PipFailed:
                raise failure from None
            kept: dict[str, str] = {}
            for name in sorted(active):
                feature = by_name[name]
                said = ""
                for tag in newer_tags(feature)[:FORGE_TRIES]:
                    try:
                        ask_pip({**kept, name: tag})
                    except upgrade_plan.PipFailed as e:
                        said = e.output.strip().splitlines()[-1:] or [""]
                        said = said[0]
                        continue
                    kept[name] = tag
                    break
                else:
                    held[name] = (
                        "its newer tags do not install with the rest"
                        + (f" (pip: {said})" if said else "")
                        + f", so it {_stays(feature)}."
                    )
            choice = {**{n: t for n, t in choice.items() if n in held}, **kept}
            continue

        planned: dict[str, str | None] = {}
        moving: dict[str, str] = {}
        for feature in features:
            planned[feature.name] = feature.version
            if feature.name not in targets or feature.name in held:
                continue
            if feature.name in active:
                moving[feature.name] = active[feature.name]
            elif feature.name not in reqs.excluded and not feature.mixed_pins:
                got = resolved.get(canonicalize_name(feature.dist))
                if got is not None:
                    tag = feature.tag_for(got.version)
                    if not feature.version or _parse(tag) != _parse(feature.version):
                        moving[feature.name] = tag
            planned[feature.name] = moving.get(feature.name, feature.version)

        # The version requirements of every contract, at the planned versions.
        refused_by_contract: dict[str, str] = {}
        required: dict[str, tuple[str, ...]] = {}
        for feature in features:
            version = planned[feature.name]
            if version is None and not feature.editable:
                continue
            try:
                requirements = upgrade_plan.contract_requirements(
                    text_at(feature, version), feature.name
                )
            except upgrade_plan.LookupFailed:
                continue
            required[feature.name] = tuple(r.name for r in requirements)
            for requirement in requirements:
                if not requirement.specifier:
                    continue
                other = by_short.get(requirement.name)
                other_version = planned.get(other.name) if other else None
                if not other or not other_version:
                    continue
                ok = satisfies(requirement.specifier, other_version)
                if ok is not False:
                    continue
                if feature.name in moving:
                    refused_by_contract.setdefault(
                        feature.name,
                        f"{planned[feature.name]} needs {requirement}, and "
                        f"{other.short} is planned at {other_version}, so it "
                        f"{_stays(feature)}.",
                    )
                elif other.name in moving:
                    refused_by_contract.setdefault(
                        other.name,
                        f"{feature.short} {version or 'editable'} needs "
                        f"{requirement}, and {other_version} does not meet it, "
                        f"so it {_stays(other)}.",
                    )
        if refused_by_contract:
            held.update(refused_by_contract)
            continue

        items: list[_Item] = []
        refused: dict[str, str] = {}
        for feature in features:
            if feature.name not in targets:
                continue
            item = _Item(feature, requires=required.get(feature.name, ()))
            items.append(item)
            if feature.name in held:
                item.status, item.reason = "kept", held[feature.name]
                item.refused = True
                continue
            if feature.mixed_pins:
                item.status, item.refused = "kept", True
                item.reason = (
                    f"{feature.describe_mixed_pins()}. Make the pins agree, "
                    "then upgrade it."
                )
                continue
            if feature.name in reqs.excluded and feature.name not in moving:
                item.status = "kept"
                item.reason = f"{reqs.excluded[feature.name]}, so it stays as it is."
                continue
            got = resolved.get(canonicalize_name(feature.dist))
            from_forge = feature.name in active
            if not from_forge and got is not None:
                _forge_notes(
                    item,
                    got.version,
                    (forge_tags.get(feature.name) or [None])[0],
                    releases.get(feature.name),
                )
            target = moving.get(feature.name)
            if target is None:
                continue
            if from_forge:
                item.notes.append(
                    f"{target} is not on PyPI. Development installs it from its "
                    "tag, and product:build from the tag too (its fallback)."
                )
            else:
                newest = (forge_tags.get(feature.name) or [None])[0]
                if _parse(newest) is not None and _parse(newest) < _parse(target):
                    refused[feature.name] = (
                        f"{target} is on PyPI and not tagged on the forge, so the "
                        f"development link cannot be made. It {item.stays}."
                    )
                    continue
            key = (feature.name, target)
            if key not in continuity_of:
                try:
                    old = upgrade_plan.feature_migrations(
                        feature, feature.version, workspace=ws, cache_root=cache_root
                    )
                    new = upgrade_plan.feature_migrations(
                        feature,
                        target,
                        workspace=ws,
                        cache_root=cache_root,
                        url=None if from_forge or got is None else got.url,
                    )
                    continuity_of[key] = upgrade_plan.check_continuity(old, new)
                    # The migrations say what the database would lose, git
                    # what the code would; the first refusal is the one shown.
                    if continuity_of[key].ok and feature.version is None:
                        continuity_of[key] = (
                            _editable_refusal(item, target, ws) or continuity_of[key]
                        )
                except upgrade_plan.LookupFailed as e:
                    continuity_of[key] = (
                        f"its migrations could not be read ({e}), so whether "
                        f"{target} continues them is unknown. It {item.stays}."
                    )
            continuity = continuity_of[key]
            if isinstance(continuity, str):
                refused[feature.name] = continuity
            elif not continuity.ok:
                refused[feature.name] = _continuity_refusal(item, continuity, target)
            else:
                item.status, item.target, item.added = (
                    "upgrade",
                    target,
                    continuity.added,
                )
        if not refused:
            return items, resolved, reqs
        held.update(refused)


def _stays(feature) -> str:
    return f"stays at {feature.version}" if feature.version else "stays editable"


# ── Output ────────────────────────────────────────────────────────────


def _rows(items: list[_Item]) -> None:
    width = max([len("Feature")] + [len(i.feature.short) for i in items])
    pinned = max([len("Pinned")] + [len(i.pinned) for i in items])
    planned = max([len("Planned")] + [len(i.planned) for i in items])
    click.echo(
        click.style(
            f"    {'Feature':<{width}}  {'Pinned':<{pinned}}  {'Planned':<{planned}}",
            dim=True,
        )
    )
    for item in items:
        if item.status == "upgrade":
            count = len(item.added)
            # An editable feature pinned to a release is not upgraded, it
            # leaves the copy in the workspace for what the release ships.
            label = "upgrade" if item.feature.version else "pin to release"
            if count:
                label += f", adds {count} migration{'s' if count != 1 else ''}"
            color = "green"
        elif item.status == "kept":
            label, color = "not upgraded", "yellow"
        else:
            label, color = "up to date", None
        click.echo(
            f"    {item.feature.short:<{width}}  {item.pinned:<{pinned}}  "
            f"{item.planned:<{planned}}  " + click.style(label, fg=color)
        )


def _section(title: str, lines: list[tuple[str, str]]) -> None:
    if not lines:
        return
    click.echo()
    click.secho(f"  {title}", bold=True)
    width = max(len(name) for name, _ in lines)
    for name, text in lines:
        click.echo(f"    {name:<{width}}  {text}")


def _editable_section(left_editable) -> None:
    """The editable features left as they are, as one list."""
    if not left_editable:
        return
    click.echo()
    click.secho("  Editable, left as they are", bold=True)
    names = ", ".join(f.short for f in left_editable)
    for line in textwrap.wrap(names, width=76):
        click.echo(f"    {line}")
    one = len(left_editable) == 1
    hint = (
        f"pip resolved the set without {'it' if one else 'them'}. "
        f"Name {'it' if one else 'one'} to pin it to a release, as in "
        f"splent feature:upgrade {left_editable[0].short}."
    )
    for line in textwrap.wrap(hint, width=76, break_on_hyphens=False):
        click.echo(f"    {line}")


def _print_plan(items, resolved, reqs, features, targets, left_editable) -> None:
    if items:
        click.echo()
        _rows(items)
    _editable_section(left_editable)
    _section(
        "Not upgraded",
        [(i.feature.short, i.reason) for i in items if i.status == "kept"],
    )
    _section(
        "Notes",
        [(i.feature.short, note) for i in items for note in i.notes],
    )
    shown = {f.name for f in left_editable}
    left_out = [
        (f.short, f"{reqs.excluded[f.name]}, and pip resolved the set without it.")
        for f in features
        if f.name not in targets and f.name in reqs.excluded and f.name not in shown
    ]
    _section("Not checked by pip", left_out)
    migrations = [
        (i.feature.short, f"{m.revision}  {m.description}")
        for i in items
        if i.status == "upgrade"
        for m in i.added
    ]
    _section("Migrations db:upgrade will apply", migrations)

    framework = resolved.get(canonicalize_name(upgrade_plan.FRAMEWORK))
    cli = resolved.get(canonicalize_name(upgrade_plan.CLI))
    checked = len(reqs.checked)
    click.echo()
    if checked:
        click.echo(
            f"  pip resolves these {checked} feature{'s' if checked != 1 else ''} "
            f"together with {upgrade_plan.FRAMEWORK} "
            f"{framework.version if framework else 'unknown'} and "
            f"{upgrade_plan.CLI} {cli.version if cli else 'unknown'}."
        )
    upgrades = [i for i in items if i.status == "upgrade"]
    if upgrades:
        n = len(upgrades)
        click.echo(f"  {n} feature{'s' if n != 1 else ''} to upgrade.")
    elif not any(i.status == "kept" for i in items):
        everything = "pinned feature" if left_editable else "feature"
        click.secho(
            f"  Every {everything} is at its newest consistent version.", fg="green"
        )
    else:
        click.echo("  Every feature that can move is at its newest consistent version.")


# ── After applying ────────────────────────────────────────────────────


def _validate_candidate(product: str, text: str) -> tuple[bool, list[str]]:
    """Whether the product validates with *text* as its pyproject.toml.

    product:validate --pyproject checks a candidate in every phase without
    writing it: the features it reads are the versions the candidate pins,
    from the cache. Returns ``(passed, problems)``.
    """
    import tempfile

    with tempfile.TemporaryDirectory(prefix="splent-upgrade-") as tmp:
        candidate = Path(tmp) / "pyproject.toml"
        candidate.write_text(text, encoding="utf-8")
        return validates(product, "--pyproject", str(candidate))


def validates(product: str, *args: str) -> tuple[bool, list[str]]:
    """Whether product:validate passes, and what it says when it does not."""
    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "splent_cli", "product:validate", *args],
        capture_output=True,
        text=True,
        env={**os.environ, "SPLENT_APP": product},
    )
    output = f"{result.stdout}\n{result.stderr}"
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    problems = [line for line in lines if line.startswith(("❌", "✗", "✖"))]
    return result.returncode == 0, problems or lines[-5:]


def _candidate(text: str, upgrades: list[_Item]) -> str:
    """pyproject.toml *text* with *upgrades* pinned, the rest as written."""
    replacements = {
        entry: with_version(entry, item.target)
        for item in upgrades
        for _key, entry in item.feature.entries
    }
    return upgrade_plan.replace_feature_pins(text, replacements)


def _validated_upgrades(product, pyproject_path, upgrades):
    """The upgrades that validate together, and why each of the others does not.

    The whole plan is validated first. When it fails, the product as it is
    must validate, or nothing can be told apart; then as many upgrades are
    kept as validate together, trying them in halves in dependency order
    (services/upgrade_trial.largest_passing).
    """
    text = pyproject_path.read_text(encoding="utf-8")
    click.echo()
    click.secho("  Validating the planned product", bold=True)
    ok, problems = _validate_candidate(product, _candidate(text, upgrades))
    if ok:
        click.echo("    the whole plan validates")
        return upgrades, {}
    click.secho("    the whole plan does not validate", fg="yellow")
    ok, baseline = _validate_candidate(product, text)
    if not ok:
        click.secho(
            "    and neither does the product as it is, so no upgrade can be "
            "told apart:",
            fg="red",
        )
        for line in baseline:
            click.echo(f"      {line}")
        return [], {i.feature.name: baseline for i in upgrades}
    problems_of: dict[frozenset, list[str]] = {}

    def validates(candidate: list[_Item]) -> bool:
        ok, problems = _validate_candidate(product, _candidate(text, candidate))
        problems_of[upgrade_trial.Tries.key(candidate)] = problems
        return ok

    def heard(group, ok, candidate):
        names = ", ".join(i.feature.short for i in group)
        if ok:
            click.echo(f"    {names:<20} validates")
            return
        click.secho(f"    {names:<20} does not validate", fg="red")
        if len(group) == 1:
            for line in problems_of.get(upgrade_trial.Tries.key(candidate), []):
                click.echo(f"      {line}")
            rejected[group[0].feature.name] = problems_of.get(
                upgrade_trial.Tries.key(candidate), []
            )

    rejected: dict[str, list[str]] = {}
    tries = upgrade_trial.Tries(validates)
    tries.remember(upgrades, False)
    problems_of[upgrade_trial.Tries.key(upgrades)] = problems
    kept, _left = upgrade_trial.largest_passing(
        upgrade_trial.dependency_order(upgrades), tries, on_step=heard
    )
    return kept, rejected


def _next_steps(upgraded: list[_Item]) -> None:
    added = sum(len(i.added) for i in upgraded)
    click.echo()
    click.secho("  Next steps", bold=True)
    click.echo(
        "    splent product:derive    installs the new versions and restarts the product"
    )
    click.echo("    splent product:resolve   only refreshes the cache and the links")
    if added:
        click.echo(
            f"    splent db:upgrade        applies the {added} new "
            f"migration{'s' if added != 1 else ''} listed above"
        )


# ── Applying ──────────────────────────────────────────────────────────


def _apply(upgrades, product, product_path, pyproject_path, cache_root) -> bool:
    """Fetch, pin and link every planned upgrade, all of them or none.

    Returns False when nothing could be changed.
    """
    from splent_cli.utils.manifest import feature_key, remove_feature, set_feature_state

    click.echo()
    click.secho("  Applying", bold=True)
    failures = []
    for item in upgrades:
        f = item.feature
        try:
            _clone_if_missing(f.ns_fs, f.name, item.target, cache_root)
        except click.ClickException as e:
            failures.append(f"{f.short}  {e.format_message()}")
    if failures:
        for line in failures:
            click.secho(f"    {line}", fg="red")
        click.secho("  Nothing in the product was changed.", fg="red")
        return False

    text = pyproject_path.read_text(encoding="utf-8")
    replacements = {
        entry: with_version(entry, item.target)
        for item in upgrades
        for _key, entry in item.feature.entries
    }
    try:
        edited = upgrade_plan.replace_feature_pins(text, replacements)
    except upgrade_plan.PinEditError as e:
        click.secho(f"    {e}", fg="red")
        click.secho("  Nothing in the product was changed.", fg="red")
        return False
    atomic_write(pyproject_path, edited)

    for item in upgrades:
        f = item.feature
        _update_symlink(product_path, f.ns_fs, f.name, item.target, cache_root)
        # The manifest is keyed on the version, so the old record goes and
        # the new version starts as declared: it is pinned, not yet installed
        # or migrated by the product.
        remove_feature(
            str(product_path), product, feature_key(f.ns_fs, f.name, f.version)
        )
        set_feature_state(
            str(product_path),
            product,
            feature_key(f.ns_fs, f.name, item.target),
            "declared",
            namespace=f.ns_fs,
            name=f.name,
            version=item.target,
            mode="pinned",
        )
        click.echo(f"    pin      {f.short} {item.pinned} to {item.target}")
    click.echo(
        "  pyproject.toml pins the new versions. Its comments and layout are untouched."
    )
    return True


# ── Command ───────────────────────────────────────────────────────────


@dataclass
class Plan:
    """A plan made and printed, ready to be applied."""

    product: str
    product_path: Path
    pyproject_path: Path
    cache_root: Path
    items: list[_Item]

    @property
    def upgrades(self) -> list[_Item]:
        return [i for i in self.items if i.status == "upgrade"]

    @property
    def refused(self) -> list[_Item]:
        return [i for i in self.items if i.refused]

    def fetch(self, item) -> None:
        """Bring to the cache what *item* needs."""
        f = item.feature
        _clone_if_missing(f.ns_fs, f.name, item.target, self.cache_root)

    def validated(self, upgrades):
        """The upgrades product:validate accepts, and why not the others."""
        return _validated_upgrades(self.product, self.pyproject_path, upgrades)

    def apply(self, upgrades) -> bool:
        """Put the upgrades in the product's files."""
        return _apply(
            upgrades,
            self.product,
            self.product_path,
            self.pyproject_path,
            self.cache_root,
        )


def make_plan(feature_refs, *, pypi_only=False, command="feature:upgrade"):
    """Plan the upgrade of the active product and print it.

    None when there is nothing to plan, which has been said already. Exits
    on what stops a plan (no product, pip missing, pip finding no set).
    """
    workspace = context.workspace()
    product = context.require_app()
    product_path = workspace / product
    pyproject_path = product_path / "pyproject.toml"
    cache_root = features_cache(workspace)

    if not product_path.is_dir():
        click.secho(f"  There is no product {product} in {workspace}.", fg="red")
        raise SystemExit(1)
    if not pyproject_path.is_file():
        click.secho(f"  {product} has no pyproject.toml.", fg="red")
        raise SystemExit(1)
    data = load_toml(pyproject_path, what="pyproject.toml")
    features = upgrade_plan.declared_features(data)
    if not features:
        click.secho("  No features declared in pyproject.toml.", fg="yellow")
        return None

    if feature_refs:
        declared = {f.name for f in features}
        targets, unknown = set(), []
        for ref in feature_refs:
            name = bare_name(local_ref(ref, note=True))
            if name not in declared and f"splent_feature_{name}" in declared:
                name = f"splent_feature_{name}"
            if name in declared:
                targets.add(name)
            else:
                unknown.append(name)
        if unknown:
            for name in unknown:
                click.secho(f"  '{name}' is not declared in this product.", fg="red")
            raise SystemExit(1)
    else:
        # Pinning an editable feature drops what its copy has after the
        # release, so a whole-product upgrade never does it unasked.
        targets = {f.name for f in features if not f.editable}
    left_editable = [f for f in features if f.editable and f.name not in targets]
    chosen = [f for f in features if f.name in targets]

    if not chosen:
        click.echo()
        click.secho(f"  {command}  {product}", bold=True)
        _editable_section(left_editable)
        click.echo()
        click.echo("  No pinned feature to upgrade.")
        click.echo()
        return None

    if not upgrade_plan.pip_available():
        click.secho(
            f"  pip is not installed in the Python the CLI runs on "
            f"({sys.executable}), and feature:upgrade asks pip's resolver which "
            "versions install together. Install it there with python -m "
            "ensurepip, or reinstall the CLI with uv tool install --with pip "
            "splent_cli, and run feature:upgrade again.",
            fg="red",
        )
        raise SystemExit(1)

    click.echo()
    click.secho(f"  {command}  {product}", bold=True)
    click.echo()
    n = len(chosen)
    click.echo(
        f"  Reading {n} feature{'s' if n != 1 else ''} from the forge and from PyPI..."
    )

    forge_tags = {f.name: _remote_versions(f.ns_forge, f.name) or [] for f in chosen}

    releases: dict[str, list[str] | None] = {}
    unreadable: list[tuple[str, str]] = []
    for f in features:
        if f.editable and f.name not in targets:
            continue  # pip leaves it out whatever PyPI says
        try:
            releases[f.name] = pypi_owner.releases_of(f, data)
        except upgrade_plan.LookupFailed as e:
            if f.name in targets:
                unreadable.append((f.short, e.reason))
    if unreadable:
        click.echo()
        count = len(unreadable)
        why = "; ".join(f"{short}, {reason}" for short, reason in unreadable)
        click.secho(
            f"  Could not check {count} feature{'s' if count != 1 else ''} on PyPI "
            f"({why}). What is declared for "
            f"{'them' if count != 1 else 'it'} was left alone.",
            fg="yellow",
        )
    if len(unreadable) == len(chosen):
        click.echo()
        click.secho("  Nothing could be checked.", fg="yellow")
        click.echo()
        return None

    try:
        cli_version = upgrade_plan.newest_final(
            upgrade_plan.pypi_releases(upgrade_plan.CLI)
        )
    except upgrade_plan.LookupFailed:
        cli_version = None
    framework = upgrade_plan.framework_requirement(data)

    click.echo(
        "  Asking pip for the newest versions that install together, with "
        f"{framework} and {upgrade_plan.CLI}"
        f"{'==' + cli_version if cli_version else ''}..."
    )
    try:
        items, resolved, reqs = _plan(
            features,
            targets,
            releases,
            forge_tags,
            framework,
            cli_version,
            workspace,
            pypi_only=pypi_only,
        )
    except upgrade_plan.PipFailed as e:
        click.echo()
        click.secho("  pip could not resolve the set. This is what it said.", fg="red")
        for line in e.output.splitlines():
            click.echo(f"    {line}")
        click.echo()
        click.secho("  Nothing was changed.", fg="red")
        click.echo()
        raise SystemExit(1)

    _print_plan(items, resolved, reqs, features, targets, left_editable)
    return Plan(
        product=product,
        product_path=product_path,
        pyproject_path=pyproject_path,
        cache_root=cache_root,
        items=items,
    )


@click.command(
    "feature:upgrade",
    short_help="Upgrade features to the newest versions that install together.",
)
@click.argument("feature_refs", nargs=-1, metavar="FEATURE")
@click.option("--dry-run", is_flag=True, help="Print the plan and change nothing.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--pypi-only",
    is_flag=True,
    help="Only versions PyPI serves, never a tag the forge alone has.",
)
@keeps_ci_workflows
def feature_upgrade(feature_refs, dry_run, yes, pypi_only):
    """
    Upgrade the active product's features to the newest versions that install
    together, as pip resolves them against PyPI with the framework and the
    newest splent_cli, which is what the production image installs.

    \b
    With no argument, every pinned feature is planned. Editable features
    are left alone, name one to pin it to a release.
    With feature names (e.g. splent_feature_auth), only those move and the
    others stay at their pins.
    An editable feature is pinned only when its copy has no commits after
    the release tag and no uncommitted changes, so no work is dropped.

    \b
    An upgrade must keep every migration of the pinned version; one that
    rewrote that history is refused. The plan lists the migrations each
    upgrade adds. pyproject.toml is edited in place, so its comments stay.

    \b
    A product that follows a release of its line goes to the newest one. To
    have a feature before the line does, name it.
    """
    from splent_cli.services import line_upgrade

    if not feature_refs and line_upgrade.followed_by(context.require_app()):
        line_upgrade.pin_newest(dry_run=dry_run, yes=yes)
        return
    plan = make_plan(feature_refs, pypi_only=pypi_only)
    if plan is None:
        return
    product, product_path = plan.product, plan.product_path
    pyproject_path, cache_root = plan.pyproject_path, plan.cache_root
    upgrades, refused = plan.upgrades, plan.refused

    if dry_run:
        click.echo()
        click.secho("  Dry run, nothing was changed.", bold=True)
        click.echo()
        return

    if not upgrades:
        click.echo()
        if refused:
            raise SystemExit(1)
        return

    n = len(upgrades)
    if not yes:
        click.echo()
        if not click.confirm(
            f"  Upgrade {n} feature{'s' if n != 1 else ''} as planned?"
        ):
            click.echo("  Cancelled, nothing was changed.")
            raise SystemExit(0)

    # Every version the plan takes, in the cache, so product:validate can
    # read the candidate before anything in the product changes.
    failures = []
    for item in upgrades:
        f = item.feature
        try:
            _clone_if_missing(f.ns_fs, f.name, item.target, cache_root)
        except click.ClickException as e:
            failures.append(f"{f.short}  {e.format_message()}")
    if failures:
        click.echo()
        for line in failures:
            click.secho(f"    {line}", fg="red")
        click.secho("  Nothing in the product was changed.", fg="red")
        click.echo()
        raise SystemExit(1)

    try:
        valid, rejected = _validated_upgrades(product, pyproject_path, upgrades)
    except upgrade_plan.PinEditError as e:
        click.secho(f"    {e}", fg="red")
        click.secho("  Nothing in the product was changed.", fg="red")
        click.echo()
        raise SystemExit(1)

    if valid and not _apply(valid, product, product_path, pyproject_path, cache_root):
        click.echo()
        raise SystemExit(1)

    if valid:
        _next_steps(valid)
    click.echo()
    if rejected:
        names = ", ".join(
            i.feature.short for i in upgrades if i.feature.name in rejected
        )
        click.secho(
            f"  Not upgraded {names}: the product does not validate with "
            f"{'them' if len(rejected) != 1 else 'it'}, see above. Nothing of "
            f"{'theirs' if len(rejected) != 1 else 'its'} was changed.",
            fg="yellow",
        )
        click.echo()
    if refused:
        names = ", ".join(i.feature.short for i in refused)
        click.secho(f"  Not upgraded {names}, see above.", fg="yellow")
        click.echo()
    if refused or rejected:
        raise SystemExit(1)


cli_command = feature_upgrade
