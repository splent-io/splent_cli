"""
splent feature:refine

Interactive wizard to configure refinement for a feature.
Reads the base feature's contract, presents extensible points,
and generates the [tool.splent.refinement] section in pyproject.toml.
"""

import os
import re
import tomllib
from pathlib import Path

import click

from splent_cli.services import context
from splent_cli.utils.feature_naming import product_suffix, product_suffix_message
from splent_cli.utils.feature_utils import normalize_namespace, read_features_from_data
from splent_cli.utils.refinement_facts import (
    FeatureSource,
    SourcePackage,
    join_names,
    read_mixin,
)
from splent_cli.utils.io_utils import (
    atomic_write,
    backup_file,
    give_tree_to_its_owner,
    load_toml,
)


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


# ── Helpers ──────────────────────────────────────────────────────────────


# Comment lines older feature:create scaffolds started their stubs with
# (safe to overwrite). A marker counts only as a line of its own: a generic
# phrase such as "auto-generated" anywhere in a file used to mark real code
# as a stub and overwrite it without asking. Current scaffolds carry no
# marker; they are recognised by _scaffold_renderings instead.
_SCAFFOLD_MARKERS = (
    "# This is the entry point",
    "# Define your models here",
    "# Define your services here",
    "# Define your repositories here",
)


def _is_stub(content: str) -> bool:
    """Heuristic: True if a source file is empty or a feature:create scaffold
    stub (safe to overwrite without asking)."""
    stripped = content.strip()
    if not stripped:
        return True
    # Only comments / pass / docstring → effectively empty
    meaningful = [
        ln
        for ln in stripped.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    if not meaningful or all(ln.strip() in ("pass", '"""', "'''") for ln in meaningful):
        return True
    return any(
        ln.strip().startswith(marker)
        for ln in stripped.splitlines()
        for marker in _SCAFFOLD_MARKERS
    )


def _scaffold_renderings(path: str) -> set[str]:
    """What feature:create writes at *path*, for every feature type.

    The refiner is created with feature:create right before the wizard runs,
    so its models.py, services.py, repositories.py and __init__.py are exactly
    the scaffold, yet none of them carries a marker. The wizard used to ask
    whether to overwrite each one, default No, and keeping the old __init__.py
    left an import of a service the wizard had just replaced, so the app no
    longer booted. Comparing against the rendered scaffold recognises them
    without stamping a marker into files developers then edit.
    """
    from splent_cli.commands.feature.feature_create import (
        FEATURE_TYPES,
        _build_file_map,
        earlier_scaffold,
        setup_jinja_env,
    )

    parts = os.path.normpath(path).split(os.sep)
    if "src" not in parts:
        return set()
    at = len(parts) - 1 - parts[::-1].index("src")
    if len(parts) < at + 4:
        return set()
    org_safe, feature_name = parts[at + 1], parts[at + 2]
    rel = "/".join(parts[at + 3 :])
    short_name = feature_name.removeprefix("splent_feature_")
    ctx = {
        "feature_name": feature_name,
        "short_name": short_name,
        "pascal_name": "".join(w.capitalize() for w in short_name.split("_")),
        "org_safe": org_safe,
        "feature_import": f"{org_safe}.{feature_name}",
        "env_prefix": short_name.upper(),
        "host_port_ref": "${" + short_name.upper() + "_HOST_PORT}",
    }
    env = setup_jinja_env()
    rendered = set()
    for feature_type in FEATURE_TYPES:
        template = _build_file_map(feature_type, short_name, js=True)[0].get(rel)
        if template:
            try:
                text = env.get_template(template).render(ctx).strip()
            except Exception:
                continue
            rendered |= {text, earlier_scaffold(text)}
    return rendered


def _confirm_overwrite(path: str, label: str) -> bool:
    """Warn before overwriting a non-stub source file. Returns True if it is
    safe to write (file absent, a stub, or the user confirmed)."""
    if not os.path.isfile(path):
        return True
    with open(path, "r", encoding="utf-8") as f:
        existing = f.read()
    if _is_stub(existing) or existing.strip() in _scaffold_renderings(path):
        return True
    click.echo()
    click.secho(
        f"  {label} already has content and is not a scaffold stub:", fg="yellow"
    )
    click.echo(click.style(f"    {path}", dim=True))
    return click.confirm("  Overwrite it?", default=False)


def _read_extensible_contract(feature_path: str) -> dict:
    """Read the extensible section from a feature's contract."""
    pyproject = os.path.join(feature_path, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return {}
    data = load_toml(pyproject, what="feature pyproject.toml")
    ext = (
        data.get("tool", {}).get("splent", {}).get("contract", {}).get("extensible", {})
    )
    return {
        "services": ext.get("services", []),
        "templates": ext.get("templates", []),
        "models": ext.get("models", []),
        "hooks": ext.get("hooks", []),
        "routes": ext.get("routes", False),
    }


def _read_refinement(feature_path: str) -> dict:
    """The feature's [tool.splent.refinement] table, {} when it has none."""
    pyproject = os.path.join(feature_path, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return {}
    data = load_toml(pyproject, what="feature pyproject.toml")
    refinement = data.get("tool", {}).get("splent", {}).get("refinement", {})
    return refinement if isinstance(refinement, dict) else {}


def _read_provides(feature_path: str) -> dict:
    """Read what a feature provides from its contract."""
    pyproject = os.path.join(feature_path, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return {}
    data = load_toml(pyproject, what="feature pyproject.toml")
    provides = (
        data.get("tool", {}).get("splent", {}).get("contract", {}).get("provides", {})
    )
    return {
        "services": provides.get("services", []),
        "templates": provides.get("templates", []),
        "models": provides.get("models", []),
        "hooks": provides.get("hooks", []),
        "blueprints": provides.get("blueprints", []),
    }


def _resolve_feature_path(
    workspace: str, feature_name: str, product: str
) -> str | None:
    """Find a feature's path: workspace root first, then product symlinks, then cache."""
    # Workspace root (editable)
    root = os.path.join(workspace, feature_name)
    if os.path.isdir(root):
        return root

    # Product symlinks
    features_dir = os.path.join(workspace, product, "features")
    if os.path.isdir(features_dir):
        for org_dir in os.listdir(features_dir):
            org_path = os.path.join(features_dir, org_dir)
            if not os.path.isdir(org_path):
                continue
            for entry in os.listdir(org_path):
                bare = entry.split("@")[0]
                if bare == feature_name:
                    link = os.path.join(org_path, entry)
                    real = os.path.realpath(link)
                    if os.path.isdir(real):
                        return real
    return None


def _get_product_features(workspace: str, product: str) -> list[dict]:
    """Get all features in the product with their extensible contracts."""
    pyproject = os.path.join(workspace, product, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return []

    data = load_toml(pyproject, what="product pyproject.toml")

    features = read_features_from_data(data)
    result = []
    for entry in features:
        # Parse name and detect pinned vs editable
        raw_name = entry.split("/")[-1] if "/" in entry else entry
        pinned = "@" in raw_name
        name = raw_name.split("@")[0]
        short = name.replace("splent_feature_", "")

        path = _resolve_feature_path(workspace, name, product)
        if not path:
            continue

        ext = _read_extensible_contract(path)
        has_extensible = (
            ext.get("services")
            or ext.get("templates")
            or ext.get("models")
            or ext.get("hooks")
            or ext.get("routes")
        )
        refinement = _read_refinement(path)
        refines = refinement.get("refines")

        result.append(
            {
                "entry": entry,
                "name": name,
                "short": short,
                "path": path,
                "pinned": pinned,
                "extensible": ext,
                "has_extensible": bool(has_extensible),
                "refines": refines if isinstance(refines, str) else "",
                "refinement": refinement,
            }
        )

    return result


# ── What other refiners claim ────────────────────────────────────────────


def _short(name: str) -> str:
    return name.replace("splent_feature_", "")


def _targets(refinement: dict, section: str, category: str, key: str) -> list[str]:
    """Targets a refinement table lists, ignoring entries of the wrong shape
    (product:validate reports those)."""
    table = refinement.get(section, {})
    items = table.get(category, []) if isinstance(table, dict) else []
    if not isinstance(items, list):
        return []
    return [
        item[key]
        for item in items
        if isinstance(item, dict) and isinstance(item.get(key), str)
    ]


def _claims(feature: dict) -> dict[str, list]:
    """What a refiner declares: override targets by category, the models it
    extends (with their mixin) and the blueprints it adds routes to."""
    refinement = feature.get("refinement") or {}
    return {
        "templates": _targets(refinement, "overrides", "templates", "target"),
        "services": _targets(refinement, "overrides", "services", "target"),
        "hooks": _targets(refinement, "overrides", "hooks", "target"),
        "models": list(
            zip(
                _targets(refinement, "extends", "models", "target"),
                _targets(refinement, "extends", "models", "mixin"),
            )
        ),
        "routes": _targets(refinement, "extends", "routes", "blueprint"),
    }


def _mixin_attributes(feature: dict, mixin: str) -> list[str]:
    """The attributes a refiner's mixin adds, read from its source the way
    product:validate reads them. Empty when they cannot be read."""
    source = FeatureSource(
        feature["name"], DEFAULT_NAMESPACE, None, Path(feature["path"])
    )
    try:
        directory = source.package_dir()
        if directory is None:
            return []
        facts = read_mixin(SourcePackage(directory, source.import_name()), mixin)
    except Exception:  # noqa: BLE001 - the listing is informative only
        return []
    return sorted(facts.attributes) if facts is not None else []


def _taken_targets(
    features: list[dict], refiner_name: str, base_name: str
) -> dict[str, dict[str, str]]:
    """Override targets another refiner of the product already claims, by
    category: {target: the short name of the refiner that claims it}.

    A template path or a service name is one target for the whole product,
    so any refiner claiming it takes it. A hook replacement only removes the
    callbacks of the replacing feature's own base, so a hook is taken only
    by another refiner of the same base. The feature being configured never
    takes its own targets.
    """
    taken: dict[str, dict[str, str]] = {"templates": {}, "services": {}, "hooks": {}}
    for feature in features:
        if not feature.get("refines") or feature["name"] == refiner_name:
            continue
        claims = _claims(feature)
        for category in ("templates", "services"):
            for target in claims[category]:
                taken[category].setdefault(target, feature["short"])
        if feature["refines"] == base_name:
            for target in claims["hooks"]:
                taken["hooks"].setdefault(target, feature["short"])
    return taken


def _print_other_refiners(base: dict, others: list[dict]) -> None:
    """The other refiners of the chosen base and what each one claims."""
    if not others:
        return
    click.echo()
    click.secho(f"  Other refiners of {base['short']}", bold=True)
    words = {"templates": "template", "services": "service", "hooks": "hook"}
    for feature in others:
        click.echo(f"    {feature['short']}")
        claims = _claims(feature)
        lines = []
        for category, word in words.items():
            lines += [f"overrides {word} {target}" for target in claims[category]]
        for model, mixin in claims["models"]:
            added = _mixin_attributes(feature, mixin)
            lines.append(
                f"extends model {model}, adding {join_names(added)}"
                if added
                else f"extends model {model}"
            )
        lines += [f"adds routes to {bp}" for bp in claims["routes"]]
        if not lines:
            lines = ["declares no overrides or extensions"]
        for line in lines:
            click.echo(click.style(f"      {line}", dim=True))


def _refuse_if_refined(features: list[dict], refiner_name: str) -> None:
    """A feature other features refine cannot refine anything itself."""
    refined_by = [
        f["short"]
        for f in features
        if f.get("refines") == refiner_name and f["name"] != refiner_name
    ]
    if not refined_by:
        return
    verb = "refines" if len(refined_by) == 1 else "refine"
    click.echo()
    click.secho(
        f"  {join_names(refined_by)} {verb} {_short(refiner_name)}, so "
        f"{_short(refiner_name)} cannot refine another feature. Chains of "
        "refiners are not supported.",
        fg="red",
    )
    raise SystemExit(1)


def _say_not_offered(refiners: list[dict]) -> None:
    """Why refiners with extension points are not offered as a base."""
    for feature in refiners:
        base = _short(feature["refines"])
        click.echo(
            click.style(
                f"  {feature['short']} refines {base}, so it is not offered. "
                f"Refine {base} instead.",
                dim=True,
            )
        )


def _choose_base(extensible: list[dict], refiners: list[dict]) -> dict:
    """Ask for the base by number or by name until a valid one is given.

    Naming a refiner explains why it cannot be refined.
    """
    while True:
        raw = str(click.prompt("  Select")).strip()
        if raw.isdigit() and 1 <= int(raw) <= len(extensible):
            return extensible[int(raw) - 1]
        wanted = raw.removeprefix("splent_feature_")
        for feature in extensible:
            if feature["short"] == wanted:
                return feature
        refiner = next((f for f in refiners if f["short"] == wanted), None)
        if refiner is not None:
            base = _short(refiner["refines"])
            click.secho(
                f"  {refiner['short']} refines {base}, and a refiner cannot be "
                "refined. Chains of refiners are not supported, so refine "
                f"{base} instead.",
                fg="yellow",
            )
            continue
        click.secho(
            f"  Type a number from 1 to {len(extensible)}, or the name of a "
            "feature above.",
            fg="yellow",
        )


def _multi_select(
    items: list[str],
    label: str,
    *,
    taken: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
) -> list[str]:
    """Interactive multi-select: show numbered items, user types numbers separated by spaces.

    ``taken`` maps an item another refiner already overrides to that
    refiner; it is shown as taken, and an answer choosing it is refused and
    the question asked again. ``notes`` adds a remark to an item.
    """
    if not items:
        return []
    taken = taken or {}
    notes = notes or {}

    click.echo()
    click.echo(click.style(f"  Available {label}:", bold=True))
    for i, item in enumerate(items, 1):
        if item in taken:
            remark = click.style(f"  (taken by {taken[item]})", fg="yellow")
        elif item in notes:
            remark = click.style(f"  ({notes[item]})", dim=True)
        else:
            remark = ""
        click.echo(f"    {i}. {item}{remark}")
    click.echo("    0. (none)")
    click.echo()

    while True:
        raw = click.prompt(
            f"  Select {label} (space-separated numbers, or 0 for none)",
            default="0",
        )

        if raw.strip() == "0":
            return []

        selected = []
        for part in raw.split():
            try:
                idx = int(part)
                if 1 <= idx <= len(items):
                    selected.append(items[idx - 1])
            except ValueError:
                pass

        refused = [item for item in selected if item in taken]
        if not refused:
            return selected
        for item in refused:
            click.secho(
                f"    {item} is taken by {taken[item]}. Only one refiner may "
                "override it.",
                fg="yellow",
            )


def _strip_refinement_block(content: str) -> str:
    """*content* without the refinement block an earlier run wrote.

    The block ends where the next table starts, but the comments and blank
    lines written right above that table are about it and stay.
    """
    end = r"(?=(?:\n[ \t]*(?:#[^\n]*)?)*\n\[(?!tool\.splent\.refinement)|\Z)"
    content = re.sub(r"\n*# -- Refinement.*?" + end, "", content, flags=re.DOTALL)
    return re.sub(
        r"\n*\[tool\.splent\.refinement\].*?" + end, "", content, flags=re.DOTALL
    )


def _generate_refinement_toml(
    base_name: str,
    override_services: list[tuple[str, str]],
    override_templates: list[tuple[str, str]],
    override_hooks: list[tuple[str, str]],
    extend_models: list[tuple[str, str]],
    add_routes: list[tuple[str, str]],
) -> str:
    """Generate the [tool.splent.refinement] TOML block."""
    lines = []
    lines.append("")
    lines.append("# -- Refinement (auto-generated by feature:refine) ---------")
    lines.append("[tool.splent.refinement]")
    lines.append(f'refines = "{base_name}"')

    # Extends
    has_extends = extend_models or add_routes
    if has_extends:
        lines.append("")
        lines.append("[tool.splent.refinement.extends]")
        if extend_models:
            entries = ", ".join(
                f'{{ target = "{t}", mixin = "{m}" }}' for t, m in extend_models
            )
            lines.append(f"models = [{entries}]")
        if add_routes:
            entries = ", ".join(
                f'{{ blueprint = "{b}", module = "{m}" }}' for b, m in add_routes
            )
            lines.append(f"routes = [{entries}]")

    # Overrides
    has_overrides = override_services or override_templates or override_hooks
    if has_overrides:
        lines.append("")
        lines.append("[tool.splent.refinement.overrides]")
        if override_services:
            entries = ", ".join(
                f'{{ target = "{t}", replacement = "{r}" }}'
                for t, r in override_services
            )
            lines.append(f"services = [{entries}]")
        if override_templates:
            entries = ", ".join(
                f'{{ target = "{t}", replacement = "{r}" }}'
                for t, r in override_templates
            )
            lines.append(f"templates = [{entries}]")
        if override_hooks:
            entries = ", ".join(
                f'{{ target = "{t}", replacement = "{r}" }}' for t, r in override_hooks
            )
            lines.append(f"hooks = [{entries}]")

    lines.append("")
    return "\n".join(lines)


def _scaffold_mixin(
    feature_path: str, ns: str, feature_name: str, model_name: str, mixin_name: str
):
    """Create a skeleton mixin class in the feature's models.py.

    Replaces the scaffold's default db.Model with only the mixin —
    refinement features should not declare their own tables.
    """
    ns_safe = normalize_namespace(ns)
    models_path = os.path.join(feature_path, "src", ns_safe, feature_name, "models.py")

    mixin_code = f'''from splent_framework.db import db


class {mixin_name}:
    """Mixin applied to {model_name} at startup.

    Add columns and methods here. They will be injected into the base
    {model_name} model without modifying the original feature's code.
    """
    # Example:
    # tags = db.Column(db.String(500), nullable=True, default="")
    #
    # def get_tags_list(self):
    #     return [t.strip() for t in (self.tags or "").split(",") if t.strip()]
    pass
'''

    # Check if mixin already exists (e.g. wizard run twice)
    if os.path.isfile(models_path):
        with open(models_path, "r") as f:
            content = f.read()
        if mixin_name in content:
            click.echo(
                click.style("  kept:       ", dim=True)
                + f"models.py ({mixin_name} already there)"
            )
            return False

    # Warn before clobbering developer-authored models.py
    if not _confirm_overwrite(models_path, "models.py"):
        click.echo(click.style("  skipped:    ", dim=True) + "models.py (kept)")
        return False

    # Overwrite — refinement features only need mixins, not db.Model classes
    os.makedirs(os.path.dirname(models_path), exist_ok=True)
    with open(models_path, "w") as f:
        f.write(mixin_code)
    return True


def _scaffold_service(
    feature_path: str,
    ns: str,
    feature_name: str,
    target_service: str,
    replacement_name: str,
):
    """Create a skeleton replacement service in the feature's services.py.

    Replaces the scaffold's default service/repository with only the
    replacement class — refinement features override, not own.
    """
    ns_safe = normalize_namespace(ns)
    services_path = os.path.join(
        feature_path, "src", ns_safe, feature_name, "services.py"
    )

    service_code = f'''class {replacement_name}:
    """Replaces {target_service} at runtime.

    Inherits from the base {target_service} via refine_service().
    You inherit all existing methods and can override or add new ones.
    """
    # Example:
    # def get_by_tag(self, user_id, tag):
    #     ...
    pass
'''

    # Check if replacement already exists
    if os.path.isfile(services_path):
        with open(services_path, "r") as f:
            content = f.read()
        if replacement_name in content:
            click.echo(
                click.style("  kept:       ", dim=True)
                + f"services.py ({replacement_name} already there)"
            )
            return False

    # Warn before clobbering developer-authored services.py
    if not _confirm_overwrite(services_path, "services.py"):
        click.echo(click.style("  skipped:    ", dim=True) + "services.py (kept)")
        return False

    # Overwrite — refinement features only need replacement classes
    os.makedirs(os.path.dirname(services_path), exist_ok=True)
    with open(services_path, "w") as f:
        f.write(service_code)

    # Also clean up repositories.py — refinement features don't need one
    repos_path = os.path.join(
        feature_path, "src", ns_safe, feature_name, "repositories.py"
    )
    if os.path.isfile(repos_path) and _confirm_overwrite(repos_path, "repositories.py"):
        with open(repos_path, "w") as f:
            f.write(
                "# Refinement features do not need their own repository.\n"
                "# The base feature's repository is used via the service locator.\n"
            )
    return True


def _scaffold_init(
    feature_path: str,
    ns: str,
    feature_name: str,
    base_short: str,
    extend_models: list[tuple[str, str]],
    override_services: list[tuple[str, str]],
):
    """Generate __init__.py with blueprint, init_feature, and refinement wiring."""
    ns_safe = normalize_namespace(ns)
    init_path = os.path.join(feature_path, "src", ns_safe, feature_name, "__init__.py")

    short = feature_name.replace("splent_feature_", "")
    bp_name = f"{short}_bp"

    # Build imports
    imports = [
        "from splent_framework.blueprints.base_blueprint import create_blueprint",
    ]

    refinement_imports = []
    if extend_models:
        refinement_imports.append("refine_model")
    if override_services:
        refinement_imports.append("refine_service")
    if refinement_imports:
        imports.append(
            f"from splent_framework.refinement import {', '.join(refinement_imports)}"
        )

    imports.append("")

    if extend_models:
        mixin_names = ", ".join(m for _, m in extend_models)
        imports.append(f"from .models import {mixin_names}")
    if override_services:
        svc_names = ", ".join(r for _, r in override_services)
        imports.append(f"from .services import {svc_names}")

    # Build init_feature body
    init_lines = []
    for model, mixin in extend_models:
        init_lines.append(f'    refine_model("{model}", {mixin})')

    for target, replacement in override_services:
        init_lines.append(f'    refine_service(app, "{target}", {replacement})')

    if not init_lines:
        init_lines.append("    pass")

    init_body = "\n".join(init_lines).rstrip()

    code = (
        "\n".join(imports)
        + "\n\n"
        + f"{bp_name} = create_blueprint(__name__)\n"
        + "\n\n"
        + "def init_feature(app):\n"
        + f"{init_body}\n"
        + "\n\n"
        + "def inject_context_vars(app):\n"
        + "    return {}\n"
    )

    # Running the wizard again finds the file it wrote last time; asking
    # whether to overwrite it with the very same text only invites a "no".
    if os.path.isfile(init_path):
        with open(init_path, "r", encoding="utf-8") as f:
            if f.read().strip() == code.strip():
                click.echo(click.style("  unchanged:  ", dim=True) + "__init__.py")
                return False

    # Warn before clobbering a developer-authored __init__.py
    if not _confirm_overwrite(init_path, "__init__.py"):
        click.echo(click.style("  skipped:    ", dim=True) + "__init__.py (kept)")
        return False

    os.makedirs(os.path.dirname(init_path), exist_ok=True)
    with open(init_path, "w") as f:
        f.write(code)
    return True


def _extend_migration_scope(
    feature_path: str,
    ns: str,
    feature_name: str,
    extend_models: list[tuple[str, str]],
):
    """Say how the refiner's migrations will cover the columns it injects.

    env.py is not touched. The framework puts in scope the refiner's own
    tables and the columns its mixins inject into the base tables (with
    their indexes and foreign keys), whatever FEATURE_TABLES holds: an
    explicit set only adds tables to that.
    """
    pkg_dir = os.path.join(feature_path, "src", normalize_namespace(ns), feature_name)
    if not os.path.isfile(os.path.join(pkg_dir, "migrations", "env.py")):
        click.echo(
            click.style("  skipped:    ", dim=True) + "migrations/env.py (not found)"
        )
        return
    click.echo(
        click.style("  kept:       ", dim=True)
        + "migrations/env.py (the framework migrates the columns the mixin injects)"
    )


def _scaffold_hooks(
    feature_path: str,
    ns: str,
    feature_name: str,
    fill_hooks: list[str],
    override_hooks: list[str] = (),
):
    """Create a hooks.py for the selected slots.

    A slot the refiner fills gets register_template_hook, which adds to it.
    A hook the refiner declares as an override gets replace_template_hook,
    which takes over the callbacks its base puts in the slot.
    """
    ns_safe = normalize_namespace(ns)
    hooks_path = os.path.join(feature_path, "src", ns_safe, feature_name, "hooks.py")
    override_hooks = list(override_hooks)
    all_hooks = list(fill_hooks) + override_hooks

    # Build function stubs for each hook
    func_lines = []
    register_lines = []
    for hook in all_hooks:
        replaces = hook in override_hooks
        # notes.index.before_list → notes_index_before_list
        func_name = hook.replace(".", "_")
        # Slots pass their context (notes.index.note_extra passes the note),
        # so a stub that takes nothing raised TypeError the first time it ran.
        func_lines.append(f"def {func_name}(*args, **kwargs):")
        if replaces:
            func_lines.append(
                f'    """Replace what the base feature puts in the {hook} slot."""'
            )
        else:
            func_lines.append(f'    """Fill the {hook} slot."""')
        func_lines.append(f'    return render_template("hooks/{func_name}.html")')
        func_lines.append("")
        func_lines.append("")
        helper = "replace_template_hook" if replaces else "register_template_hook"
        register_lines.append(f'{helper}("{hook}", {func_name})')

    helpers = []
    if fill_hooks:
        helpers.append("register_template_hook")
    if override_hooks:
        helpers.append("replace_template_hook")
    code = (
        f"from splent_framework.hooks.template_hooks import {', '.join(helpers)}\n"
        "from flask import render_template\n"
        "\n\n" + "\n".join(func_lines) + "\n".join(register_lines) + "\n"
    )

    # Don't overwrite a hooks.py that already registers something. The
    # scaffold only mentions register_template_hook inside its docstring, so a
    # plain substring test mistook it for real content, skipped the write and
    # still reported the hooks as scaffolded.
    if os.path.isfile(hooks_path):
        with open(hooks_path, "r") as f:
            existing = f.read()
        if re.search(r"^(register|replace)_template_hook\(", existing, re.MULTILINE):
            click.echo(
                click.style("  kept:       ", dim=True)
                + "hooks.py (already registers hooks)"
            )
            return False

    # Warn before clobbering developer-authored hooks.py
    if not _confirm_overwrite(hooks_path, "hooks.py"):
        click.echo(click.style("  skipped:    ", dim=True) + "hooks.py (kept)")
        return False

    os.makedirs(os.path.dirname(hooks_path), exist_ok=True)
    with open(hooks_path, "w") as f:
        f.write(code)

    # The stubs render hooks/<name>.html. Without those files every page
    # holding one of the slots failed with TemplateNotFound until each stub
    # was rewritten, so an empty template goes with each stub.
    tpl_dir = os.path.join(os.path.dirname(hooks_path), "templates", "hooks")
    os.makedirs(tpl_dir, exist_ok=True)
    for hook in all_hooks:
        tpl = os.path.join(tpl_dir, f"{hook.replace('.', '_')}.html")
        if not os.path.exists(tpl):
            what = "Replaces the base's part of" if hook in override_hooks else "Fills"
            with open(tpl, "w", encoding="utf-8") as f:
                f.write(f"{{# {what} the {hook} slot. #}}\n")
    return True


def _clean_scaffold_for_refinement(feature_path: str, ns: str, feature_name: str):
    """Clean up scaffold files that cause false positives in refinement features.

    The feature:create scaffold generates example code in signals.py and
    config.py that feature:contract detects as real signals/env vars.
    Refinement features typically don't need these. A file is replaced only
    while it is still what feature:create wrote (or an empty stub); one that
    holds the developer's code is kept and reported.
    """
    ns_safe = normalize_namespace(ns)
    pkg_dir = os.path.join(feature_path, "src", ns_safe, feature_name)

    for filename, content in [
        (
            "signals.py",
            "# Refinement features typically do not define their own signals.\n",
        ),
        (
            "config.py",
            "# Refinement features typically do not need their own config.\n",
        ),
    ]:
        filepath = os.path.join(pkg_dir, filename)
        if not os.path.isfile(filepath):
            continue
        with open(filepath, "r", encoding="utf-8") as f:
            existing = f.read()
        if existing.strip() == content.strip():
            continue
        if not (
            _is_stub(existing) or existing.strip() in _scaffold_renderings(filepath)
        ):
            click.echo(
                click.style("  kept:       ", dim=True) + f"{filename} (has your code)"
            )
            continue
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)
        click.echo(click.style("  cleaned:    ", dim=True) + filename)


def _scaffold_routes(
    feature_path: str,
    ns: str,
    feature_name: str,
    *,
    base_import: str,
    base_short: str,
    blueprint: str,
    module: str,
) -> bool:
    """Create the route extension module declared under refinement.extends.

    The framework imports it right before the base feature registers its
    blueprint, so it imports only the base blueprint. An existing module is
    never overwritten.
    """
    ns_safe = normalize_namespace(ns)
    path = os.path.join(feature_path, "src", ns_safe, feature_name, f"{module}.py")
    if os.path.exists(path):
        click.echo(
            click.style("  kept:       ", dim=True) + f"{module}.py (already there)"
        )
        return False

    short = feature_name.replace("splent_feature_", "")
    suffix = short
    if suffix.startswith(base_short + "_"):
        suffix = suffix[len(base_short) + 1 :]
    url = f"/{base_short}/{suffix.replace('_', '-')}"
    code = f'''"""Routes {feature_name} adds to the {blueprint} blueprint.

The framework imports this module right before the base feature registers
{blueprint}, so it may import only that blueprint at module level. Import
anything else (services, models, forms) inside the view functions.
"""

from {base_import} import {blueprint}


@{blueprint}.route("{url}", methods=["GET"])
def {short}_index():
    return "{short}"
'''
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(code)
    return True


def _detect_namespace(feature_path: str, default: str) -> str:
    """The namespace directory under a feature's src/, or *default*."""
    src_dir = os.path.join(feature_path, "src")
    if os.path.isdir(src_dir):
        for d in sorted(os.listdir(src_dir)):
            full = os.path.join(src_dir, d)
            if (
                os.path.isdir(full)
                and not d.startswith("__")
                and not d.endswith(".egg-info")
                and "." not in d
            ):
                return d
    return default


# ── Command ──────────────────────────────────────────────────────────────


@click.command(
    "feature:refine",
    short_help="Interactive wizard to configure how a feature extends another.",
)
@click.argument("refiner_name")
@context.requires_product
def feature_refinement(refiner_name):
    """Interactive wizard to set up refinement configuration.

    Reads the base feature's contract, presents its extensible points,
    and generates the [tool.splent.refinement] section in pyproject.toml
    with skeleton code for mixins and replacement services.

    \b
    Examples:
      splent feature:refine splent_feature_notes_tags
    """
    workspace = str(context.workspace())
    product = context.require_app()

    # ── Resolve the refiner feature ──────────────────────────────────
    refiner_path = _resolve_feature_path(workspace, refiner_name, product)
    if not refiner_path:
        click.secho(f"  {refiner_name} not found in workspace.", fg="red")
        raise SystemExit(1)

    refiner_pyproject = os.path.join(refiner_path, "pyproject.toml")
    if not os.path.isfile(refiner_pyproject):
        click.secho(f"  pyproject.toml not found in {refiner_name}.", fg="red")
        raise SystemExit(1)

    # A feature other features refine cannot refine anything (a chain)
    _refuse_if_refined(_get_product_features(workspace, product), refiner_name)

    # A refiner named after a product is a product patch, not variability.
    named_after = product_suffix(refiner_name, workspace)
    if named_after:
        click.secho(f"  {product_suffix_message(refiner_name, named_after)}", fg="red")
        raise SystemExit(1)

    # Check if refinement already configured
    refiner_data = load_toml(refiner_pyproject, what=f"{refiner_name} pyproject.toml")
    existing_refinement = (
        refiner_data.get("tool", {}).get("splent", {}).get("refinement")
    )
    if existing_refinement:
        click.echo()
        click.echo(
            click.style("  Refinement already configured", fg="yellow")
            + f" (refines: {existing_refinement.get('refines', '?')})"
        )
        if not click.confirm("  Overwrite?", default=False):
            return

    # ── Auto-update contracts before reading extensible points ──────
    click.echo()
    click.echo(click.style("  Updating editable feature contracts...", dim=True))
    from splent_cli.commands.feature.feature_contract import update_contract

    features_raw = _get_product_features(workspace, product)
    for feat in features_raw:
        if feat.get("pinned"):
            continue  # pinned features already have their contract from release
        try:
            ns = DEFAULT_NAMESPACE
            src_dir = os.path.join(feat["path"], "src")
            if os.path.isdir(src_dir):
                for d in sorted(os.listdir(src_dir)):
                    full = os.path.join(src_dir, d)
                    if (
                        os.path.isdir(full)
                        and not d.startswith("__")
                        and not d.endswith(".egg-info")
                        and "." not in d
                    ):
                        ns = d
                        break
            update_contract(feat["path"], ns, feat["name"])
        except Exception:
            pass  # skip features that can't be scanned

    # ── Get product features with extensible contracts ───────────────
    # A refiner is never offered as a base: chains of refiners are not
    # supported. Nor is the feature being configured.
    features = _get_product_features(workspace, product)
    refiners = [f for f in features if f["refines"] and f["name"] != refiner_name]
    extensible_features = [
        f
        for f in features
        if f["has_extensible"] and not f["refines"] and f["name"] != refiner_name
    ]

    not_offered = [f for f in refiners if f["has_extensible"]]
    if not extensible_features:
        click.echo()
        click.secho(
            "  No features with extensible points found in this product.", fg="yellow"
        )
        _say_not_offered(not_offered)
        click.echo(
            click.style("  Make sure the base feature has ", dim=True)
            + "[tool.splent.contract.extensible]"
            + click.style(" in its pyproject.toml.", dim=True)
        )
        raise SystemExit(1)

    # ── Step 1: Select base feature ──────────────────────────────────
    click.echo()
    click.secho("  feature:refine", fg="cyan", bold=True)
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))
    click.echo()
    click.secho("  Step 1: Which feature do you want to refine?", bold=True)
    click.echo()

    for i, feat in enumerate(extensible_features, 1):
        ext = feat["extensible"]
        parts = []
        if ext["services"]:
            parts.append(f"{len(ext['services'])} service(s)")
        if ext["models"]:
            parts.append(f"{len(ext['models'])} model(s)")
        if ext["templates"]:
            parts.append(f"{len(ext['templates'])} template(s)")
        if ext["hooks"]:
            parts.append(f"{len(ext['hooks'])} hook(s)")
        if ext["routes"]:
            parts.append("routes")
        summary = ", ".join(parts) if parts else "no extension points"

        click.echo(f"    {i}. {click.style(feat['short'], bold=True)}")
        click.echo(click.style(f"       {summary}", dim=True))

    if not_offered:
        click.echo()
    _say_not_offered(not_offered)

    click.echo()
    base = _choose_base(extensible_features, refiners)

    base_name = base["name"]
    base_short = base["short"]
    ext = base["extensible"]
    provides = _read_provides(base["path"])

    click.echo()
    click.echo(
        click.style("  Refining: ", dim=True) + click.style(base_short, bold=True)
    )

    # What the other refiners of the product already take
    others = [f for f in refiners if f["refines"] == base_name]
    _print_other_refiners(base, others)
    taken = _taken_targets(features, refiner_name, base_name)
    extended_by: dict[str, list[str]] = {}
    for feat in others:
        for model, _ in _claims(feat)["models"]:
            extended_by.setdefault(model, []).append(feat["short"])

    # ── Step 2: Select what to override/extend ───────────────────────
    click.echo()
    click.secho("  Step 2: What do you want to do?", bold=True)
    click.echo()

    override_services: list[tuple[str, str]] = []
    override_templates: list[tuple[str, str]] = []
    override_hooks: list[tuple[str, str]] = []
    extend_models: list[tuple[str, str]] = []
    add_routes: list[tuple[str, str]] = []

    # Determine refiner's short name for generating class names
    refiner_short = refiner_name.replace("splent_feature_", "")
    # Strip the base feature name from the refiner if it starts with it
    # e.g. "notes_tags" refining "notes" → suffix is "tags"
    suffix = refiner_short
    if suffix.startswith(base_short + "_"):
        suffix = suffix[len(base_short) + 1 :]
    elif suffix.startswith(base_short):
        suffix = suffix[len(base_short) :]
    # e.g. "tags" → "Tags" for class name suffixes
    refiner_pascal = (
        "".join(w.capitalize() for w in suffix.split("_")) if suffix else "Ext"
    )

    # ── Models ────────────────────────────────────────────────────────
    if ext["models"]:
        click.echo(
            click.style("  Models", bold=True)
            + click.style(" (extend with mixins)", dim=True)
        )
        selected_models = _multi_select(
            ext["models"],
            "models to extend",
            notes={
                model: f"also extended by {join_names(owners)}"
                for model, owners in extended_by.items()
            },
        )
        for model in selected_models:
            mixin = f"{model}{refiner_pascal}Mixin"
            click.echo(
                click.style("    mixin: ", dim=True)
                + f"{model} <- {click.style(mixin, fg='cyan')}"
            )
            extend_models.append((model, mixin))

    # ── Services ──────────────────────────────────────────────────────
    if ext["services"]:
        click.echo(
            click.style("  Services", bold=True)
            + click.style(" (override with replacement)", dim=True)
        )
        selected_services = _multi_select(
            ext["services"], "services to override", taken=taken["services"]
        )
        for svc in selected_services:
            replacement = f"{svc}With{refiner_pascal}"
            click.echo(
                click.style("    override: ", dim=True)
                + f"{svc} -> {click.style(replacement, fg='cyan')}"
            )
            override_services.append((svc, replacement))

    # ── Templates ─────────────────────────────────────────────────────
    if ext["templates"]:
        click.echo(
            click.style("  Templates", bold=True)
            + click.style(" (override with replacement)", dim=True)
        )
        selected_templates = _multi_select(
            ext["templates"], "templates to override", taken=taken["templates"]
        )
        for tpl in selected_templates:
            override_templates.append((tpl, ""))
            click.echo(click.style("    override: ", dim=True) + tpl)

    # ── Hooks ─────────────────────────────────────────────────────────
    # Separate hooks into two categories:
    #   - Hooks the base feature registers (from provides.hooks) → can be overridden
    #   - Hook slots the base feature offers in templates → can be filled (additive)
    fill_hooks: list[str] = []
    if ext["hooks"]:
        provided_hooks = set(provides.get("hooks", []))
        overridable_hooks = [h for h in ext["hooks"] if h in provided_hooks]
        fillable_hooks = [h for h in ext["hooks"] if h not in provided_hooks]

        if fillable_hooks:
            click.echo(
                click.style("  Hook slots", bold=True)
                + click.style(" (fill with register_template_hook)", dim=True)
            )
            selected_fill = _multi_select(fillable_hooks, "hook slots to fill")
            for hook in selected_fill:
                fill_hooks.append(hook)
                click.echo(click.style("    fill: ", dim=True) + hook)

        if overridable_hooks:
            click.echo(
                click.style("  Hooks", bold=True)
                + click.style(" (override with replace_template_hook)", dim=True)
            )
            selected_hooks = _multi_select(
                overridable_hooks, "hooks to override", taken=taken["hooks"]
            )
            for hook in selected_hooks:
                override_hooks.append((hook, ""))
                click.echo(click.style("    override: ", dim=True) + hook)

    # ── Routes ────────────────────────────────────────────────────────
    if ext["routes"] and provides.get("blueprints"):
        click.echo(
            click.style("  Routes", bold=True)
            + click.style(" (add to existing blueprint)", dim=True)
        )
        if click.confirm(
            "  Add routes to the base feature's blueprint?", default=False
        ):
            bp = (
                provides["blueprints"][0]
                if len(provides["blueprints"]) == 1
                else _multi_select(provides["blueprints"], "blueprint")[0]
                if provides["blueprints"]
                else None
            )
            if bp:
                module = f"routes_{refiner_short}"
                add_routes.append((bp, module))
                click.echo(
                    click.style("    routes: ", dim=True)
                    + f"{bp} <- {click.style(module, fg='cyan')}"
                )

    # ── Check if anything was selected ───────────────────────────────
    total = (
        len(override_services)
        + len(override_templates)
        + len(override_hooks)
        + len(extend_models)
        + len(add_routes)
        + len(fill_hooks)
    )
    if total == 0:
        click.echo()
        click.secho("  Nothing selected. Aborting.", fg="yellow")
        return

    # ── Step 3: Preview and confirm ──────────────────────────────────
    click.echo()
    click.secho("  Step 3: Review", bold=True)
    click.echo(click.style(f"  {'─' * 56}", fg="bright_black"))

    refinement_toml = _generate_refinement_toml(
        base_name,
        override_services,
        override_templates,
        override_hooks,
        extend_models,
        add_routes,
    )

    for line in refinement_toml.strip().splitlines():
        click.echo(f"  {line}")

    click.echo()
    if not click.confirm("  Write to pyproject.toml and scaffold code?", default=True):
        return

    # ── Step 4: Write pyproject.toml ─────────────────────────────────
    # Remove existing refinement block if present
    with open(refiner_pyproject, "r", encoding="utf-8") as f:
        content = f.read()

    content = _strip_refinement_block(content).rstrip() + "\n" + refinement_toml

    # Guard against a bad regex match silently corrupting the file: the result
    # must still parse as TOML before we overwrite anything. Then write
    # atomically with a backup so a failure never truncates pyproject.toml.
    try:
        tomllib.loads(content)
    except tomllib.TOMLDecodeError as e:
        click.secho(
            f"  Refusing to write pyproject.toml: the result is not valid TOML.\n  {e}",
            fg="red",
        )
        raise SystemExit(1)

    backup_file(refiner_pyproject)
    atomic_write(refiner_pyproject, content)

    click.echo(click.style("  pyproject.toml updated.", dim=True))

    # ── Step 5: Scaffold code ────────────────────────────────────────
    # Determine namespace from refiner's pyproject
    ns_raw = (
        refiner_data.get("tool", {})
        .get("splent", {})
        .get("namespace", DEFAULT_NAMESPACE)
    )
    ns = normalize_namespace(ns_raw)

    # Also try to detect from src/ directory structure
    ns = _detect_namespace(refiner_path, ns)

    # Each helper says itself why it left a file alone; "scaffolded" is only
    # claimed for what was actually written.
    for model, mixin in extend_models:
        if _scaffold_mixin(refiner_path, ns, refiner_name, model, mixin):
            click.echo(
                click.style("  scaffolded: ", dim=True) + f"models.py <- {mixin}"
            )

    for target, replacement in override_services:
        if _scaffold_service(refiner_path, ns, refiner_name, target, replacement):
            click.echo(
                click.style("  scaffolded: ", dim=True)
                + f"services.py <- {replacement}"
            )

    if _scaffold_init(
        refiner_path,
        ns,
        refiner_name,
        base_short,
        extend_models,
        override_services,
    ):
        click.echo(click.style("  scaffolded: ", dim=True) + "__init__.py")

    replaced_hooks = [hook for hook, _ in override_hooks]
    if (fill_hooks or replaced_hooks) and _scaffold_hooks(
        refiner_path, ns, refiner_name, fill_hooks, override_hooks=replaced_hooks
    ):
        what = []
        if fill_hooks:
            what.append(f"{len(fill_hooks)} hook slot(s)")
        if replaced_hooks:
            what.append(f"{len(replaced_hooks)} hook override(s)")
        click.echo(
            click.style("  scaffolded: ", dim=True)
            + f"hooks.py <- {' and '.join(what)}, with empty "
            "templates/hooks/*.html"
        )

    if add_routes:
        base_ns = _detect_namespace(base["path"], DEFAULT_NAMESPACE)
        for bp, module in add_routes:
            if _scaffold_routes(
                refiner_path,
                ns,
                refiner_name,
                base_import=f"{base_ns}.{base_name}",
                base_short=base_short,
                blueprint=bp,
                module=module,
            ):
                click.echo(
                    click.style("  scaffolded: ", dim=True)
                    + f"{module}.py <- routes on {bp}"
                )

    # Clean up scaffold files that are not needed for refinement features
    _clean_scaffold_for_refinement(refiner_path, ns, refiner_name)

    # Say how the refiner's migrations cover the columns its mixins inject
    if extend_models:
        _extend_migration_scope(refiner_path, ns, refiner_name, extend_models)

    # ── Update the refiner's own contract ───────────────────────────
    try:
        update_contract(refiner_path, ns, refiner_name)
        click.echo(click.style("  contract updated.", dim=True))
    except Exception:
        pass

    # Everything above ran as root in the CLI container. templates/hooks/ was
    # left root's, and Tutorial 7 asks the reader to add files to it.
    give_tree_to_its_owner(refiner_path)

    # ── Register the refinement in the active product ───────────────
    # A refinement only takes effect once the feature is part of the product
    # (migrations, composition, feature:xray). Add it now so the user does not
    # have to remember a separate `feature:add`. Reuse the org convention of the
    # existing product features; idempotent (feature:add is a no-op if present).
    try:
        from splent_cli.commands.feature.feature_add import feature_add

        org = ns
        product_pyproject = os.path.join(workspace, product, "pyproject.toml")
        existing = read_features_from_data(
            load_toml(product_pyproject, what="product pyproject.toml")
        )
        for entry in existing:
            if "/" in entry:
                org = entry.split("/", 1)[0]
                break

        click.echo()
        feature_add.callback(f"{org}/{refiner_name}", env_scope=None)
    except SystemExit:
        raise
    except Exception as exc:
        click.secho(
            f"  note: could not auto-add to product ({exc}). "
            f"Run: splent feature:add {ns}/{refiner_name}",
            fg="yellow",
        )

    click.echo()
    click.secho("  done.", fg="green")
    click.echo()


cli_command = feature_refinement
