"""
spl:add-feature, Add a feature to an SPL with auto-detected dependency constraints.
"""

import os
import re

import click

from splent_cli.utils.feature_package import package_dir
from splent_cli.utils.refs import FEATURE_PREFIX
from splent_cli.services import context, line_model
from splent_cli.services.model_review import breakable
from splent_cli.commands.spl.spl_utils import _editable_uvl, _resolve_source
from splent_cli.utils.feature_utils import (
    editable_feature_dir,
    local_ref,
    normalize_namespace,
)
from splent_cli.utils.io_utils import atomic_write, backup_file
from splent_cli.utils import project_toml
from splent_cli.utils.cache_utils import features_cache

DEFAULT_ORG = "splent-io"


def _parse_uvl_packages(uvl_path: str) -> dict[str, str]:
    """Return {short_name: package_name} from UVL feature declarations."""
    with open(line_model.whole(uvl_path), encoding="utf-8") as f:
        text = f.read()
    result = {}
    for m in re.finditer(r"(\w+)\s*\{([^}]*)\}", text):
        short = m.group(1)
        pkg_m = re.search(r"package\s+'([^']+)'", m.group(2))
        if pkg_m:
            result[short] = pkg_m.group(1)
    return result


#: What UVL accepts as a feature name, and so what a short name must be.
UVL_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _parsed_features(uvl_path: str) -> set[str] | None:
    """Feature names the real UVL parser reads from *uvl_path*.

    None when flamapy is not installed, and the callers then fall back to the
    regex check. Raises click.ClickException when the file does not parse.
    The regex in _parse_uvl_packages only finds declarations, so it accepts a
    model the parser rejects, which is what every product derivation runs.
    """
    try:
        import flamapy.core  # noqa: F401
    except ImportError:
        return None
    from splent_cli.commands.uvl.uvl_utils import list_all_features_from_uvl

    names, _ = list_all_features_from_uvl(uvl_path)
    return set(names)


def _build_table_to_feature(
    workspace: str, package_map: dict[str, str]
) -> dict[str, str]:
    """Scan all features' models.py and return {table_name: short_name}.

    Uses SQLAlchemy convention: class MyModel → table 'my_model'.
    """
    table_map = {}
    for short, pkg in package_map.items():
        # Check workspace root
        models_path = str(
            package_dir(os.path.join(workspace, pkg), pkg, "splent_io") / "models.py"
        )
        if not os.path.isfile(models_path):
            # Check any cached version
            cache_org = str(features_cache(workspace, "splent_io"))
            if os.path.isdir(cache_org):
                for entry in sorted(os.listdir(cache_org)):
                    if entry.startswith(f"{pkg}@"):
                        candidate = os.path.join(
                            cache_org, entry, "src", "splent_io", pkg, "models.py"
                        )
                        if os.path.isfile(candidate):
                            models_path = candidate
                            break

        if not os.path.isfile(models_path):
            continue

        with open(models_path) as f:
            content = f.read()

        # Find class names inheriting db.Model
        for cls_name in re.findall(r"class\s+(\w+)\s*\([^)]*db\.Model[^)]*\)", content):
            # SQLAlchemy convention: CamelCase → snake_case table name
            table = re.sub(r"(?<!^)(?=[A-Z])", "_", cls_name).lower()
            table_map[table] = short

    return table_map


def _parse_reference(reference: str) -> tuple[str | None, str, str | None]:
    """*reference* as ``(org, package, version)``.

    Takes what the other feature commands take, ``org/splent_feature_x@v1``,
    ``splent_feature_x`` or the short name ``x``, with or without a forge
    host in front. The org is None when the reference does not name one.
    """
    base, _, version = local_ref(reference.strip()).partition("@")
    org, _, name = base.rpartition("/")
    if name and not name.startswith(FEATURE_PREFIX):
        name = f"{FEATURE_PREFIX}{name}"
    return org or None, name, version or None


def _locate_feature(
    workspace: str, package: str, org: str | None
) -> tuple[str, str] | None:
    """Where the code of *package* is, as ``(path, namespace folder)``.

    The editable copy first, whatever its folder is called, then a folder
    named after the package, then the newest cached version.
    """
    namespace = normalize_namespace(org) if org else None
    found = editable_feature_dir(workspace, package, namespace)
    if found:
        src = os.path.join(found, "src")
        spaces = (
            [
                entry
                for entry in sorted(os.listdir(src))
                if os.path.isdir(os.path.join(src, entry, package))
            ]
            if os.path.isdir(src)
            else []
        )
        return found, (spaces[0] if spaces else namespace or "splent_io")

    namespace = namespace or "splent_io"
    root_copy = os.path.join(workspace, package)
    if os.path.isdir(root_copy):
        return root_copy, namespace

    cached = str(features_cache(workspace, namespace))
    if os.path.isdir(cached):
        versions = sorted(
            entry for entry in os.listdir(cached) if entry.startswith(f"{package}@")
        )
        if versions:
            return os.path.join(cached, versions[-1]), namespace
    return None


def _scan_feature_deps(
    feature_path: str,
    feature_pkg: str,
    all_packages: set[str],
    table_to_feature: dict[str, str],
    pkg_to_short: dict[str, str],
    namespace: str = "splent_io",
) -> set[str]:
    """Scan a feature's source for dependencies. Returns set of short_names."""
    deps = set()

    # Refinement features declare the feature they refine in pyproject.toml
    # ([tool.splent.refinement].refines). That is a hard dependency — the base
    # feature must load first — so surface it as a constraint even when there is
    # no Python import or FK between them.
    pyproject_path = os.path.join(feature_path, "pyproject.toml")
    if os.path.isfile(pyproject_path):
        try:
            with open(pyproject_path, "rb") as fh:
                pydata = project_toml.load(fh)
            refines = (
                pydata.get("tool", {})
                .get("splent", {})
                .get("refinement", {})
                .get("refines")
            )
            if refines and refines != feature_pkg and refines in all_packages:
                short = pkg_to_short.get(refines)
                if short:
                    deps.add(short)
        except Exception:
            pass

    src_dir = str(package_dir(feature_path, feature_pkg, namespace))
    if not os.path.isdir(src_dir):
        return deps

    for root, _, files in os.walk(src_dir):
        for f in files:
            filepath = os.path.join(root, f)
            try:
                with open(filepath, "r", encoding="utf-8") as fh:
                    content = fh.read()
            except Exception:
                continue

            if f.endswith(".py"):
                # Python imports
                for match in re.findall(
                    r"(?:from|import)\s+splent_io\.(splent_feature_\w+)", content
                ):
                    if match != feature_pkg and match in all_packages:
                        short = pkg_to_short.get(match)
                        if short:
                            deps.add(short)

                # FK references: db.ForeignKey("table.column")
                for fk_ref in re.findall(
                    r'db\.ForeignKey\s*\(\s*["\'](\w+)\.\w+["\']', content
                ):
                    owner = table_to_feature.get(fk_ref)
                    if owner:
                        deps.add(owner)

            elif f.endswith(".html"):
                # Template url_for references
                for bp_name in re.findall(r"url_for\s*\(\s*['\"](\w+)\.", content):
                    candidate_pkg = f"splent_feature_{bp_name}"
                    if candidate_pkg in all_packages and candidate_pkg != feature_pkg:
                        short = pkg_to_short.get(candidate_pkg)
                        if short:
                            deps.add(short)

    return deps


def _worth_a_rule(uvl_path: str, deps: set[str]) -> tuple[set[str], list[str]]:
    """The DEPS some product goes without, which need a constraint, and the
    ones every product has."""
    if not deps or _parsed_features(uvl_path) is None:
        return deps, []
    from splent_cli.commands.uvl.uvl_utils import read_model_tree

    root = read_model_tree(uvl_path).root
    needed = {b for _, b in breakable(uvl_path, [(root, dep) for dep in sorted(deps)])}
    return needed, sorted(deps - needed)


@click.command(
    "spl:add-feature",
    short_help="Add a feature to an SPL with auto-detected constraints.",
)
@click.argument("spl_name")
@click.argument("feature")
@click.option(
    "--org",
    default=None,
    help="Feature organization, when FEATURE does not name one (default: splent-io).",
)
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation prompts.")
@context.requires_detached
def spl_add_feature(spl_name, feature, org, yes):
    """Add a feature to an SPL, scanning its code for dependency constraints.

    FEATURE is written like in a product, org/splent_feature_notes, or just
    splent_feature_notes or notes. A version after @ is ignored, because the
    model names features without one.

    \b
    Examples:
      splent spl:add-feature sample_splent_spl notes
      splent spl:add-feature sample_splent_spl acme/splent_feature_notes --yes
    """
    workspace = str(context.workspace())
    named_org, feature_package, version = _parse_reference(feature)
    if named_org and org and normalize_namespace(named_org) != normalize_namespace(org):
        raise click.UsageError(
            f"{feature} names the organization {named_org}, but --org says {org}."
        )
    org = named_org or org or DEFAULT_ORG

    _, uvl_path = _resolve_source(spl_name)

    # Parse existing UVL
    package_map = _parse_uvl_packages(uvl_path)
    pkg_to_short = {v: k for k, v in package_map.items()}
    all_packages = set(package_map.values())

    short_name = feature_package[len(FEATURE_PREFIX) :]

    # The short name becomes the feature's name in the model, and UVL reads
    # nothing else. A hyphen used to land in the file, pass the regex check
    # below and leave a model that no product could derive from.
    if not UVL_IDENTIFIER.fullmatch(short_name):
        click.secho(
            f"  '{short_name}' is not a valid UVL feature name. Use letters, "
            "digits and underscores, starting with a letter or underscore, "
            "in the part of the package after splent_feature_.",
            fg="red",
        )
        raise SystemExit(1)

    # Check if already declared
    if feature_package in all_packages:
        click.secho(
            f"  ℹ️  {short_name} is already declared in {spl_name}.", fg="yellow"
        )
        return

    click.echo()
    click.echo(click.style(f"  Adding {short_name} to {spl_name}", bold=True))
    click.echo()

    # Build table→feature map for FK detection
    table_to_feature = _build_table_to_feature(workspace, package_map)

    if version:
        click.echo(f"  The model has no versions, so @{version} is left out.")

    located = _locate_feature(workspace, feature_package, named_org)
    if located is None:
        click.secho(
            f"  ❌ {feature_package} not found in the workspace or the cache. "
            "Run feature:clone for it first.",
            fg="red",
        )
        raise SystemExit(1)
    feature_path, namespace = located

    click.echo("  Scanning for dependencies...")
    detected_deps = _scan_feature_deps(
        feature_path,
        feature_package,
        all_packages,
        table_to_feature,
        pkg_to_short,
        namespace,
    )

    detected_deps, always = _worth_a_rule(line_model.whole(uvl_path), detected_deps)
    if always:
        click.echo(
            f"  It needs {', '.join(always)}, which every product has, so the "
            "model needs no rule."
        )
    if detected_deps:
        click.echo()
        click.echo("  Detected dependencies:")
        for dep in sorted(detected_deps):
            click.echo(f"    {short_name} => {dep}")
        click.echo()
    elif not always:
        click.echo("  No dependencies detected.")
        click.echo()

    # Confirm
    if not yes and not click.confirm(
        f"  Add '{short_name}' to {spl_name}?", default=True
    ):
        click.echo("  ❎ Cancelled.")
        return

    # Never into the cache: a model that only exists there is copied to the
    # working copy first, and the edit goes to the copy.
    uvl_path = _editable_uvl(spl_name, uvl_path)

    # Write to UVL
    with open(uvl_path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()

    # Locate the (optional) "constraints" header and an existing "optional" group.
    # A fresh SPL has neither. UVL rejects an EMPTY "constraints" section, so we
    # only create that section when there is at least one constraint to add.
    constraints_idx = next(
        (i for i, line in enumerate(lines) if line.strip() == "constraints"), None
    )
    # The "optional" group the feature joins: the last one directly under the
    # root (two tabs). Matching any line reading "optional" used to pick a
    # nested group, or none, and then inserted just before "constraints",
    # which in a model whose last group is mandatory (the sample line ends
    # with the mandatory session_type) made the new feature mandatory.
    features_end = constraints_idx if constraints_idx is not None else len(lines)
    optional_idx = next(
        (i for i in range(features_end - 1, -1, -1) if lines[i] == "\t\toptional"),
        None,
    )

    # Insert the feature under a SINGLE shared "optional" group, reusing it if it
    # already exists (so repeated calls don't emit multiple 'optional' headers,
    # which produced invalid UVL). It goes right after that group's last child,
    # or into a new group at the end of the features block. Indentation is tabs
    # throughout, consistent with spl:create.
    feature_decl = f"\t\t\t{short_name} {{org '{org}', package '{feature_package}'}}"
    if optional_idx is not None:
        feat_at = optional_idx + 1
        while feat_at < features_end and lines[feat_at].startswith("\t\t\t"):
            feat_at += 1
        lines.insert(feat_at, feature_decl)
        if constraints_idx is not None:
            constraints_idx += 1
    else:
        lines.insert(features_end, "\t\toptional")
        lines.insert(features_end + 1, feature_decl)
        if constraints_idx is not None:
            constraints_idx += 2

    # Add constraints, creating the section on demand (never leave it empty).
    if detected_deps:
        if constraints_idx is None:
            lines.append("constraints")
            constraints_idx = len(lines) - 1
        ci = constraints_idx
        for dep in sorted(detected_deps):
            ci += 1
            lines.insert(ci, f"\t{short_name} => {line_model.name_in(uvl_path, dep)}")

    # Back up the original UVL, then write atomically so a crash mid-write can
    # never leave a half-written / truncated model.
    bak = backup_file(uvl_path, ".bak")
    new_text = "\n".join(lines) + "\n"
    atomic_write(uvl_path, new_text)

    # Post-write validation: re-parse the file and confirm the feature (and any
    # constraints) actually landed as expected. If the structure is not what we
    # produced, restore from the backup and report clearly instead of leaving a
    # silently corrupted model behind.
    try:
        written_packages = _parse_uvl_packages(uvl_path)
        parsed = _parsed_features(uvl_path)
    except Exception as exc:  # noqa: BLE001 - re-read should not normally fail
        written_packages, parsed = {}, None
        parse_error = exc
    else:
        parse_error = None

    landed = feature_package in set(written_packages.values()) and (
        parsed is None or short_name in parsed
    )
    if parse_error is not None or not landed:
        if bak is not None:
            atomic_write(uvl_path, bak.read_text(encoding="utf-8"))
        detail = (
            f" ({parse_error})"
            if parse_error is not None
            else " (feature not found after write)"
        )
        click.secho(
            f"  ❌ UVL did not validate after editing{detail}.\n"
            f"     The original was restored"
            + (f" from {bak}." if bak is not None else ".")
            + "\n     The model layout was not what this command expects; "
            "add the feature manually.",
            fg="red",
        )
        raise SystemExit(1)

    click.echo()
    click.secho(f"  ✅ Feature '{short_name}' added to {spl_name}.", fg="green")
    click.echo(f"     Model: {os.path.relpath(uvl_path, workspace)}")
    if detected_deps:
        click.echo(
            f"     Constraints: {', '.join(f'{short_name} => {d}' for d in sorted(detected_deps))}"
        )
    click.echo()


cli_command = spl_add_feature
