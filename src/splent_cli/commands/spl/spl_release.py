"""
spl:release, Put together the next release of a product line.

A release says which version of every feature goes with which, and it has
been tested. Products follow it by its number, so they all move together and
nobody chooses versions product by product.
"""

import tomllib
from dataclasses import replace
from pathlib import Path

import click
from splent_framework.utils.product_line import LINE_FILE

from splent_cli.services import (
    context,
    line_matrix,
    line_model,
    line_products,
    line_publish,
    line_release,
    line_sampling,
    marketplace,
    remote,
    spl_store,
    test_lab,
    upgrade_trial,
)
from splent_cli.services.line_release import LineReleaseError
from splent_cli.services.line_sampling import Configuration
from splent_cli.utils.feature_utils import (
    load_product_pyproject,
    normalize_namespace,
    parse_feature_entry,
    read_all_feature_entries,
)
from splent_cli.utils.git import git
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.refs import short_name
from splent_cli.utils.uvl_params import parameter_nodes


class _Candidate:
    """What a release would have, and the features it would have it for."""

    def __init__(self, line, before, products, runtime):
        tree, model = line.tree, line.model
        self.line, self.before, self.runtime = line, before, runtime
        self.package = {n: tree.package(n) for n in model.features}
        self.name_of = {p: n for n, p in self.package.items()}
        self.products = products
        had = {n: f["version"] for n, f in (before or {}).get("features", {}).items()}
        self.newest, self.env, self.org = {}, {}, {}
        for name, package in self.package.items():
            org = tree.attributes[name].get("org") or "splent-io"
            found = marketplace.find_feature(line.index, f"{org}/{package}") or {}
            self.org[name] = normalize_namespace(org)
            self.env[name] = found.get("env")
            version = found.get("version") or had.get(name)
            if version:
                self.newest[name] = version

    def features_of(self, entries) -> list[tuple[str, str | None]]:
        """``(name in the model, version)`` of a product's entries."""
        parsed = (parse_feature_entry(e) for e in entries)
        return [
            (self.name_of[package], version)
            for _, package, version in parsed
            if package in self.name_of
        ]

    def published(self) -> list[tuple[str, str | None, dict]]:
        """The products of the line in the marketplace, with the release each
        one follows and its versions."""
        return [
            (
                p["name"],
                p["spl"].get("release"),
                {
                    self.name_of[f["package"]]: f.get("version")
                    for f in p["features"]
                    if f["package"] in self.name_of
                },
            )
            for p in self.line.index.get("products", [])
            if (p.get("spl") or {}).get("name") == self.line.pin.name
        ]

    def followers(self) -> dict[str, list]:
        """The published products that follow the line, by name."""
        return {
            name: [(f, None) for f in versions]
            for name, release, versions in self.published()
            if release
        }

    def unused(self) -> list[str]:
        """The features a product can choose and none has."""
        used = {n for fs in self.products.values() for n, _ in fs}
        for _, _, versions in self.published():
            used |= versions.keys()
        always, _ = line_release.always_and_needs(self.line.model)
        return sorted(set(self.package) - used - always)

    def apart(self) -> list[str]:
        """The published products that are not at the release of the line."""
        if not self.before:
            return []
        now, had = self.before["line"]["version"], self.before["features"]
        rows = []
        for name, release, versions in self.published():
            if not release:
                rows.append(f"{name} follows no release")
            elif release != now:
                rows.append(f"{name} is at {release}")
            else:
                own = [
                    f"{f} {v}"
                    for f, v in sorted(versions.items())
                    if v and v != had.get(f, {}).get("version")
                ]
                if own:
                    rows.append(f"{name} has its own {', '.join(own)}")
        return rows

    def release(self, version: str, versions: dict[str, str]) -> dict:
        orders = (
            [list(self.before["features"])]
            if self.before
            else [[n for n, _ in f] for f in self.products.values()]
        )
        pin = self.line.pin
        return line_release.build(
            pin.name,
            version,
            self.line.model,
            {n: f"{self.org[n]}/{p}" for n, p in self.package.items()},
            versions,
            _pin(pin),
            self.runtime,
            orders,
            self.env,
        )


def _models(line, candidate, workspace) -> line_model.AtVersions | None:
    """The models the features of the line publish. None for a line whose
    model is not in its folder."""
    path = spl_store.source_uvl(workspace, line.pin.name)
    if path is None:
        return None
    published = {}
    for name, package in candidate.package.items():
        ref = f"{candidate.org[name].replace('_', '-')}/{package}"
        found = marketplace.find_feature(line.index, ref) or {}
        if found.get("uvl"):
            published[name] = (found["version"], found["uvl"])
    params = marketplace.index_params(line.index.get("features", []))
    return line_model.AtVersions(line_model.Sources.read(path), published, params)


def _wait_for_a_person(models, candidate, before) -> list:
    """Keep back the upgrades that change a model the line has. Publishing the model of a line gives it a DOI for good, and the CI
    does not do that by itself."""
    kept = []
    for name in models.moved(candidate.newest):
        had = before["features"].get(name, {}).get("version")
        new = candidate.newest[name]
        if name in models.had.models and had and had != new:
            candidate.newest[name] = had
            kept.append(line_release.Upgrade(name, had, new))
    return kept


def _check_products(uvl_path, had_path, products, data, line) -> None:
    """Stop when a product of the line is one the model no longer allows."""
    if not parameter_nodes(line.tree):
        return  # Only its features matter, and _configurations saw them.
    params = marketplace.index_params(line.index.get("features", []))
    entries = {p["name"]: p for p in line.index.get("products", [])}
    broken, unread = [], []
    for name, features in products.items():
        if name in data:
            config = line_products.config_of(data[name])
        else:
            config = line_products.published_config(entries.get(name, {}))
        if config is None:
            unread.append(name)
            continue
        chosen = [n for n, _ in features]
        reasons = line_products.broken_rules(uvl_path, chosen, params, config)
        if reasons and uvl_path != had_path:
            old = line_products.broken_rules(had_path, chosen, params, config)
            reasons = [r for r in reasons if r not in old]
        elif reasons:
            _show(f"{name} is not valid today either", reasons, "yellow")
            continue
        broken += [f"{name}: {reason}" for reason in reasons]
    _show("Settings that could not be read, not checked", unread, "yellow")
    if broken:
        raise click.ClickException(
            "The model would not allow products of the line.\n  " + "\n  ".join(broken)
        )


def _publish_model(ctx, line, models, new, folder) -> dict:
    """Write the model NEW in the folder of the line and publish it. The pin
    the release has then. The folder goes back to what it had when it is not
    published."""
    from splent_cli.commands.spl.spl_publish import cli_command as spl_publish

    name = line.pin.name
    click.echo()
    click.echo(f"  The model of {name} changes, and the release names it by its DOI.")
    new.replace_in(folder, models.had)
    try:
        click.confirm("  Publish it? A DOI is for good", abort=True)
        ctx.invoke(spl_publish, spl_name=name, registry_option=None, dry_run=False)
    except BaseException:
        models.had.replace_in(folder, new)
        raise
    return _pin(spl_store.read_pin(str(Path(folder).parent), name))


def _pin(pin) -> dict:
    return {
        key: value
        for key in ("mirror", "doi", "concept_doi", "version", "file")
        if (value := getattr(pin, key)) is not None
    }


def _configurations(line, products) -> list[Configuration]:
    """Every pair of choices the model allows, and the products there are."""
    found = line_sampling.sample(line.model).configurations
    for name, features in products.items():
        chosen = frozenset(n for n, _ in features)
        clash = line_release.problems(line.model, set(chosen))
        if clash:
            raise click.ClickException(f"The model does not allow {name}: {clash}.")
        if Configuration(chosen) not in found:
            found.append(Configuration(chosen))
    return found


class _Tester:
    """Runs configurations at the versions of a candidate."""

    def __init__(self, line, packages, lab, jobs, uvl_at):
        self.line, self.packages, self.lab = line, packages, lab
        #: The model of the line at some versions, whole.
        self.uvl_at = uvl_at
        self.jobs = test_lab.test_jobs(jobs)
        #: The tests that failed and passed when they ran again.
        self.unsteady = set()

    def failing_twice(self, configurations, versions) -> dict[int, set]:
        """What :meth:`failing` finds and finds again. A test that fails once
        says nothing about the versions."""
        first = self.failing(configurations, versions)
        if not first:
            return {}
        hit = sorted(first)
        click.echo(f"  {len(hit)} failed. Testing again to be sure")
        second = self.failing([configurations[n] for n in hit], versions)
        again = {hit[i]: tests for i, tests in second.items()}
        for n in hit:
            self.unsteady |= first[n] - again.get(n, set())
        return again

    def failing(self, configurations, versions) -> dict[int, set]:
        """What fails in each configuration that does, by its position."""
        line = replace(
            self.line,
            versions={self.packages[n]: v for n, v in versions.items()},
            uvl=self.uvl_at(versions),
        )
        trials = [
            line_matrix.trial(line, c, ("unit", "integration", "functional"), self.jobs)
            for c in configurations
        ]
        done = 0

        def say(result):
            nonlocal done
            done += 1
            if not result.error and not result.missing:
                state = "pass" if result.ok else "FAIL"
                click.secho(f"  {done}/{len(trials)}  {state}", dim=result.ok)

        found = {}
        for number, result in enumerate(self.lab.run_all(trials, say)):
            if result.error or result.missing:
                raise click.ClickException(
                    "A configuration could not be tested, so nothing is released: "
                    f"{result.error or '; '.join(result.missing)}. Log in {result.log}"
                )
            if not result.ok:
                said = line_matrix.outcomes(result)
                found[number] = {key for key, (ok, _) in said.items() if not ok}
        return found


def _largest(tester, configurations, had, changed, failing):
    """The upgrades that stay out, each with the tests it breaks. None when
    the upgrades are not what fails."""
    hit = sorted(failing)
    some = [configurations[n] for n in hit]
    known = tester.failing(some, had)
    broken = {i for i, n in enumerate(hit) if failing[n] - known.get(i, set())}
    if not broken:
        return None
    some = [some[i] for i in sorted(broken)]
    known = {k: known.get(i, set()) for k, i in enumerate(sorted(broken))}
    new = {
        frozenset(u.name for u in changed): set().union(
            *(failing[hit[i]] - known[k] for k, i in enumerate(sorted(broken)))
        )
    }

    def passes(upgrades) -> bool:
        versions = {**had, **{u.name: u.new for u in upgrades}}
        found = tester.failing(some, versions)
        breaks = set().union(*(keys - known[n] for n, keys in found.items()))
        new[frozenset(u.name for u in upgrades)] = breaks
        return not breaks

    tries = upgrade_trial.Tries(passes)
    tries.remember(changed, False)
    points_at = upgrade_trial.suspects(
        changed, {short_name(k[0]) for keys in failing.values() for k in keys if k[0]}
    )
    ordered = upgrade_trial.dependency_order(changed, last=points_at)

    def say(group, ok, _candidate=None):
        said = ", ".join(f"{u.name} {u.new}" for u in group)
        click.secho(f"  {'good' if ok else 'bad '}  {said}", fg=None if ok else "red")

    kept, alone = upgrade_trial.largest_passing(ordered, tries, on_step=say)
    # The search blames by elimination too, so each one is tested by itself
    # on top of what goes in before it stays out.
    click.echo("  Testing again what would stay out")
    left = []
    for upgrade in alone:
        candidate = [*kept, upgrade]
        ok = passes(candidate)
        say([upgrade], ok)
        if ok:
            kept = candidate
        else:
            left.append((upgrade, _names(new[frozenset(u.name for u in candidate)])))
    return left


def _names(tests) -> list[str]:
    return sorted({" ".join(filter(None, key)) for key in tests})


def _repository(folder) -> remote.Repository | None:
    """Where the line is published, for the products that follow it."""
    found = git(folder, "remote", "get-url", "origin")
    return remote.from_url(found.stdout.strip()) if found.returncode == 0 else None


def _show(title, rows, colour=None) -> None:
    if rows:
        click.echo()
        click.secho(f"  {title}", bold=True)
        for row in rows:
            click.secho(f"    {row}", fg=colour)


@click.command("spl:release", short_help="Put together the next release of a line.")
@click.argument("spl_name")
@click.option(
    "--from",
    "sources",
    multiple=True,
    metavar="PRODUCT",
    help="Start the line at the versions PRODUCT has. Only for its first release. "
    "Can be repeated.",
)
@click.option("--list", "only_list", is_flag=True, help="Show it and test nothing.")
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=None,
    help="Configurations at a time, as in spl:test.",
)
@click.option(
    "--publish",
    is_flag=True,
    help="Publish it when it passes, and leave an issue with what does not. "
    "For the CI of the line.",
)
@click.option(
    "--retry",
    is_flag=True,
    help="With --publish, test again what was tested already.",
)
def spl_release(spl_name, sources, only_list, jobs, publish, retry):
    """Put together the next release of SPL_NAME and write it in its folder.

    \b
    The release has the newest version of every feature that passes. The sample
    of spl:test and the products of the line, published or in the workspace,
    are derived with them and tested. When something breaks, the upgrade that
    breaks it stays at the version it had and the others go in. What fails is
    tested again first, so a test that fails once keeps nothing out.

    \b
    It also says which features no product has and which products are not at
    the release of the line.

    \b
    The number follows from what changes. Fixes give a patch, something new a
    minor, and a feature that goes or changes its major a major.

    \b
    Nothing is published without --publish. The release is a file,
    splent.line.toml, to review, commit and tag.

    \b
    With --publish it commits it, tags it and pushes both, except a major,
    which a person reviews. The upgrades that stay out are in an issue of the
    repository of the line, with the tests they break, and are not tested
    again until something newer is published or a week goes by.

    \b
    A feature may publish its own model (feature.uvl). The line keeps a copy
    of the one of the version it takes, in models/, and the rules that join
    what one feature asks with what another gives. The release stops when a
    product of the line would not be valid, with the rule and the values.
    When the model changes it is published first, once you say so, and with
    --publish that upgrade waits for a person.

    \b
    Examples:
        splent spl:release wiki_spl --from first_wiki --from second_wiki
        splent spl:release wiki_spl --list
        splent spl:release wiki_spl
    """
    if retry and not publish:
        raise click.UsageError("--retry goes with --publish.")
    if publish and (sources or only_list):
        raise click.UsageError("--publish does not go with --from or --list.")
    try:
        _release(spl_name, sources, only_list, jobs, publish, retry)
    except LineReleaseError as e:
        raise click.ClickException(str(e)) from e


def _release(spl_name, sources, only_list, jobs, publish, retry) -> None:
    workspace = context.workspace()
    folder = spl_store.working_copy(workspace, spl_name)
    if folder is None:
        raise click.ClickException(
            f"There is no working copy of {spl_name} in {workspace}. "
            "A release is written in the folder of the line, so clone it first."
        )
    if publish:
        line_publish.catch_up(folder)
    path = Path(folder) / LINE_FILE
    before = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if before and sources:
        raise click.UsageError(
            f"--from is for the first release, and {spl_name} is at "
            f"{before['line']['version']}."
        )
    line = line_matrix.load(workspace, spl_name, line_matrix.index_for(workspace))
    names = sources or [p for p, _ in spl_store.products_pinning(workspace, spl_name)]
    data = {n: load_product_pyproject(str(workspace / n)) for n in names}

    from splent_cli.commands.product.product_build import RUNTIME_DEFAULTS, runtime_pins

    # The framework and the CLI of the release are the ones it is tested with.
    runtime = {
        **RUNTIME_DEFAULTS,
        **(before or {}).get("runtime", {}),
        **runtime_pins(str(workspace)),
    }
    candidate = _Candidate(line, before, {}, runtime)
    products = {
        n: candidate.features_of(read_all_feature_entries(d)) for n, d in data.items()
    }
    if not sources:
        products = {**candidate.followers(), **products}
    candidate.products = products

    models, held = _models(line, candidate, workspace), []
    if models and publish:
        held = _wait_for_a_person(models, candidate, before) if before else []
        models = None

    versions = dict(candidate.newest)
    if sources:
        pinned = {n: [(f, v) for f, v in fs if v] for n, fs in products.items()}
        versions.update(line_release.shared_by(pinned))
    had_path = models.had.whole() if models else None
    moved = models.moved(versions) if models else []
    if models and models.at(versions) != models.had:
        line = line_matrix.load(
            workspace, spl_name, line.index, sources=models.at(versions)
        )
        candidate.line = line

    def uvl_at(some_versions) -> str:
        if models is None:
            return line.uvl
        return Path(models.at(some_versions).whole()).read_text(encoding="utf-8")

    configurations = _configurations(line, products)
    if models:
        now = models.at(versions).whole()
        _check_products(now, had_path, products, data, line)
    release = candidate.release("1.0.0", versions)
    repository = _repository(folder)
    publisher = None
    if publish:
        if repository is None:
            raise click.ClickException(f"{folder} has no origin to publish it in.")
        publisher = line_publish.Publisher(spl_name, folder, repository, release)
    click.echo()
    click.secho(f"  spl:release  {spl_name}", bold=True)
    _show("In no product", candidate.unused(), "yellow")
    _show("Not at the release of the line", candidate.apart(), "yellow")
    _show(
        "Changes its model, so it waits for a person",
        [f"{u.name} {u.old} -> {u.new}" for u in held],
        "yellow",
    )
    _show("Models it takes", moved)
    if before:
        changed = line_release.changes(before, release)
        if not changed and not moved:
            if not held:
                click.echo(
                    f"\n  {before['line']['version']} has the newest of everything."
                )
            if publisher and not held:
                publisher.nothing_held()
            elif publisher and (retry or not publisher.tried_on()):
                publisher.holds([], held)
            return
        _show("Upgrades", [f"{u.name} {u.old} -> {u.new}" for u in changed.upgrades])
        _show(
            "New", [f"{n} {release['features'][n]['version']}" for n in changed.added]
        )
        _show("Gone", changed.removed)
    else:
        rows = [f"{n} {f['version']}" for n, f in release["features"].items()]
        _show("First release", rows)
    click.echo()
    click.echo(
        f"  {len(configurations)} configurations to test"
        + (f", {', '.join(products)} among them" if products else "")
    )
    if only_list:
        return
    if publisher and not retry and (when := publisher.tried_on()):
        click.echo(
            f"  This was tested on {when}, and nothing newer is published since. "
            "--retry tests it again."
        )
        return

    jobs = min(jobs or test_lab.default_jobs(), len(configurations))
    logs = test_lab.log_dir(workspace, "spl_release", spl_name)
    click.secho(f"  Logs in {logs}", dim=True)
    left = []
    with test_lab.Lab(logs, jobs) as lab:
        tester = _Tester(line, candidate.package, lab, jobs, uvl_at)
        failing = tester.failing_twice(configurations, versions)
        if failing and before and changed.upgrades:
            had = {
                n: before["features"].get(n, {}).get("version") or v
                for n, v in versions.items()
            }
            click.echo(
                f"  Something breaks. Bisecting {len(changed.upgrades)} upgrades"
            )
            left = _largest(tester, configurations, had, changed.upgrades, failing)
            if left is not None:
                versions.update({u.name: u.old for u, _ in left})
                release = candidate.release("1.0.0", versions)
                failing = tester.failing_twice(configurations, versions)
    _show("Passed the second time", _names(tester.unsteady), "yellow")
    if failing:
        tests = _names(k for ks in failing.values() for k in ks)
        _show("Still fails", tests[:10], "red")
        click.echo()
        if publisher:
            publisher.fails(tests, len(failing), len(configurations))
            return
        raise click.ClickException(
            f"{len(failing)} of {len(configurations)} configurations fail, and leaving "
            f"upgrades out does not fix them. Nothing was written. Logs in {logs}"
        )
    model = models.at(versions) if models else None
    moves = model is not None and model != models.had
    if left and moves:
        _check_products(model.whole(), had_path, products, data, line)
    if before:
        changed = line_release.changes(before, release)
        _show(
            "Left out",
            [f"{u.name} {u.new}, stays at {u.old}" for u, _ in left],
            "yellow",
        )
        if not changed and not moves:
            click.echo("\n  Nothing else changes, so there is no new release.")
            if publisher:
                publisher.holds(left, held)
            return
        number = line_release.next_version(before["line"]["version"], changed.bump)
        release["line"]["version"] = number
    number = release["line"]["version"]
    if moves:
        ctx = click.get_current_context()
        release["model"] = _publish_model(ctx, line, models, model, folder)
    if repository:
        release["line"]["repository"] = repository.ref
    atomic_write(str(path), line_release.render(release))
    if publisher:
        by_itself = bool(before) and changed.bump != "major"
        if publisher.publish(number, by_itself=by_itself):
            publisher.holds(left, held)
        return
    click.echo()
    click.secho(f"  {spl_name} {number} is ready in {path}", fg="green", bold=True)
    if before and changed.bump == "major":
        click.secho(
            "  Products may need something by hand. Say what in the message.",
            fg="yellow",
        )
    click.echo("  Every configuration passes. Review it, commit it and tag it:")
    files = " ".join(
        [LINE_FILE]
        + (
            [model.name, line_model.FOLDER, spl_store.METADATA_FILENAME]
            if moves
            else []
        )
    )
    click.secho(
        f"    cd {folder}\n    git add {files}\n"
        f"    git commit -m 'Release {number}'\n    git tag v{number}",
        fg="cyan",
    )


cli_command = spl_release
