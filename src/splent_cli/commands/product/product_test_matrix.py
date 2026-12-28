"""
product:test-matrix, Test a sample of the configurations of a product line.

product:validate proves that a configuration satisfies the model. This
derives a sample of the configurations the model allows, runs their tests,
and says which feature a failure depends on, which is what no reading of
the model finds: a dependency nobody declared, or two features that work
apart and not together.
"""

import json
import math
import time

import click

from splent_cli.services import context, failure_causes, line_matrix, line_sampling
from splent_cli.services import line_statistics, test_lab

LEVELS = ("unit", "integration", "functional")
_MARK = {"pass": "green", "FAIL": "red", "skip": "bright_black", "-": "bright_black"}


def _line_of(name: str | None) -> str:
    """The line to test: the one named, else the active product's."""
    if name:
        return name
    if not context.active_app():
        raise click.UsageError(
            "Name the line, such as splent product:test-matrix sample_splent_spl, "
            "or select a product to test its line."
        )
    from splent_cli.utils.feature_utils import load_product_pyproject

    data = load_product_pyproject(str(context.workspace() / context.require_app()))
    spl = data.get("tool", {}).get("splent", {}).get("spl")
    if not spl:
        raise click.ClickException("The active product names no product line.")
    return spl


def _seconds(value: float) -> str:
    return (
        f"{int(value // 60)}m{int(value % 60):02d}s" if value >= 60 else f"{value:.0f}s"
    )


def _percent(share: float, *, up: bool) -> str:
    """A part of the line, rounded to the side that does not promise more
    than the sample says."""
    if share in (0, 1):
        return f"{share:.0%}"
    side = math.ceil if up else math.floor
    return f"{side(1000 * share) / 10:.1f}%"


def _estimate(sample, results, confidence) -> dict | None:
    """The part of the line that fails, from a uniform sample of it."""
    tested = [r for r in results if not (r.error or r.missing)]
    if not tested or not sample.total:
        return None
    failed = sum(not r.ok for r in tested)
    fewest, most = line_statistics.failing_products(
        sample.total, len(tested), failed, confidence / 100
    )
    return {
        "confidence": confidence,
        "tested": len(tested),
        "failed": failed,
        "from": fewest / sample.total,
        "to": most / sample.total,
    }


def _print_estimate(estimate, including, total) -> None:
    of = "the products" + (f" with {including}" if including else " of the line")
    low, high = estimate["from"], estimate["to"]
    sure = f"with {estimate['confidence']:g}% confidence"
    if estimate["tested"] == total:
        text = f"Every one of {of} was tested, and {_percent(low, up=False)} fail."
    elif not estimate["failed"]:
        text = f"None failed. At most {_percent(high, up=True)} of {of} fail, {sure}."
    elif estimate["failed"] == estimate["tested"]:
        text = f"All failed. At least {_percent(low, up=False)} of {of} fail, {sure}."
    else:
        text = f"Between {_percent(low, up=False)} and {_percent(high, up=True)} of {of} fail, {sure}."
    click.echo()
    click.secho(f"  {text}", bold=True)


def _print_sample(sample, core, strategy, confidence) -> None:
    total = f" of {sample.total:,}" if sample.total else ""
    size = len(sample.configurations)
    how = "uniform random" if strategy == "random" else strategy
    click.echo(f"  {size} configurations{total}, {how}")
    if strategy == "random" and sample.total and size < sample.total:
        _, most = line_statistics.failing_products(
            sample.total, size, 0, confidence / 100
        )
        click.echo(
            f"  Finds a failure that affects {_percent((most + 1) / sample.total, up=True)} of "
            f"the products or more, with {confidence:g}% confidence"
        )
    if sample.pairs:
        click.echo(
            f"  {sample.covered:,} of the {sample.pairs:,} pairs of choices "
            f"({sample.coverage:.0%})"
        )
    click.echo(f"  Every configuration has {', '.join(core) or 'nothing in common'}")
    click.echo()


def _extra(configuration, choices) -> str:
    """What a configuration has besides what they all have, by what it lacks
    when that is shorter."""
    present = [f for f in choices if f in configuration.features]
    absent = [f for f in choices if f not in configuration.features]
    if absent and len(present) > 2 * len(absent):
        return f"all but {', '.join(absent)}"
    return ", ".join(present) or "nothing else"


def _states(result) -> list[str]:
    """What the table says of a run, one state per level."""
    return [result.level(level) for level in LEVELS]


def _row(number: int, extra: str, result) -> None:
    index = click.style(f"  {number:<4}", fg="bright_black")
    if result is None:
        click.echo(f"{index}{extra}")
        return
    line = index + "".join(
        click.style(f"{state:<7}", fg=_MARK[state]) for state in _states(result)
    )
    line += click.style(f"{_seconds(result.seconds):<8}", fg="bright_black")
    click.echo(line + extra)
    stopped = result.failed_step
    note = ""
    if result.error:
        note = f"not tested, {result.error}"
    elif result.missing:
        note = f"not tested, {'; '.join(result.missing)}"
    elif stopped:
        note = f"{stopped['name']} failed, {stopped['why']}"
    if note:
        click.secho(f"      {note}", fg="yellow" if not stopped else "red")


def _print_failure(failure, numbers) -> None:
    what = (
        f"{failure.feature}, {len(failure.tests)} {failure.where} test(s)"
        if failure.feature
        else f"the product does not get past {failure.where}"
        if failure.where in ("derive", "resolve", "validate", "install", "migrate")
        else f"{failure.where} of the product"
    )
    click.secho(f"  {what}", fg="red", bold=True)
    for test, why in list(failure.tests.items())[:3]:
        if test != failure.where:
            click.echo(f"    {test}")
        if why:
            click.secho(f"      {why}", fg="bright_black")
    if len(failure.tests) > 3:
        click.secho(f"    and {len(failure.tests) - 3} more", fg="bright_black")

    where = ", ".join(str(numbers[n]) for n in failure.failing)
    if failure.everywhere:
        click.echo(
            "    Fails in every configuration it ran in, so no choice of features "
            "explains it."
        )
        return
    if failure.confirmed:
        cause = failure.confirmed
        click.secho(
            f"    Fails {failure_causes.describe(cause)}. Confirmed: configuration "
            f"{where} passes with that one choice changed."
            if len(failure.failing) == 1
            else f"    Fails {failure_causes.describe(cause)}, in {where}. Confirmed: "
            "one of them passes with that one choice changed.",
            bold=True,
        )
    elif failure.causes:
        options = ", or ".join(failure_causes.describe(c) for c in failure.causes[:3])
        click.echo(f"    Fails in {where}. What they share: {options}.")
        cause = failure.causes[0] if len(failure.causes) == 1 else None
    elif failure.either:
        options = ", or ".join(f"with {x} or with {y}" for x, y in failure.either[:3])
        click.echo(
            f"    Fails in {where}. What they share: {options}. Either one is enough."
        )
        cause = None
    else:
        click.echo(f"    Fails in {where}. No one or two features explain it.")
        cause = None
    if cause:
        click.echo(
            "    Make it work there, or leave those configurations out of the line:"
        )
        click.secho(
            f"      {failure_causes.constraint(failure.feature, cause)}", fg="cyan"
        )


def _as_json(name, sample, core, results, found, estimate=None) -> str:
    def literals(cause):
        return [{"feature": n, "present": p} for n, p in cause]

    return json.dumps(
        {
            "spl": name,
            "total": sample.total,
            "pairs": {"possible": sample.pairs, "covered": sample.covered},
            "core": core,
            "estimate": estimate,
            "configurations": [
                {
                    "features": sorted(c.features),
                    **(
                        {}
                        if r is None
                        else {
                            "ok": r.ok,
                            "tested": r.tested,
                            "levels": dict(zip(LEVELS, _states(r))),
                            "steps": r.steps,
                            "failed": r.failures,
                            "missing": r.missing,
                            "error": r.error,
                            "seconds": round(r.seconds, 1),
                            "log": str(r.log or ""),
                        }
                    ),
                }
                for c, r in zip(
                    sample.configurations,
                    results or [None] * len(sample.configurations),
                )
            ],
            "failures": [
                {
                    "feature": f.feature,
                    "where": f.where,
                    "tests": f.tests,
                    "failing": [n + 1 for n in f.failing],
                    "passing": [n + 1 for n in f.passing],
                    "causes": [literals(c) for c in f.causes],
                    "either": [list(pair) for pair in f.either],
                    "confirmed": literals(f.confirmed) if f.confirmed else None,
                    "constraint": failure_causes.constraint(f.feature, f.confirmed)
                    if f.confirmed
                    else None,
                }
                for f in found
            ],
        },
        indent=2,
    )


@click.command(
    "product:test-matrix",
    short_help="Test a sample of the configurations of a product line.",
)
@click.argument("spl_name", required=False)
@click.option(
    "--strategy",
    type=click.Choice(line_sampling.STRATEGIES),
    default="pairwise",
    show_default=True,
    help="pairwise has every possible pair of choices at least once. random takes "
    "every product with the same probability, and says what part of the line fails.",
)
@click.option(
    "--max",
    "limit",
    type=click.IntRange(min=1),
    default=None,
    help="At most this many configurations. Without it, all the pairwise "
    f"sample needs, {line_sampling.ALL_LIMIT} for all and "
    f"{line_sampling.RANDOM_SIZE} for random.",
)
@click.option(
    "--failing",
    type=click.FloatRange(min=0.1, max=100),
    default=None,
    metavar="PERCENT",
    help="With --strategy random, take the products needed to find a failure "
    "that affects this part of the line or more.",
)
@click.option(
    "--confidence",
    type=click.FloatRange(min=50, max=100, max_open=True),
    default=95,
    show_default=True,
    metavar="PERCENT",
    help="How sure --failing and the estimate of --strategy random are.",
)
@click.option(
    "--level",
    "levels",
    multiple=True,
    type=click.Choice(LEVELS),
    help="Run this level only. Can be repeated. Default, the three.",
)
@click.option(
    "--feature",
    "including",
    default=None,
    help="Only configurations that have this feature.",
)
@click.option(
    "--with",
    "with_features",
    multiple=True,
    metavar="FEATURE",
    help="Test your working copy of FEATURE instead of its release. Can be repeated.",
)
@click.option(
    "-j",
    "--jobs",
    type=click.IntRange(min=1),
    default=None,
    help="Configurations at a time. Default, one for every eight CPUs, up to 4, "
    "while they fit in memory.",
)
@click.option("--seed", type=int, default=0, help="For --strategy random.")
@click.option(
    "--list", "only_list", is_flag=True, help="Show the sample and test nothing."
)
@click.option(
    "--no-confirm",
    is_flag=True,
    help="Leave out the extra runs that confirm what a failure depends on.",
)
@click.option("--json", "as_json", is_flag=True, help="Print the result as JSON.")
def product_test_matrix(
    spl_name,
    strategy,
    limit,
    failing,
    confidence,
    levels,
    including,
    with_features,
    jobs,
    seed,
    only_list,
    no_confirm,
    as_json,
):
    """Derive a sample of the configurations of SPL_NAME and run their tests.

    \b
    Without SPL_NAME, the line of the active product. The sample comes from
    the line's model, and by default holds every pair of choices the model
    allows. Each configuration is a new product with the newest release of
    its features, put together in containers of its own and deleted
    afterwards. Your workspace and your products are not touched.

    \b
    Each configuration is resolved, validated, installed and migrated on an
    empty database, then its features' tests run. A failure is compared with
    the configurations that pass, to find the feature it depends on, and
    another run with that one choice changed confirms it.

    \b
    With --strategy random every product is as likely as any other, so the
    result is an estimate of the whole line: what part of it fails, and with
    what margin.

    \b
    Examples:
        splent product:test-matrix sample_splent_spl
        splent product:test-matrix sample_splent_spl --list
        splent product:test-matrix cms_spl --max 10 --level integration
        splent product:test-matrix cms_spl --strategy random --failing 5
        splent product:test-matrix --feature notes --with notes
    """
    given = click.get_current_context().get_parameter_source("confidence")
    if strategy != "random" and (failing or given.name != "DEFAULT"):
        raise click.UsageError("--failing and --confidence go with --strategy random.")
    if failing and limit:
        raise click.UsageError(
            "--failing works out how many products to test, and --max sets it. "
            "Give one of the two."
        )
    workspace = context.workspace()
    name = _line_of(spl_name)
    say = (lambda *a, **k: None) if as_json else click.secho

    index = line_matrix.index_for(workspace)
    line = line_matrix.load(
        workspace, name, index, line_matrix.working_copies(workspace, with_features)
    )
    if including:
        including = including.removeprefix("splent_feature_")
    if failing:
        limit = line_statistics.size_to_find(
            line_sampling.within(line.model, including).products(),
            failing / 100,
            confidence / 100,
        )
    sample = line_sampling.sample(
        line.model, strategy, limit, seed=seed, including=including
    )
    configurations = sample.configurations
    choices = line.model.optional()
    core = [
        f
        for f in line.model.features
        if f not in choices and line.model.allows([(f, True)])
    ]
    extras = [_extra(c, choices) for c in configurations]

    say("")
    say(f"  product:test-matrix  {name}", bold=True)
    if not as_json:
        _print_sample(sample, core, strategy, confidence)
    if only_list:
        if as_json:
            click.echo(_as_json(name, sample, core, None, []))
            return
        for number, extra in enumerate(extras, 1):
            _row(number, extra, None)
        click.echo()
        return

    jobs = min(jobs or test_lab.default_jobs(), len(configurations))
    inner = test_lab.test_jobs(jobs)
    trials = [line_matrix.trial(line, c, levels, inner) for c in configurations]
    logs = test_lab.log_dir(workspace, "test_matrix", name)
    started = time.monotonic()
    say(f"  Preparing the lab, then {jobs} configuration(s) at a time", dim=True)
    say(f"  Logs in {logs}", dim=True)
    with test_lab.Lab(logs, jobs) as lab:
        say("")
        say(
            f"  {'#':<4}{'Unit':<7}{'Integ':<7}{'Func':<7}{'Time':<8}Features", dim=True
        )
        numbers = {id(t): n for n, t in enumerate(trials)}

        def done(result):
            number = numbers[id(result.trial)]
            if not as_json:
                _row(number + 1, extras[number], result)

        results = lab.run_all(trials, done)
        found = line_matrix.failures(results, configurations, choices)
        if found and not no_confirm:
            say("")
            line_matrix.confirm(
                line,
                found,
                configurations,
                levels,
                inner,
                lab,
                lambda text: say(f"  {text}", dim=True),
            )

    passed = sum(r.ok for r in results)
    untested = sum(bool(r.error or r.missing) for r in results)
    failed = len(results) - passed - untested
    estimate = _estimate(sample, results, confidence) if strategy == "random" else None
    if as_json:
        click.echo(_as_json(name, sample, core, results, found, estimate))
    else:
        if found:
            click.echo()
            click.secho("  What fails", bold=True)
            for failure in found:
                click.echo()
                _print_failure(failure, {n: n + 1 for n in range(len(results))})
        if estimate:
            _print_estimate(estimate, including, sample.total)
        parts = [f"{passed} passed"]
        parts += [f"{failed} failed"] if failed else []
        parts += [f"{untested} not tested"] if untested else []
        click.echo()
        click.secho(
            f"  {', '.join(parts)}, in {_seconds(time.monotonic() - started)}",
            fg="green" if passed == len(results) else "red",
            bold=True,
        )
        click.echo()
    if passed != len(results):
        raise SystemExit(1)


cli_command = product_test_matrix
