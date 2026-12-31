"""
product:validate checks a product in eight phases.

  1. Configuration (UVL). Is the feature selection satisfiable? The
     selection is the product's features, the nodes without a package its
     parameters select (P7, splent_cli.utils.uvl_params) and their
     abstract parents.
  2. Compatibility (contracts). Route, blueprint, model or service collisions?
  3. Dependencies (imports). Does each feature declare what it imports?
  4. Refinement (refiners). Do the refiners collide with each other or with
     their bases, in this product and anywhere else the SPL allows them?
  5. Menus (layout keys). Does every key [tool.splent.layout.menu] names have
     an entry? A warning, an error with --strict. A table the boot refuses
     is an error either way.
  6. Parameters ([tool.splent.config]). Does every key the product sets
     belong to one of its features, and does the value fit what that
     feature declares in [tool.splent.config_schema]? Do the model's
     parameter nodes and the schemas' uvl = true parameters agree? Can
     every periodic job the features declare in [tool.splent.schedule]
     run, and does the product's own table name only jobs that exist?
  7. Frontend (bundles). Does the shell provide, at a version in range,
     what each feature with frontend/ takes from the page? Does each bundle
     match its manifest, ship what its licence allows and no singleton
     another one ships, and load nothing from another origin? Does the
     product approve what each one asks to add to the CSP? What legacy
     features use and load is said (splent_cli.utils.frontend_check).
  8. Security (SQL and XSS sinks). Does any feature build SQL or Markup
     from a variable string, render a template from one, or have a
     template that turns escaping off or runs inline code the CSP refuses
     (splent_cli.services.security_scan)?
"""

import os
import sys

import click

from splent_cli.services import context
from splent_cli.commands.uvl.uvl_utils import (
    read_splent_app as _read_splent_app,
    load_pyproject as _load_pyproject,
    normalize_feature_name as _normalize_feature_name,
    resolve_uvl_path as _resolve_uvl_path,
    list_all_features_from_uvl as _list_all_features_from_uvl,
    write_csvconf_full as _write_csvconf_full,
)
from splent_cli.utils.refs import FEATURE_LIST_KEYS


# ── Phase 1: UVL SAT ────────────────────────────────────────────────


def _infer_parents(uvl_path: str, selected: set[str], tree=None) -> set[str]:
    """The abstract ancestors of the selected nodes, which the selection
    activates.

    Only the ancestors without a package. One with a package is a feature
    the product declares or does not: inferring it hid a product that
    selects orcid and not identities, which the solver passed as
    satisfiable and the app could not load. Left out, the solver sees the
    child without its parent and says the selection is not satisfiable.
    ``tree`` is the model's, when the caller has read it already.
    """
    from splent_cli.commands.uvl.uvl_utils import read_model_tree

    tree = tree or read_model_tree(uvl_path)
    extra = set()
    for feat in selected:
        for parent in tree.ancestors(feat):
            if parent in selected or parent in extra or tree.package(parent):
                break
            extra.add(parent)
    return extra


def _parameter_selection(workspace, data, tree, selected, env) -> dict[str, str]:
    """The nodes the product's parameters select in the model (P7), each
    with what selected it. Only the parameters of the selected features."""
    from splent_cli.utils.uvl_params import parameter_selection

    return parameter_selection(workspace, data, tree, selected, env)


def _parameter_numbers(workspace, data, uvl_path, selected, env=None) -> dict:
    """The values of the model's Integer nodes in the product, by name."""
    from splent_cli.commands.uvl.uvl_utils import read_model_tree
    from splent_cli.utils.uvl_params import parameter_numbers

    tree = read_model_tree(uvl_path)
    env = env or context.resolve_env()
    return parameter_numbers(workspace, data, tree, selected, env)


def _run_sat_check(
    workspace, app_name, data, feature_list, print_config, uvl_path=None
):
    """Run UVL SAT check. Returns (ok, selected, universe, uvl_path).

    The selection is the product's features (or ``feature_list``), the
    nodes its parameters select (splent_cli.utils.uvl_params) and the
    abstract parents of both. ``uvl_path`` is a model to check against
    instead of the product's (product:validate --model).
    """
    from splent_cli.commands.uvl.uvl_utils import read_model_tree

    local_uvl = uvl_path or _resolve_uvl_path(workspace, app_name, data)
    universe, root_name = _list_all_features_from_uvl(local_uvl)
    env = context.resolve_env()

    if feature_list:
        selected = set(f.strip() for f in feature_list.split(",") if f.strip())
        selected.add(root_name)
    else:
        from splent_cli.utils.feature_utils import read_features_from_data

        deps = read_features_from_data(data, env)
        selected = {_normalize_feature_name(d) for d in deps}
        selected.add(root_name)

    unknown = sorted([f for f in selected if f not in universe])
    if unknown:
        raise click.ClickException(
            f"Unknown feature(s) not in UVL: {', '.join(unknown)}"
        )

    tree = read_model_tree(local_uvl)
    selected |= set(_parameter_selection(workspace, data, tree, selected, env))
    selected |= _infer_parents(local_uvl, selected, tree)
    conf_path = _write_csvconf_full(universe, selected)

    try:
        from splent_cli.commands.uvl.uvl_utils import flama_model

        fm = flama_model(local_uvl)
        ok = fm.satisfiable_configuration(
            conf_path,
            full_configuration=False,
            numbers=_parameter_numbers(workspace, data, local_uvl, selected, env),
        )
    finally:
        try:
            os.remove(conf_path)
        except OSError:
            pass

    return ok, selected, universe, local_uvl


def _unsat_reasons(uvl_path, selected, workspace, data) -> list[str]:
    """Why the selection phase 1 checked is not a configuration of the
    model, one line per broken rule (splent_cli.utils.uvl_diagnosis); empty
    when the model cannot be read or none of its rules says."""
    from splent_cli.utils.uvl_diagnosis import why_not

    try:
        numbers = _parameter_numbers(workspace, data, uvl_path, selected)
        return why_not(uvl_path, set(selected), numbers)
    except Exception:  # noqa: BLE001 - the verdict stands without its reasons
        return []


# ── Phase 2: Contract compatibility ──────────────────────────────────


def _run_compat_check(workspace, product_dir, pyproject_path=None):
    """Run contract compatibility check. Returns (findings, errors, warnings).

    ``pyproject_path`` is a candidate pyproject whose features are checked
    instead of the product's (product:validate --pyproject).
    """
    from splent_cli.commands.feature.feature_compat import (
        env_scope_findings,
        naming_findings,
        network_findings,
        run_all_product_check,
    )

    findings = run_all_product_check(
        workspace, product_dir, pyproject_path=pyproject_path
    )
    findings += env_scope_findings(workspace, product_dir, pyproject_path)
    findings += network_findings(workspace, product_dir, pyproject_path)
    findings += naming_findings(workspace, product_dir, pyproject_path)
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    return findings, errors, warnings


# ── Phase 3: Import dependencies ─────────────────────────────────────


def _declared_feature_paths(workspace, product_dir, data) -> dict[str, str]:
    """``{package: path}`` of every feature DATA declares, in every list.

    A pinned entry is that release (the product's link to it, or its cache
    snapshot), an editable one the working copy: what a product with this
    pyproject would load, whatever the product's features/ links hold now.
    """
    from splent_cli.commands.feature.feature_compat import (
        _parse_pyproject_entry,
        product_feature_dir,
    )

    splent = data.get("tool", {}).get("splent", {})
    entries = []
    for key in FEATURE_LIST_KEYS:
        value = splent.get(key, [])
        entries += (
            [e for e in value if isinstance(e, str)] if isinstance(value, list) else []
        )
    paths = {}
    for entry in entries:
        ns, name, version = _parse_pyproject_entry(entry)
        path = product_feature_dir(workspace, product_dir, ns, name, version)
        if path is not None:
            paths[name] = str(path)
    return paths


def _run_deps_check(workspace, product, data=None, uvl_path=None):
    """Run import dependency check. Returns (violations, ok_count).

    Without DATA it reads the product: its model and its features/ links.
    With DATA, a candidate pyproject (product:validate --pyproject), the
    model and the features are the ones that file names, and ``uvl_path``
    a model to check against instead (--model).
    """
    from splent_cli.services.feature_imports import (
        _optional_features,
        _parse_uvl_deps,
        _required_features,
        _resolve_feature_paths,
        _scan_feature_imports,
    )
    from splent_framework.utils.pyproject_reader import PyprojectReader

    product_dir = os.path.join(workspace, product)

    from splent_cli.services import spl_store

    if uvl_path is None and data is not None:
        try:
            uvl_path = _resolve_uvl_path(workspace, product, data)
        except click.ClickException:
            return [], 0
    if uvl_path is None:
        try:
            reader = PyprojectReader.for_product(product_dir)
            if reader.splent_config.get("spl"):
                uvl_path = spl_store.product_uvl(workspace, product, allow_fetch=True)
                if not uvl_path:
                    return [], 0
            else:
                uvl_file = reader.uvl_config.get("file")
                if not uvl_file:
                    return [], 0
                uvl_path = os.path.join(product_dir, "uvl", uvl_file)
        except (FileNotFoundError, RuntimeError):
            return [], 0

    if not os.path.isfile(uvl_path):
        return [], 0

    package_map, allowed_deps = _parse_uvl_deps(uvl_path)
    all_packages = set(package_map.values())
    pkg_to_short = {v: k for k, v in package_map.items()}
    if data is not None:
        feature_paths = _declared_feature_paths(workspace, product_dir, data)
    else:
        feature_paths = _resolve_feature_paths(workspace, product, [])

    violations = []
    ok_count = 0

    for pkg_name in sorted(all_packages):
        short = pkg_to_short.get(pkg_name, pkg_name)
        fpath = feature_paths.get(pkg_name)
        if not fpath:
            continue

        py_imports, tpl_deps = _scan_feature_imports(fpath, pkg_name, all_packages)
        allowed = allowed_deps.get(pkg_name, set())
        # What the feature reaches only when the product has it.
        optional = _optional_features(fpath)
        required = _required_features(fpath)
        all_deps = py_imports | tpl_deps

        if not all_deps:
            ok_count += 1
            continue

        for imp in sorted(all_deps):
            imp_short = pkg_to_short.get(imp, imp)
            if imp in allowed or imp in optional:
                ok_count += 1
            else:
                reverse_allowed = allowed_deps.get(imp, set())
                if pkg_name in reverse_allowed:
                    violations.append(
                        f"{short} imports {imp_short} (INVERTED, UVL says {imp_short} => {short})"
                    )
                elif imp in required:
                    ok_count += 1
                else:
                    violations.append(
                        f"{short} imports {imp_short} (UNDECLARED, not in its contract)"
                    )

    return violations, ok_count


# ── Phase 4: Refinement ──────────────────────────────────────────────


def _refinement_uvl(workspace, app_name, data):
    """The product's UVL model for phases 4 and 6, or None when there is
    none."""
    try:
        return _resolve_uvl_path(workspace, app_name, data)
    except Exception:  # noqa: BLE001 - no model: only the SPL part is skipped
        return None


def _run_refinement_check(workspace, product_dir, data=None, env=None, uvl_path=None):
    """The product part of phase 4. Returns a ProductRefinement.

    The refiners of the features the product loads in ``env`` (SPLENT_ENV,
    else dev) are checked against each other and against their bases with
    the framework's conflict rules, on facts read without importing any
    feature (see splent_cli.utils.refinement_facts). Any declaration error
    or conflict makes ``ok`` False. ``uvl_path`` names the product's model
    (for the load order and the UVL names in the messages); None looks it up,
    "" says there is none.
    """
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.refinement_facts import check_product

    if data is None:
        data = _load_pyproject(os.path.join(product_dir, "pyproject.toml"))
    if uvl_path is None:
        uvl_path = _refinement_uvl(workspace, os.path.basename(product_dir), data)
    entries = read_features_from_data(data, env or context.resolve_env())
    return check_product(workspace, product_dir, entries, uvl_path=uvl_path)


def _run_spl_refinement_check(
    workspace, product_dir, data, uvl_path, env=None, skip=()
):
    """The SPL part of phase 4. Returns an SplRefinement."""
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.refinement_facts import check_spl

    entries = read_features_from_data(data, env or context.resolve_env())
    return check_spl(workspace, product_dir, entries, uvl_path, skip_unchecked=skip)


def _were(names: list[str]) -> tuple[str, str]:
    """("was", "it") for one name, ("were", "them") for several."""
    return ("was", "it") if len(names) == 1 else ("were", "them")


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _report_refinement(check) -> bool:
    """Print the product part of phase 4. Returns True when it passed."""
    from splent_cli.utils.refinement_facts import join_names

    for error in check.errors:
        click.secho(f"     ❌ {error}", fg="red")
    for conflict in check.conflicts:
        click.secho(f"     ❌ [{conflict.code}] {conflict.message}", fg="red")
    if check.ok:
        if check.refiners:
            click.secho(
                "     ✅ No collisions between the refiners of this product "
                f"({_plural(len(check.refiners), 'refiner')})",
                fg="green",
            )
        else:
            click.secho("     ✅ No refiners in this product", fg="green")
    if check.unchecked:
        was, it = _were(check.unchecked)
        click.secho(
            f"     ⚠️  {join_names(check.unchecked)} {was} not checked, there is no "
            f"local copy of {it}",
            fg="yellow",
        )
    return check.ok


def _report_spl_refinement(spl, *, product_collides: bool = False) -> None:
    """Print the SPL part of phase 4 (warnings only, never a failure).

    ``product_collides`` says the product part already reported a pair, so
    the all-clear speaks of the other pairs.
    """
    from splent_cli.utils.refinement_facts import join_names

    for warning in spl.warnings:
        if warning.allowed:
            head = (
                f"The UVL model allows {warning.first} and {warning.second} in "
                f"one product, and they collide. Add {warning.exclusion} to its "
                "constraints."
            )
        else:
            head = (
                f"{warning.first} and {warning.second} collide, and whether the "
                "UVL model allows them in one product could not be checked "
                f"({warning.reason}). If it does, add {warning.exclusion} to its "
                "constraints."
            )
        click.secho(f"     ⚠️  {head}", fg="yellow")
        for conflict in warning.conflicts:
            click.secho(f"         {conflict.message}", fg="yellow")
    if not spl.warnings:
        count = len(spl.refiners)
        if count >= 2:
            other = "other " if product_collides else ""
            message = (
                f"No {other}pair of refiners the UVL model allows together "
                f"collides ({_plural(count, 'refiner')})"
            )
        elif count == 1:
            message = "The SPL has one refiner, so no pair of refiners can collide"
        else:
            message = "The SPL has no refiners"
        click.secho(f"     ✅ {message}", fg="green")
    if spl.unchecked:
        was, it = _were(spl.unchecked)
        click.secho(
            f"     ℹ️  {join_names(spl.unchecked)} {was} not checked across the SPL, "
            f"there is no local copy of {it}",
            fg="bright_black",
        )


# ── Phase 5: Menus ───────────────────────────────────────────────────


def _start_menus_check(product_dir, layout):
    """Start building the app phase 5 reads, in another process, and return
    what menu_keys.run_report will give (a Future), or None when the table
    names no key. Most of phase 5 is waiting for that process, so the
    phases before it run meanwhile."""
    from splent_cli.utils import background, menu_keys

    if not (layout["hide"] or layout["order"]):
        return None
    product = os.path.basename(product_dir)
    return background.start(menu_keys.run_report, product, layout)


def _run_menus_check(workspace, product_dir, data, layout, started=None):
    """Phase 5, for the parsed [tool.splent.layout.menu]. Returns a
    menu_keys.MenuCheck. ``started`` is what _start_menus_check returned.

    A product whose table names no key passes without its app being built.
    Raises menu_keys.Unavailable when the app could not be built to check
    the keys it names.
    """
    from splent_cli.utils import menu_keys

    if not (layout["hide"] or layout["order"]):
        return menu_keys.MenuCheck(hide=[], order=[])
    product = os.path.basename(product_dir)
    if started is not None:
        report, container = started.result()
    else:
        report, container = menu_keys.run_report(product, layout)
    if not report.get("ok"):
        raise menu_keys.Unavailable(_menus_unavailable(report, product))
    return menu_keys.classify(report, data, workspace, product_dir, container)


def _menus_unavailable(report: dict, product: str) -> str:
    """Why collect() could not build the app, as phase 5 says it."""
    from splent_cli.services import web_container

    missing = report.get("missing")
    if not missing:
        return f"the app could not be built: {report.get('error')}"
    reason = f"the app could not be built, its features need {missing}"
    if web_container.is_product_container():
        return reason
    return (
        f"{reason}, which {product}'s image installs and this environment does "
        "not. With the product up (splent product:up --dev) the check runs in "
        "its web container"
    )


def _report_menus(menus, strict: bool) -> bool:
    """Print phase 5. Returns True when it passed.

    A key with no entry is a warning, and an error with ``strict``, and so
    is one that was not checked because a feature that may register it has
    no local copy. A key with entries in one environment alone is what
    features_dev or features_prod declares, and is said, never counted
    against the product.
    """
    from splent_cli.utils.menu_keys import ENVIRONMENTS
    from splent_cli.utils.refinement_facts import join_names

    if menus.container:
        click.secho(
            f"     ℹ️  Checked in {menus.container}, where the product's features "
            "are installed",
            fg="bright_black",
        )
    for env in ENVIRONMENTS:
        keys = sorted(k for k, (envs, _) in menus.env_only.items() if envs == [env])
        if not keys:
            continue
        features = sorted({f for k in keys for f in menus.env_only[k][1]})
        verb = "has an entry" if len(keys) == 1 else "have entries"
        click.secho(
            f"     ℹ️  {join_names(keys)} {verb} in {env} only, from "
            f"{join_names(features)} (features_{env})",
            fg="bright_black",
        )

    def named(key: str) -> str:
        options = " and ".join(
            name
            for name, keys in (("hide", menus.hide), ("order", menus.order))
            if key in keys
        )
        return f"{key} ({options})" if options else key

    tone = ("❌", "red") if strict else ("⚠️ ", "yellow")
    for key in menus.unknown:
        click.secho(
            f"     {tone[0]} {named(key)} has no entry: no feature of the product "
            "registers it",
            fg=tone[1],
        )
    for key, features in sorted(menus.unchecked.items()):
        has = "has" if len(features) == 1 else "have"
        click.secho(
            f"     {tone[0]} {named(key)} was not checked: no feature read "
            f"registers it, and {join_names(features)} {has} no local copy to read",
            fg=tone[1],
        )

    flagged = bool(menus.unknown or menus.unchecked)
    if not menus.named:
        click.secho("     ✅ [tool.splent.layout.menu] names no keys", fg="green")
    elif not flagged:
        click.secho(
            "     ✅ Every key [tool.splent.layout.menu] names has an entry "
            f"({_plural(len(menus.named), 'key')})",
            fg="green",
        )
    elif not strict:
        click.secho(
            "     ✅ No errors (the warnings above fail with --strict)", fg="green"
        )
    return not (strict and flagged)


# ── Phase 6: Parameters ──────────────────────────────────────────────


def _run_params_check(workspace, product_dir, data, env=None, uvl_path=None):
    """Phase 6. Returns a feature_params.ParamsCheck.

    With the product's model (``uvl_path``) the parameters are compared
    with it too (uvl_params.check_model): its warnings are the drift
    between the model and the schemas, and an INFO says which nodes the
    product's values select.
    """
    from splent_cli.utils.feature_params import (
        INFO,
        WARNING,
        check_product,
        product_features,
    )

    check = check_product(workspace, product_dir, data, env)
    # The periodic jobs are what the product decides too, under
    # [tool.splent.schedule]: a job that cannot run, or a decision about
    # one no feature declares (splent_cli.utils.schedule_check).
    from splent_cli.utils.feature_params import ERROR
    from splent_cli.utils.schedule_check import product_problems

    for problem in product_problems(workspace, data, env):
        check.add(ERROR, problem)
    features = product_features(workspace, data, env)
    if not uvl_path:
        if any(p.uvl for f in features for p in f.declared.params.values()):
            check.add(
                INFO,
                "The parameters with uvl = true were not compared with the "
                "model, it is not available",
            )
        return check

    from splent_cli.commands.uvl.uvl_utils import read_model_tree
    from splent_cli.utils.uvl_params import check_model

    try:
        tree = read_model_tree(uvl_path)
    except Exception as e:  # noqa: BLE001 - the values are checked all the same
        check.add(WARNING, f"The parameters were not compared with the model: {e}")
        return check
    splent = data.get("tool", {}).get("splent", {})
    config = splent.get("config", {}) if isinstance(splent, dict) else {}
    config = config if isinstance(config, dict) else {}
    for finding in check_model(tree, features, config):
        check.add(finding.severity, finding.message)
    return check


def _report_params(check) -> bool:
    """Print phase 6. Returns True when it passed.

    A value a feature's schema refuses, a required key left unset, a
    secret in the committed pyproject and a declaration that cannot be used
    are errors. A key no feature declares is a warning while some feature
    has no schema (it may read the key without declaring it), and the keys
    of a feature without a schema are said to be unchecked, in one line.
    """
    for error in check.errors:
        click.secho(f"     ❌ {error}", fg="red")
    for warning in check.warnings:
        click.secho(f"     ⚠️  {warning}", fg="yellow")
    if check.ok:
        if check.checked:
            click.secho(
                "     ✅ Every value checked fits its feature's schema "
                f"({_plural(check.checked, 'value')})",
                fg="green",
            )
        elif check.with_schema:
            click.secho(
                "     ✅ The product sets none of the keys its features declare "
                "a schema for",
                fg="green",
            )
        else:
            click.secho(
                "     ✅ No feature of this product declares "
                "[tool.splent.config_schema]",
                fg="green",
            )
    for info in check.infos:
        click.secho(f"     ℹ️  {info}", fg="bright_black")
    return check.ok


# ── Phase 7: Frontend ────────────────────────────────────────────────


def _run_frontend_check(workspace, product_dir, data, env=None):
    """Phase 7, for the features DATA declares in ``env`` (SPLENT_ENV, else
    dev). Returns a frontend_check.FrontendCheck."""
    from splent_cli.utils.feature_utils import read_features_from_data
    from splent_cli.utils.frontend_check import check_product

    entries = read_features_from_data(data, env or context.resolve_env())
    approvals = ((data.get("tool") or {}).get("splent") or {}).get("csp")
    return check_product(workspace, product_dir, entries, csp_approvals=approvals)


def _report_frontend(check) -> bool:
    """Print phase 7. Returns True when it passed.

    What the shell provides comes first, and where it was read. A peer or
    capability nothing provides, or at a version out of its range, a
    singleton two bundles ship, a licence the feature cannot ship, a
    release whose bundle is not the one it built, a global a template
    takes without declaring it, a feature with frontend/ that loads from
    another origin and a CSP source the policy never takes are errors. A
    legacy feature, a working copy built before its sources changed, what
    a legacy feature or the product loads from another origin and a CSP
    request the product does not approve are warnings.
    """
    from splent_cli.utils.frontend_check import FRONTEND

    shell = check.shell
    if shell.source:
        click.secho(
            f"     ℹ️  The shell of {shell.product} provides {shell.describe()} "
            f"(read from {shell.source})",
            fg="bright_black",
        )
    else:
        click.secho(
            f"     ℹ️  The shell of {shell.product} provides nothing a feature can "
            "take as a peer",
            fg="bright_black",
        )
    for finding in check.errors:
        click.secho(f"     ❌ [{finding.code}] {finding.message}", fg="red")
    for finding in check.warnings:
        click.secho(f"     ⚠️  [{finding.code}] {finding.message}", fg="yellow")
    if check.ok:
        built = len(check.of_kind(FRONTEND))
        if built:
            click.secho(
                f"     ✅ {_plural(built, 'feature')} with frontend/ checked: what "
                "they take from the page resolves, and their bundles match their "
                "manifests",
                fg="green",
            )
        else:
            click.secho("     ✅ No feature of this product has frontend/", fg="green")
    for finding in check.infos:
        click.secho(f"     ℹ️  {finding.message}", fg="bright_black")
    return check.ok


# ── Phase 8: Security ────────────────────────────────────────────────


def _run_security_check(workspace, data, env=None):
    """Phase 8, for the features DATA declares in ``env`` (SPLENT_ENV, else
    dev). Returns a security_scan.ProductScan."""
    from splent_cli.services.security_scan import scan_product
    from splent_cli.utils.feature_utils import read_features_from_data

    entries = read_features_from_data(data, env or context.resolve_env())
    return scan_product(workspace, entries)


def _report_security(scan) -> bool:
    """Print phase 8. Returns True when it passed.

    A finding in a feature the product edits is an error, with its fix
    under it. One in a pinned release is a warning: the product cannot fix
    it, a later release of the feature does, and feature:release refuses a
    release that still has it. A feature with no local copy is said not to
    be checked, as in the other phases.
    """
    from splent_cli.utils.refinement_facts import join_names

    for feature, findings in scan.findings.items():
        version = scan.pinned.get(feature)
        for finding in findings:
            if version:
                click.secho(f"     ⚠️  {feature}@{version}  {finding}", fg="yellow")
            else:
                click.secho(f"     ❌ {feature}  {finding}", fg="red")
            click.secho(f"        {finding.fix}", fg="bright_black")
    released = [feature for feature in scan.findings if feature in scan.pinned]
    if released:
        click.secho(
            f"     ⚠️  {join_names(released)} {_were(released)[0]} pinned to a "
            "release, a later release of the feature fixes what it reports",
            fg="yellow",
        )
    if scan.ok and not released:
        if scan.checked:
            click.secho(
                "     ✅ No SQL or XSS sink in the features' code and templates "
                f"({_plural(len(scan.checked), 'feature')})",
                fg="green",
            )
        else:
            click.secho("     ✅ No feature to check", fg="green")
    if scan.unchecked:
        was, it = _were(scan.unchecked)
        click.secho(
            f"     ⚠️  {join_names(scan.unchecked)} {was} not checked, there is no "
            f"local copy of {it}",
            fg="yellow",
        )
    return scan.ok


# ── Phase 9: Templates ───────────────────────────────────────────────


def _run_templates_check(workspace, product_dir, data):
    """Phase 9, the product's own templates against the versions DATA pins.
    Returns a template_scan.TemplateScan."""
    from splent_cli.services import template_scan

    paths = _declared_feature_paths(workspace, product_dir, data)
    return template_scan.scan(product_dir, data, paths)


def _newer_global_message(found, framework) -> str:
    return (
        f"{found.path}:{found.line} calls {found.name}(), which needs "
        f"splent_framework {found.since}, and the product pins {framework}"
    )


def _report_templates(scan) -> bool:
    """Print phase 9. Returns True when it passed.

    A call to a global the pinned framework lacks is an error, since the
    page answers 500 where that framework runs. A copy whose original
    changed is a warning, the page still works.
    """
    from splent_cli.utils.refs import short_name

    for found in scan.newer:
        click.secho(f"     ❌ {_newer_global_message(found, scan.framework)}", fg="red")
        click.secho(
            "        Pin a later splent_framework in [tool.splent.runtime], or "
            "write the template without it",
            fg="bright_black",
        )
    for copy in scan.copies:
        feature = short_name(copy.feature)
        if copy.changed:
            click.secho(
                f"     ⚠️  {copy.path} was copied from {copy.recorded}, and "
                f"{feature} has changed it since",
                fg="yellow",
            )
        elif copy.recorded is None:
            click.secho(
                f"     ⚠️  {copy.path} replaces the one of {feature} and does not "
                "say which version it was copied from",
                fg="yellow",
            )
        else:
            continue
        click.secho(
            f"        Compare them, then splent product:override {copy.path} "
            f"--feature {feature} --reviewed",
            fg="bright_black",
        )
    for path in scan.unparsed:
        click.secho(f"     ⚠️  {path} was not checked, it does not parse", fg="yellow")
    if scan.templates and scan.framework is None:
        click.secho(
            "     ⚠️  The globals were not checked, [tool.splent.runtime] pins no "
            "splent_framework",
            fg="yellow",
        )
    elif scan.ok and scan.templates:
        click.secho(
            f"     ✅ The product's {_plural(scan.templates, 'template')} can run on "
            f"splent_framework {scan.framework}",
            fg="green",
        )
    elif not scan.templates and not scan.unparsed:
        click.secho("     ✅ The product has no templates of its own", fg="green")
    return scan.ok


# ── Command ──────────────────────────────────────────────────────────


@click.command(
    "product:validate",
    short_help="Validate the product's UVL selection, contracts, imports, refiners, "
    "parameters, frontend, security and templates.",
)
@click.option(
    "--features",
    "feature_list",
    default=None,
    help="Comma-separated feature list to validate (instead of pyproject).",
)
@click.option(
    "--pyproject",
    default=None,
    help="Validate this pyproject.toml instead of the product's: every phase "
    "reads its features, pins and settings.",
)
@click.option(
    "--model",
    "model",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Validate against this UVL model instead of the product's, such as a "
    "candidate version of the line, without editing the working copy.",
)
@click.option("--print-config", is_flag=True, help="Print the generated 0/1 assignment")
@click.option(
    "--only",
    type=click.Choice(
        [
            "config",
            "compat",
            "deps",
            "refinement",
            "menus",
            "params",
            "frontend",
            "security",
            "templates",
        ],
        case_sensitive=False,
    ),
    default=None,
    help="Run only one phase, config (UVL SAT), compat (contracts), deps (imports), "
    "refinement (refiners), menus (layout keys), params ([tool.splent.config]), "
    "frontend (bundles), security (SQL and XSS sinks) or templates (the product's "
    "own).",
)
@click.option(
    "--strict",
    is_flag=True,
    help="Fail on what phase 5 warns about: a menu key with no entry, or keys "
    "it could not check, because the app could not be built or a feature that "
    "may register them has no local copy. A [tool.splent.layout.menu] the boot "
    "refuses fails even without it.",
)
def product_validate(feature_list, pyproject, model, print_config, only, strict):
    """
    Validate the active product in nine phases.

    \b
    1. Configuration (UVL). Is the feature selection satisfiable? A
       parameter with uvl = true selects its nodes in the model from the
       product's value before the solver runs.
    2. Compatibility (contracts). Route, blueprint, model or service collisions?
    3. Dependencies (imports). Does each feature declare what it imports?
    4. Refinement (refiners). Do refiners collide with each other or with
       their bases? Two refiners the SPL allows together and that collide
       are a warning.
    5. Menus (layout keys). Does every key the product hides or orders in
       [tool.splent.layout.menu] have an entry? It builds the app, in the
       product's web container when the features need packages this
       container lacks. A key only features_dev or features_prod registers
       is said, not counted. One no feature read registers, while a feature
       that may register it has no local copy, was not checked.
    6. Parameters ([tool.splent.config]). Each key the product sets must
       belong to one of its features. When that feature declares
       [tool.splent.config_schema], the value must fit it (type, range,
       choices, pattern, an existing template), a required key bound at
       derivation must be set and a secret must not be there at all. The
       keys of a feature without a schema are only said to be unchecked.
       A uvl = true parameter the model has no node for, or a node that
       stands for a parameter or value no schema declares, is a warning.
    7. Frontend (bundles). For each feature with frontend/: the shell, or
       the feature that provides it, provides each of its peers and of the
       capabilities it declares at a version in range; its bundle matches
       its manifest and ships no licence it cannot ship, and no singleton
       the shell provides or another bundle ships; its templates use no
       global of the page it does not declare. Read without Node, network
       or wheel: a release from its contract and its snapshot. A legacy
       feature, the globals it uses, a working copy whose bundle is older
       than its sources and anything loaded from another origin are
       warnings.
    8. Security (SQL and XSS sinks). No feature may build the SQL of
       text(), execute() or a filter, or a Markup, from a variable string
       (an f-string, %, + or format()), render a template that is not a
       literal, or have a template with autoescape false, an inline event
       handler, an inline script without a nonce or a javascript: URL. A
       reviewed exception says so on its line, # splent: allow <rule> in
       Python and {# splent: allow <rule> #} in a template.
    9. Templates (the product's own). None may call a global that the
       splent_framework pinned in [tool.splent.runtime] does not have. A
       copy of a feature's template that the feature has changed since, or
       that does not say which version it came from, is a warning
       (splent product:override).

    \b
    Phases 1 to 4 and 6 to 9 must pass for the product to be valid. Phase 5
    warns, and with --strict it must pass too. A [tool.splent.layout.menu]
    the boot refuses fails phase 5 even without --strict, since the product
    would not start.

    \b
    Run a single phase with --only.
      splent product:validate --only config
      splent product:validate --only compat
      splent product:validate --only deps
      splent product:validate --only refinement
      splent product:validate --only menus
      splent product:validate --only params
      splent product:validate --only frontend
      splent product:validate --only security
      splent product:validate --only templates

    \b
    --pyproject validates another pyproject.toml, such as a candidate one,
    as if it were the product's: its features, pins and settings in every
    phase. --model validates against another UVL model, such as the next
    version of the line, in phases 1, 3, 4 and 6, without touching the
    model's working copy.

    \b
    Other examples:
      splent product:validate
      splent product:validate --strict
      splent product:validate --features auth,profile,redis
      splent product:validate --print-config
    """
    context.require_app()
    workspace = str(context.workspace())
    app_name = _read_splent_app(workspace=workspace)
    product_dir = os.path.join(workspace, app_name)

    pyproject_path = pyproject or os.path.join(product_dir, "pyproject.toml")
    data = _load_pyproject(pyproject_path)
    model_uvl = os.path.abspath(model) if model else None

    run_config = only is None or only == "config"
    run_compat = only is None or only == "compat"
    run_deps = only is None or only == "deps"
    run_refinement = only is None or only == "refinement"
    run_menus = only is None or only == "menus"
    run_params = only is None or only == "params"
    run_frontend = only is None or only == "frontend"
    run_security = only is None or only == "security"
    run_templates = only is None or only == "templates"

    click.echo()
    click.echo(click.style(f"  Validating {app_name}...", bold=True))
    click.echo()

    failed = False
    resolved_uvl = model_uvl  # the model phase 1 used, for phases 4 and 6
    if model_uvl:
        click.echo(f"  Model: {model_uvl}")
        click.echo()

    menus_started = None
    if run_menus:
        from splent_cli.utils.menu_keys import layout_table

        try:
            menus_started = _start_menus_check(product_dir, layout_table(data))
        except ValueError:
            pass  # phase 5 says why

    # ── Phase 1: Configuration (UVL SAT) ─────────────────────────────
    if run_config:
        click.echo(
            click.style("  1. Configuration", bold=True)
            + click.style("  (UVL, splent product:validate --only config)  ", dim=True)
        )

        sat_error = None
        universe = set()
        selected = set()
        try:
            sat_ok, selected, universe, uvl_path = _run_sat_check(
                workspace, app_name, data, feature_list, print_config, model_uvl
            )
            if uvl_path and os.path.isfile(uvl_path):
                resolved_uvl = uvl_path
        except Exception as e:
            sat_error = e
            sat_ok = False

        if sat_error is not None:
            # "NOT satisfiable" is a verdict from the solver. Nothing reached
            # the solver here, so saying it would send the reader hunting a
            # constraint bug when the real problem is usually that no model
            # could be read at all.
            click.secho(f"     ❌ {sat_error}", fg="red")
            click.secho(
                "     ❌ The configuration could not be checked, so nothing was "
                "proved either way",
                fg="red",
            )
            failed = True
        elif sat_ok:
            click.secho(
                f"     ✅ Feature selection is satisfiable ({len(selected)} features)",
                fg="green",
            )
        else:
            click.secho(
                "     ❌ Configuration is NOT satisfiable under UVL constraints",
                fg="red",
            )
            # The solver only says no. Each rule of the model the selection
            # breaks is named, so nobody has to search the model for it.
            for reason in _unsat_reasons(uvl_path, selected, workspace, data):
                click.secho(f"        {reason}", fg="red")
            failed = True

        if print_config and sat_ok:
            click.echo()
            for feat in sorted(universe):
                click.echo(f"     {feat}={1 if feat in selected else 0}")

        click.echo()

    # ── Phase 2: Compatibility (contracts) ───────────────────────────
    if run_compat:
        click.echo(
            click.style("  2. Compatibility", bold=True)
            + click.style(
                "  (contracts, splent product:validate --only compat)  ", dim=True
            )
        )

        try:
            findings, errors, warnings = _run_compat_check(
                workspace, product_dir, pyproject
            )
        except Exception as e:
            click.secho(f"     ❌ {e}", fg="red")
            errors = [{"message": str(e)}]
            warnings = []
            findings = []

        if errors:
            for err in errors:
                click.secho(
                    f"     ❌ [{err.get('field', '?')}] {err['message']}", fg="red"
                )
            failed = True
        elif warnings:
            for w in warnings:
                click.secho(
                    f"     ⚠️  [{w.get('field', '?')}] {w['message']}", fg="yellow"
                )
            click.secho(
                "     ✅ No errors (warnings above are non-blocking)", fg="green"
            )
        else:
            click.secho("     ✅ No collisions detected", fg="green")

        infos = [f for f in findings if f["severity"] == "info"]
        if infos:
            click.secho(
                f"     ℹ️  {len(infos)} informational note(s)",
                fg="bright_black",
            )

        click.echo()

    # ── Phase 3: Dependencies (imports) ──────────────────────────────
    if run_deps:
        click.echo(
            click.style("  3. Dependencies", bold=True)
            + click.style(
                "  (imports, splent product:validate --only deps)  ", dim=True
            )
        )

        try:
            # The candidate's features and model when one is given, else
            # the product's own (and its features/ links) as before.
            from splent_cli.services.feature_imports import keeping_imports

            with keeping_imports():
                violations, ok_count = _run_deps_check(
                    workspace,
                    app_name,
                    data=data if pyproject or model_uvl else None,
                    uvl_path=model_uvl or (resolved_uvl if pyproject else None),
                )
        except Exception as e:
            click.secho(f"     ❌ {e}", fg="red")
            violations = [str(e)]
            ok_count = 0

        if violations:
            for v in violations:
                click.secho(f"     ❌ {v}", fg="red")
            failed = True
        else:
            click.secho(
                f"     ✅ Every import is declared ({ok_count} checks)",
                fg="green",
            )

        click.echo()

    # ── Phase 4: Refinement (refiners) ───────────────────────────────
    if run_refinement:
        click.echo(
            click.style("  4. Refinement", bold=True)
            + click.style(
                "  (refiners, splent product:validate --only refinement)  ",
                dim=True,
            )
        )

        uvl_path = resolved_uvl or _refinement_uvl(workspace, app_name, data)
        check = None
        try:
            check = _run_refinement_check(
                workspace, product_dir, data=data, uvl_path=uvl_path or ""
            )
        except Exception as e:
            click.secho(f"     ❌ The refinement check crashed: {e}", fg="red")
            failed = True
        else:
            if not _report_refinement(check):
                failed = True

        if not uvl_path:
            click.secho(
                "     ℹ️  The SPL was not checked, its UVL model is not available",
                fg="bright_black",
            )
        else:
            try:
                spl = _run_spl_refinement_check(
                    workspace,
                    product_dir,
                    data,
                    uvl_path,
                    skip=check.unchecked if check is not None else (),
                )
            except Exception as e:
                click.secho(f"     ⚠️  The SPL check crashed: {e}", fg="yellow")
            else:
                _report_spl_refinement(
                    spl,
                    product_collides=check is not None and bool(check.conflicts),
                )

        click.echo()

    # ── Phase 5: Menus (layout keys) ─────────────────────────────────
    if run_menus:
        from splent_cli.utils.menu_keys import Unavailable, layout_table

        click.echo(
            click.style("  5. Menus", bold=True)
            + click.style(
                "  (layout keys, splent product:validate --only menus)  ", dim=True
            )
        )

        not_checked = None
        try:
            layout = layout_table(data)
        except ValueError as e:
            # The boot refuses the same table, so the product does not start.
            click.secho(f"     ❌ [tool.splent.layout.menu]: {e}", fg="red")
            failed = True
        else:
            try:
                menus = _run_menus_check(
                    workspace, product_dir, data, layout, menus_started
                )
            except Unavailable as e:
                not_checked = str(e)
            except Exception as e:
                not_checked = f"the check crashed: {e}"
            else:
                if not _report_menus(menus, strict):
                    failed = True

        if not_checked and strict:
            click.secho(
                f"     ❌ The menu keys were not checked, {not_checked}", fg="red"
            )
            failed = True
        elif not_checked:
            click.secho(
                f"     ⚠️  The menu keys were not checked, {not_checked}", fg="yellow"
            )

        click.echo()

    # ── Phase 6: Parameters ([tool.splent.config]) ───────────────────
    if run_params:
        click.echo(
            click.style("  6. Parameters", bold=True)
            + click.style(
                "  ([tool.splent.config], splent product:validate --only params)  ",
                dim=True,
            )
        )

        uvl_path = resolved_uvl or _refinement_uvl(workspace, app_name, data)
        try:
            params = _run_params_check(workspace, product_dir, data, uvl_path=uvl_path)
        except Exception as e:
            click.secho(f"     ❌ The parameter check crashed: {e}", fg="red")
            failed = True
        else:
            if not _report_params(params):
                failed = True

        click.echo()

    # ── Phase 7: Frontend (bundles) ──────────────────────────────────
    if run_frontend:
        click.echo(
            click.style("  7. Frontend", bold=True)
            + click.style(
                "  (bundles, splent product:validate --only frontend)  ", dim=True
            )
        )

        try:
            frontend_check = _run_frontend_check(workspace, product_dir, data)
        except Exception as e:
            click.secho(f"     ❌ The frontend check crashed: {e}", fg="red")
            failed = True
        else:
            if not _report_frontend(frontend_check):
                failed = True

        click.echo()

    # ── Phase 8: Security (SQL and XSS sinks) ────────────────────────
    if run_security:
        click.echo(
            click.style("  8. Security", bold=True)
            + click.style(
                "  (SQL and XSS sinks, splent product:validate --only security)  ",
                dim=True,
            )
        )

        try:
            security = _run_security_check(workspace, data)
        except Exception as e:
            click.secho(f"     ❌ The security check crashed: {e}", fg="red")
            failed = True
        else:
            if not _report_security(security):
                failed = True

        click.echo()

    # ── Phase 9: Templates (the product's own) ───────────────────────
    if run_templates:
        click.echo(
            click.style("  9. Templates", bold=True)
            + click.style(
                "  (the product's own, splent product:validate --only templates)  ",
                dim=True,
            )
        )

        try:
            templates = _run_templates_check(workspace, product_dir, data)
        except Exception as e:
            click.secho(f"     ❌ The template check crashed: {e}", fg="red")
            failed = True
        else:
            if not _report_templates(templates):
                failed = True

        click.echo()

    # ── Verdict ──────────────────────────────────────────────────────
    if failed:
        click.secho("  ❌ Product validation failed.", fg="red", bold=True)
        click.echo()
        sys.exit(2)
    else:
        click.secho("  ✅ Product is valid.", fg="green", bold=True)
        click.echo()


cli_command = product_validate
