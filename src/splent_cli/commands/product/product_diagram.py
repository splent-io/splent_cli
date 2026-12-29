"""
product:diagram, Generate PlantUML diagrams of the product's feature model.

Two diagram modes:
  - Feature model (default): component diagram with UVL tree + contracts
  - Class diagram (--classes): UML class diagram from SQLAlchemy models

Outputs:
  - .puml file (always)
  - .pdf  (--pdf), .png (--png), .svg (--svg)
"""

import glob
import os
import re
import shutil
import tempfile

import click

from splent_cli.commands.uvl.uvl_utils import extract_implications_from_uvl_text
from splent_cli.services import context
from splent_cli.utils import proc
from splent_cli.utils.feature_requirements import requirement_names
from splent_cli.utils.feature_utils import normalize_namespace
from splent_framework.utils.pyproject_reader import PyprojectReader
from splent_cli.utils import project_toml


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def _puml_text(value) -> str:
    """Make *value* safe inside a PlantUML label or line.

    A double quote would close the label, and a real newline would start a new
    PlantUML line (a ``!include`` among them), so the quote becomes an HTML
    entity and a newline becomes PlantUML's own ``\\n``.
    """
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return text.replace('"', "&#34;").replace("\n", "\\n")


def _strip_uvl_comment(line: str) -> str:
    """Drop a UVL ``//`` comment, whole line or trailing."""
    return re.sub(r"(^|\s)//.*$", "", line).rstrip()


def _implications(constraints: list[str]) -> list[tuple[str, str]]:
    """The simple ``A => B`` constraints, the only ones drawn as arrows.

    Negations and compound expressions have no arrow form and are skipped.
    """
    text = "\n".join(_strip_uvl_comment(c) for c in constraints)
    return extract_implications_from_uvl_text(text)


# ---------------------------------------------------------------------------
# UVL parser
# ---------------------------------------------------------------------------

# Group keywords of the UVL tree. The children of a group take its keyword as
# their cardinality; a group cardinality such as [1..2] reads like an 'or'.
_UVL_GROUPS = ("mandatory", "optional", "alternative", "or")
_DEFAULT_CARDINALITY = "optional"


def _parse_uvl(uvl_path: str) -> dict:
    """Return {features: [{name, package, org, cardinality}], constraints: [str]}.

    ``cardinality`` is the keyword of the closest enclosing group: mandatory,
    optional, alternative or or. ``constraints`` holds the simple ``A => B``
    implications, with comments removed.
    """
    with open(uvl_path, "r", encoding="utf-8") as f:
        text = f.read()

    features = []
    constraint_lines = []
    in_features = False
    in_constraints = False
    # (indent, keyword) of each open group, innermost last
    groups: list[tuple[int, str]] = []

    for line in text.splitlines():
        line = _strip_uvl_comment(line)
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip())

        if stripped == "features":
            in_features, in_constraints = True, False
            groups = []
            continue
        if stripped == "constraints":
            in_features, in_constraints = False, True
            continue

        if in_features:
            group = stripped
            if re.fullmatch(r"\[\s*\d+\s*(\.\.\s*(\d+|\*)\s*)?\]", stripped):
                group = "or"
            if group in _UVL_GROUPS:
                # A group closes every group at its own depth or deeper.
                while groups and groups[-1][0] >= indent:
                    groups.pop()
                groups.append((indent, group))
                continue
            # A feature closes the groups nested deeper than itself.
            while groups and groups[-1][0] > indent:
                groups.pop()
            m = re.match(r"(\w+)\s*\{([^}]*)\}", stripped)
            if m:
                attrs = m.group(2)
                org_m = re.search(r"org\s+'([^']+)'", attrs)
                pkg_m = re.search(r"package\s+'([^']+)'", attrs)
                features.append(
                    {
                        "name": m.group(1),
                        "package": pkg_m.group(1) if pkg_m else "",
                        "org": org_m.group(1) if org_m else "",
                        "cardinality": groups[-1][1]
                        if groups
                        else _DEFAULT_CARDINALITY,
                    }
                )

        if in_constraints:
            constraint_lines.append(stripped)

    constraints = [f"{a} => {b}" for a, b in _implications(constraint_lines)]
    return {"features": features, "constraints": constraints}


# ---------------------------------------------------------------------------
# Contract reader
# ---------------------------------------------------------------------------


def _read_contract(feature_path: str) -> dict | None:
    pyproject = os.path.join(feature_path, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return None
    with open(pyproject, "rb") as f:
        data = project_toml.load(f)
    return data.get("tool", {}).get("splent", {}).get("contract")


def _resolve_feature_path(
    workspace: str, product: str, org: str, package: str
) -> str | None:
    """The feature's directory under <product>/features/<org>/, or None.

    An entry is the package itself (editable) or ``<package>@<version>``; a
    longer sibling such as ``<package>_ldap`` is not a match.
    """
    if not package:
        return None
    org_safe = normalize_namespace(org)
    features_dir = os.path.join(workspace, product, "features", org_safe)
    if not os.path.isdir(features_dir):
        return None
    for entry in sorted(os.listdir(features_dir)):
        if entry == package or entry.startswith(package + "@"):
            return os.path.abspath(os.path.join(features_dir, entry))
    return None


# ---------------------------------------------------------------------------
# Model parser — extracts classes, attributes, FKs, relationships from .py
# ---------------------------------------------------------------------------

_COL_TYPE_MAP = {
    "Integer": "int",
    "String": "str",
    "Text": "str",
    "Boolean": "bool",
    "DateTime": "datetime",
    "Float": "float",
    "Date": "date",
    "Time": "time",
    "LargeBinary": "bytes",
}


def _parse_models(models_path: str) -> list[dict]:
    """Parse a models.py file and extract class info.

    Returns list of:
      {name, table, attributes: [{name, type, pk, nullable, unique}],
       methods: [str], fks: [{column, target_table, target_col}],
       relationships: [{name, target, uselist}]}
    """
    if not os.path.isfile(models_path):
        return []

    with open(models_path, "r", encoding="utf-8") as f:
        text = f.read()

    # Join continuation lines (lines starting with whitespace after an assignment)
    # so multi-line db.Column(...) definitions become single lines
    joined_lines = []
    for line in text.splitlines():
        if (
            joined_lines
            and line
            and line[0] in (" ", "\t")
            and not line.strip().startswith(("class ", "def ", "@", "#"))
        ):
            if "=" not in line.lstrip() or joined_lines[-1].rstrip().endswith(
                (",", "(")
            ):
                joined_lines[-1] += " " + line.strip()
                continue
        joined_lines.append(line)
    text = "\n".join(joined_lines)

    classes = []
    # Split by class definition (with or without parentheses for mixins)
    class_blocks = re.split(r"^(class \w+(?:\(.*?\))?:)", text, flags=re.MULTILINE)

    i = 1
    while i < len(class_blocks):
        header = class_blocks[i]
        body = class_blocks[i + 1] if i + 1 < len(class_blocks) else ""
        i += 2

        class_m = re.match(r"class (\w+)", header)
        if not class_m:
            continue
        class_name = class_m.group(1)

        attributes = []
        methods = []
        fks = []
        relationships = []
        table = None

        for line in body.splitlines():
            stripped = line.strip()

            # __tablename__ = "..."
            table_m = re.match(r"""__tablename__\s*=\s*["']([^"']+)["']""", stripped)
            if table_m:
                table = table_m.group(1)
                continue

            # db.Column(...)
            col_m = re.match(r"(\w+)\s*=\s*db\.Column\((.+)\)", stripped)
            if col_m:
                attr_name = col_m.group(1)
                col_args = col_m.group(2)

                # Type
                type_m = re.search(r"db\.(\w+)", col_args)
                raw_type = type_m.group(1) if type_m else "?"
                attr_type = _COL_TYPE_MAP.get(raw_type, raw_type)

                pk = "primary_key=True" in col_args
                nullable = "nullable=False" not in col_args and not pk
                unique = "unique=True" in col_args

                attributes.append(
                    {
                        "name": attr_name,
                        "type": attr_type,
                        "pk": pk,
                        "nullable": nullable,
                        "unique": unique,
                    }
                )

                # Foreign key
                fk_m = re.search(
                    r"""db\.ForeignKey\(\s*["'](\w+)\.(\w+)["']""", col_args
                )
                if fk_m:
                    fks.append(
                        {
                            "column": attr_name,
                            "target_table": fk_m.group(1),
                            "target_col": fk_m.group(2),
                        }
                    )
                continue

            # db.relationship(...)
            rel_m = re.match(r"(\w+)\s*=\s*db\.relationship\((.+)\)", stripped)
            if rel_m:
                rel_name = rel_m.group(1)
                rel_args = rel_m.group(2)
                # Target can be unquoted (User) or quoted ("User" / 'User')
                target_m = re.match(r"""\s*[\"']?(\w+)[\"']?""", rel_args)
                target = target_m.group(1) if target_m else None
                if not target:
                    continue
                uselist = "uselist=False" not in rel_args
                relationships.append(
                    {
                        "name": rel_name,
                        "target": target,
                        "uselist": uselist,
                    }
                )
                continue

            # Methods (def ...)
            method_m = re.match(r"def (\w+)\(self.*?\)", stripped)
            if method_m:
                mname = method_m.group(1)
                if not mname.startswith("_"):
                    methods.append(mname)

        classes.append(
            {
                "name": class_name,
                "table": table,
                "attributes": attributes,
                "methods": methods,
                "fks": fks,
                "relationships": relationships,
            }
        )

    return classes


# ---------------------------------------------------------------------------
# PlantUML generators
# ---------------------------------------------------------------------------


def _puml_join(values) -> str:
    """Comma-joined contract values, each made safe for a label."""
    if isinstance(values, (str, bytes)):
        values = [values]
    return ", ".join(_puml_text(v) for v in values)


def _generate_feature_puml(product_name: str, uvl_data: dict, contracts: dict) -> str:
    """Feature model component diagram."""
    lines = [
        "@startuml",
        f"title {_puml_text(product_name)} · Feature Model",
        "",
        "skinparam packageStyle rectangle",
        "skinparam componentStyle rectangle",
        "skinparam defaultFontSize 11",
        "skinparam shadowing false",
        "skinparam linetype ortho",
        "",
        f'package "{_puml_text(product_name)}" as product {{',
    ]

    for feat in uvl_data["features"]:
        name = feat["name"]
        package = feat["package"]
        card = feat["cardinality"]
        if card not in _UVL_GROUPS:
            card = _DEFAULT_CARDINALITY
        stereotype = f"<<{card}>>"
        contract = contracts.get(package)

        details = []
        if contract:
            provides = contract.get("provides", {})
            requires = contract.get("requires", {})
            for label, key in [
                ("Models", "models"),
                ("Routes", "routes"),
                ("Blueprints", "blueprints"),
                ("Services", "services"),
                ("Hooks", "hooks"),
                ("Docker", "docker"),
            ]:
                vals = provides.get(key, [])
                if vals:
                    details.append(f"**{label}**: {_puml_join(vals)}")
            env_vars = requires.get("env_vars", [])
            if env_vars:
                details.append(f"**Env vars**: {_puml_join(env_vars)}")
            config_keys = requires.get("config_keys", [])
            if config_keys:
                details.append(f"**Config keys**: {_puml_join(config_keys)}")
            # Names only: an entry may carry a version specifier
            # ("auth>=1.20.0"), which the diagram has no use for.
            req_features = requirement_names(requires.get("features", []))
            if req_features:
                details.append(f"**Requires**: {_puml_join(req_features)}")

        detail_block = "\\n".join(details) if details else ""
        description = contract.get("description", "") if contract else ""
        description = _puml_text(description or "")
        lines.append(
            f'  component "{_puml_text(name)}\\n{stereotype}\\n---\\n{description}\\n{detail_block}" as {name}'
        )

    lines.append("}")
    lines.append("")

    for src, dst in _implications(uvl_data["constraints"]):
        lines.append(f"{src} ..> {dst} : requires")

    lines.extend(["", "@enduml"])
    return "\n".join(lines)


def _generate_class_puml(
    product_name: str, all_models: dict[str, list[dict]], uvl_data: dict
) -> str:
    """UML class diagram from parsed SQLAlchemy models."""
    lines = [
        "@startuml",
        f"title {_puml_text(product_name)} · Class Diagram",
        "",
        "skinparam classAttributeIconSize 0",
        "skinparam defaultFontSize 11",
        "skinparam shadowing false",
        "skinparam linetype ortho",
        "",
        "hide empty methods",
        "",
    ]

    # Collect all class names → feature for package grouping
    class_to_feature: dict[str, str] = {}
    # Table name → class name mapping for FK resolution
    table_to_class: dict[str, str] = {}

    for feat_name, models in all_models.items():
        for model in models:
            class_to_feature[model["name"]] = feat_name
            # Default table name: class name in snake case
            table_name = re.sub(r"(?<!^)(?=[A-Z])", "_", model["name"]).lower()
            table_to_class.setdefault(table_name, model["name"])
    # An explicit __tablename__ wins over a snake-case guess
    for models in all_models.values():
        for model in models:
            if model.get("table"):
                table_to_class[model["table"]] = model["name"]

    # Group classes by feature package
    for feat_name, models in all_models.items():
        if not models:
            continue

        # Find UVL short name for the feature
        short_name = feat_name
        for f in uvl_data.get("features", []):
            if f["package"] == feat_name:
                short_name = f["name"]
                break

        lines.append(f'package "{_puml_text(short_name)}" <<Feature>> {{')

        for model in models:
            lines.append(f"  class {model['name']} {{")

            # Attributes
            for attr in model["attributes"]:
                visibility = "+" if not attr["name"].startswith("_") else "-"
                stereo = ""
                if attr["pk"]:
                    stereo = " <<PK>>"
                elif attr["unique"]:
                    stereo = " <<unique>>"

                nullable = "" if not attr["nullable"] else "?"
                lines.append(
                    f"    {visibility} {attr['name']} : {attr['type']}{nullable}{stereo}"
                )

            # Separator if there are methods
            if model["methods"]:
                lines.append("    ..")
                for method in model["methods"]:
                    lines.append(f"    + {method}()")

            lines.append("  }")

        lines.append("}")
        lines.append("")

    # Relationships — deduplicate by class pair
    drawn_pairs: set[frozenset] = set()
    # Collect all FK and relationship info first
    all_rels: list[
        tuple[str, str, str, str]
    ] = []  # (source, target, label, cardinality)

    # Foreign keys first, from every model: they know the direction, so they
    # win over a relationship drawn for the same pair of classes.
    for models in all_models.values():
        for model in models:
            for fk in model["fks"]:
                target_class = table_to_class.get(fk["target_table"])
                if not target_class:
                    continue
                fk_attr = next(
                    (a for a in model["attributes"] if a["name"] == fk["column"]),
                    None,
                )
                card = '"1" -- "1"' if (fk_attr and fk_attr["unique"]) else '"1" -- "*"'
                all_rels.append((target_class, model["name"], fk["column"], card))

    for models in all_models.values():
        for model in models:
            # Tables this model points at through its own foreign keys: a
            # relationship to one of them is the many-to-one side, already
            # drawn by the FK, and would come out reversed as "1" -- "*".
            fk_tables = {fk["target_table"] for fk in model["fks"]}
            for rel in model.get("relationships", []):
                rel_tables = {
                    t for t, c in table_to_class.items() if c == rel["target"]
                }
                if fk_tables & rel_tables:
                    continue
                card = '"1" -- "1"' if not rel["uselist"] else '"1" -- "*"'
                all_rels.append((model["name"], rel["target"], rel["name"], card))

    for source, target, label, card in all_rels:
        pair = frozenset((source, target))
        if pair in drawn_pairs:
            continue
        drawn_pairs.add(pair)
        lines.append(f"{source} {card} {target} : {label}")

    lines.extend(["", "@enduml"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Dependency graph generator
# ---------------------------------------------------------------------------


_DEPS_COLORS = {
    "mandatory": "#2E86C1",
    "optional": "#AED6F1",
    "alternative": "#F5B041",
    "or": "#82E0AA",
}
_DEPS_LEGEND = (
    ("mandatory", "Mandatory"),
    ("optional", "Optional"),
    ("alternative", "Alternative (pick one)"),
    ("or", "Or group (pick at least one)"),
)


def _generate_deps_puml(product_name: str, uvl_data: dict) -> str:
    """Clean dependency graph, just nodes and arrows."""
    lines = [
        "@startuml",
        f"title {_puml_text(product_name)} · Feature Dependencies",
        "",
        "skinparam defaultFontSize 12",
        "skinparam shadowing false",
        "skinparam roundCorner 10",
        "skinparam componentStyle rectangle",
        "left to right direction",
        "",
    ]

    for feat in uvl_data["features"]:
        name = feat["name"]
        card = feat["cardinality"]
        color = _DEPS_COLORS.get(card, _DEPS_COLORS[_DEFAULT_CARDINALITY])
        lines.append(f"[{name}] as {name} {color}")

    lines.append("")

    for src, dst in _implications(uvl_data["constraints"]):
        lines.append(f"{src} --> {dst} : requires")

    lines.append("")

    # Legend
    lines.append("legend right")
    for card, label in _DEPS_LEGEND:
        lines.append(f"  <{_DEPS_COLORS[card]}> {label}")
    lines.append("endlegend")

    lines.extend(["", "@enduml"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Deployment diagram generator
# ---------------------------------------------------------------------------


def _parse_compose(compose_path: str) -> dict:
    """Parse a docker-compose YAML and return service info."""
    import yaml

    with open(compose_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data.get("services", {})


def _generate_deployment_puml(
    product_name: str,
    workspace: str,
    product_dir: str,
    uvl_data: dict,
    feature_paths: dict[str, str],
) -> str:
    """Deployment diagram from docker-compose files."""
    lines = [
        "@startuml",
        f"title {_puml_text(product_name)} · Deployment Diagram",
        "",
        "skinparam defaultFontSize 11",
        "skinparam shadowing false",
        "skinparam nodeStyle rectangle",
        "",
    ]

    all_services: list[dict] = []

    # Product docker-compose
    product_compose = os.path.join(product_dir, "docker", "docker-compose.dev.yml")
    if not os.path.isfile(product_compose):
        product_compose = os.path.join(product_dir, "docker", "docker-compose.yml")

    if os.path.isfile(product_compose):
        services = _parse_compose(product_compose)
        for svc_name, svc_cfg in services.items():
            all_services.append(
                {
                    "name": svc_name,
                    "source": product_name,
                    "image": svc_cfg.get("image", "Dockerfile"),
                    "ports": svc_cfg.get("ports", []),
                    "depends_on": svc_cfg.get("depends_on", []),
                    "volumes": svc_cfg.get("volumes", []),
                    "container_name": svc_cfg.get("container_name", svc_name),
                }
            )

    # Feature docker-compose files
    for feat in uvl_data["features"]:
        fpath = feature_paths.get(feat["package"])
        if not fpath:
            continue
        docker_dir = os.path.join(fpath, "docker")
        if not os.path.isdir(docker_dir):
            continue
        # Try dev first, then generic
        for fname in ("docker-compose.dev.yml", "docker-compose.yml"):
            compose_f = os.path.join(docker_dir, fname)
            if os.path.isfile(compose_f):
                services = _parse_compose(compose_f)
                for svc_name, svc_cfg in services.items():
                    all_services.append(
                        {
                            "name": svc_name,
                            "source": feat["name"],
                            "image": svc_cfg.get("image", "Dockerfile"),
                            "ports": svc_cfg.get("ports", []),
                            "depends_on": svc_cfg.get("depends_on", []),
                            "volumes": svc_cfg.get("volumes", []),
                            "container_name": svc_cfg.get("container_name", svc_name),
                        }
                    )
                break

    # CLI container
    cli_compose = os.path.join(workspace, "splent_cli", "docker", "docker-compose.yml")
    if os.path.isfile(cli_compose):
        services = _parse_compose(cli_compose)
        for svc_name, svc_cfg in services.items():
            all_services.append(
                {
                    "name": svc_name,
                    "source": "splent_cli",
                    "image": svc_cfg.get("image", "Dockerfile"),
                    "ports": svc_cfg.get("ports", []),
                    "depends_on": svc_cfg.get("depends_on", []),
                    "volumes": svc_cfg.get("volumes", []),
                    "container_name": svc_cfg.get("container_name", svc_name),
                }
            )

    # Draw
    lines.append('cloud "splent_network" {')

    for svc in all_services:
        safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", str(svc["container_name"]))
        cname = _puml_text(svc["container_name"])
        raw_image = str(svc["image"])
        image = _puml_text(raw_image)

        # Ports
        port_lines = []
        for p in svc["ports"]:
            port_lines.append(_puml_text(p))

        port_str = ""
        if port_lines:
            port_str = "\\n" + "\\n".join(port_lines)

        # Icon based on type
        if "mariadb" in raw_image or "mysql" in raw_image or "postgres" in raw_image:
            lines.append(
                f'  database "{cname}\\n<size:9>{image}</size>{port_str}" as {safe_id}'
            )
        elif "redis" in raw_image:
            lines.append(
                f'  storage "{cname}\\n<size:9>{image}</size>{port_str}" as {safe_id}'
            )
        elif "mailhog" in raw_image or "mail" in raw_image:
            lines.append(
                f'  collections "{cname}\\n<size:9>{image}</size>{port_str}" as {safe_id}'
            )
        else:
            lines.append(
                f'  node "{cname}\\n<size:9>{image}</size>{port_str}" as {safe_id}'
            )

    lines.append("}")
    lines.append("")

    # Dependencies
    drawn = set()
    for svc in all_services:
        safe_src = re.sub(r"[^a-zA-Z0-9_]", "_", svc["container_name"])
        for dep in svc["depends_on"]:
            # Find the dependency container name
            dep_svc = next((s for s in all_services if s["name"] == dep), None)
            if dep_svc:
                safe_dst = re.sub(r"[^a-zA-Z0-9_]", "_", dep_svc["container_name"])
                key = f"{safe_src}->{safe_dst}"
                if key not in drawn:
                    drawn.add(key)
                    lines.append(f"{safe_src} --> {safe_dst} : depends")

    # Named volumes only (skip bind mounts like /var/run, ./, ../../, $HOME, etc.)
    volumes_seen = set()
    for svc in all_services:
        safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", svc["container_name"])
        for vol in svc["volumes"]:
            vol_str = str(vol)
            if ":" not in vol_str:
                continue
            vol_name = vol_str.split(":")[0]
            # Skip bind mounts (paths starting with /, $, ~, or relative ./)
            if re.match(r"^[/.$~]", vol_name):
                continue
            vol_safe = re.sub(r"[^a-zA-Z0-9_]", "_", vol_name)
            if vol_name not in volumes_seen:
                volumes_seen.add(vol_name)
                lines.append(f'file "{_puml_text(vol_name)}" as {vol_safe}')
            lines.append(f"{safe_id} --> {vol_safe} : volume")

    lines.extend(["", "@enduml"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Render helper
# ---------------------------------------------------------------------------


# PlantUML can take minutes on a large diagram; this only stops a hung JVM.
_RENDER_TIMEOUT = 600
_CHECK_TIMEOUT = 60
_REBUILD_HINT = "Rebuild the CLI container: make setup-rebuild"


def _echo_tool_output(*chunks) -> None:
    for chunk in chunks:
        if isinstance(chunk, bytes):
            chunk = chunk.decode(errors="replace")
        if chunk and chunk.strip():
            click.secho(chunk.strip(), fg="bright_black")


def _convert_svg(fmt: str, extra_args: list[str], svg_path: str, out_path: str) -> bool:
    """Convert *svg_path* with rsvg-convert. Report and return False on failure."""
    label = fmt.upper()
    try:
        proc.run(
            ["rsvg-convert", "-f", fmt, *extra_args, "-o", out_path, svg_path],
            capture=True,
            timeout=_RENDER_TIMEOUT,
            tool_hint=_REBUILD_HINT,
        )
    except click.ClickException as e:
        click.secho(f"❌ Could not export {label}.", fg="red")
        _echo_tool_output(e.format_message())
        return False
    click.secho(f"✅ {label} exported: {out_path}", fg="green")
    return True


def _render_exports(
    puml_path: str, base: str, export_pdf: bool, export_png: bool, export_svg: bool
) -> None:
    """Generate SVG/PDF/PNG from a .puml file.

    PlantUML renders into a temporary directory, so an existing <base>.svg is
    only replaced when --svg is asked for. Any requested format that is not
    produced makes the command exit 1.
    """
    plantuml_bin = "plantuml"

    try:
        proc.run([plantuml_bin, "-version"], capture=True, timeout=_CHECK_TIMEOUT)
    except click.ClickException:
        click.secho(
            f"❌ PlantUML not found. {_REBUILD_HINT}",
            fg="red",
        )
        raise SystemExit(1)

    click.echo("🔧 Rendering diagram...")
    failed = False
    with tempfile.TemporaryDirectory(prefix="splent_puml_") as tmp_dir:
        try:
            result = proc.run(
                [plantuml_bin, "-tsvg", "-o", tmp_dir, os.path.abspath(puml_path)],
                check=False,
                capture=True,
                timeout=_RENDER_TIMEOUT,
            )
        except click.ClickException as e:
            click.secho("❌ PlantUML failed to render diagram.", fg="red")
            _echo_tool_output(e.format_message())
            raise SystemExit(1)

        rendered = sorted(glob.glob(os.path.join(tmp_dir, "*.svg")))
        if result.returncode != 0 or not rendered:
            click.secho("❌ PlantUML failed to render diagram.", fg="red")
            _echo_tool_output(result.stderr, result.stdout)
            raise SystemExit(1)

        expected = os.path.join(
            tmp_dir, os.path.splitext(os.path.basename(puml_path))[0] + ".svg"
        )
        svg_path = expected if expected in rendered else rendered[0]

        if export_svg:
            shutil.copyfile(svg_path, f"{base}.svg")
            click.secho(f"✅ SVG exported: {base}.svg", fg="green")

        if export_pdf:
            click.echo("📄 Converting to PDF...")
            failed |= not _convert_svg("pdf", [], svg_path, f"{base}.pdf")

        if export_png:
            click.echo("🖼️  Converting to PNG...")
            failed |= not _convert_svg(
                "png", ["--dpi-x", "150", "--dpi-y", "150"], svg_path, f"{base}.png"
            )

    if failed:
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


@click.command(
    "product:diagram",
    short_help="Export the product feature model as a PlantUML diagram.",
)
@click.option(
    "--classes",
    "mode_classes",
    is_flag=True,
    help="UML class diagram (models, attributes, FKs, cardinalities).",
)
@click.option(
    "--deps",
    "mode_deps",
    is_flag=True,
    help="Feature dependency graph (clean nodes + arrows).",
)
@click.option(
    "--deployment",
    "mode_deployment",
    is_flag=True,
    help="Docker deployment diagram (containers, ports, networks).",
)
@click.option("--pdf", "export_pdf", is_flag=True, help="Also export as PDF.")
@click.option("--png", "export_png", is_flag=True, help="Also export as PNG.")
@click.option("--svg", "export_svg", is_flag=True, help="Also export as SVG.")
@click.option(
    "-o", "--output", default=None, help="Output filename (without extension)."
)
def product_diagram(
    mode_classes, mode_deps, mode_deployment, export_pdf, export_png, export_svg, output
):
    """
    Generate PlantUML diagrams from the active product.

    \b
    Diagram modes (default: feature model):
      (none)       Feature model, components + UVL constraints + contracts
      --classes    UML class diagram, models, attributes, FKs, cardinalities
      --deps       Dependency graph, clean feature nodes + requires arrows
      --deployment Docker deployment, containers, ports, volumes, networks

    \b
    Examples:
        splent product:diagram
        splent product:diagram --classes --pdf
        splent product:diagram --deps --png
        splent product:diagram --deployment --svg
        splent product:diagram -o docs/model --pdf
    """
    modes = [
        flag
        for flag, on in (
            ("--classes", mode_classes),
            ("--deps", mode_deps),
            ("--deployment", mode_deployment),
        )
        if on
    ]
    if len(modes) > 1:
        raise click.UsageError(
            f"Choose one diagram mode, not {' and '.join(modes)}. "
            "Run the command once per diagram."
        )

    workspace = str(context.workspace())
    product = context.require_app()
    product_dir = os.path.join(workspace, product)

    # Read UVL: the model the product's SPL names, else legacy [tool.splent.uvl]
    uvl_path = None
    spl_name = None
    pyproject_path = os.path.join(product_dir, "pyproject.toml")
    if os.path.isfile(pyproject_path):
        with open(pyproject_path, "rb") as f:
            pydata = project_toml.load(f)
        spl_name = pydata.get("tool", {}).get("splent", {}).get("spl")
        if spl_name:
            from splent_cli.services import spl_store

            # Raises a ClickException naming where it looked when the model
            # is nowhere to be found.
            uvl_path = spl_store.resolve_uvl(
                workspace, spl_name, product=product, allow_fetch=True
            )

    # Legacy fallback, only for a product that names no SPL: [tool.splent.uvl].file
    if not uvl_path and not spl_name:
        try:
            uvl_cfg = PyprojectReader.for_product(product_dir).uvl_config
            uvl_file = uvl_cfg.get("file")
            if uvl_file:
                candidate = os.path.join(product_dir, "uvl", uvl_file)
                if os.path.isfile(candidate):
                    uvl_path = candidate
        except (FileNotFoundError, RuntimeError):
            pass

    if not uvl_path:
        click.secho(
            "❌ No UVL file found.\n"
            "   Set [tool.splent].spl in pyproject.toml (the SPL model)\n"
            "   or [tool.splent.uvl].file (legacy).",
            fg="red",
        )
        raise SystemExit(1)

    click.echo(f"📖 Reading UVL model: {uvl_path}")
    uvl_data = _parse_uvl(uvl_path)

    # Check for stale contracts
    from splent_cli.utils.contract_freshness import check_and_refresh_contracts
    from splent_cli.utils.feature_utils import load_product_features

    try:
        features_raw = load_product_features(product_dir, context.resolve_env())
        check_and_refresh_contracts(workspace, features_raw)
    except FileNotFoundError:
        pass

    # Resolve feature paths
    feature_paths: dict[str, str] = {}
    for feat in uvl_data["features"]:
        fpath = _resolve_feature_path(workspace, product, feat["org"], feat["package"])
        if fpath:
            feature_paths[feat["package"]] = fpath

    # Determine mode and suffix
    if mode_classes:
        suffix = "_classes"
    elif mode_deps:
        suffix = "_deps"
    elif mode_deployment:
        suffix = "_deployment"
    else:
        suffix = ""

    if output:
        base = output
    else:
        exports_dir = os.path.join(product_dir, "exports", "puml")
        os.makedirs(exports_dir, exist_ok=True)
        base = os.path.join(exports_dir, f"{product}{suffix}")

    # Generate diagram
    if mode_classes:
        all_models: dict[str, list[dict]] = {}
        for package, fpath in feature_paths.items():
            src_root = os.path.join(fpath, "src")
            if not os.path.isdir(src_root):
                continue
            for org_dir in os.listdir(src_root):
                models_path = os.path.join(src_root, org_dir, package, "models.py")
                if os.path.isfile(models_path):
                    parsed = _parse_models(models_path)
                    if parsed:
                        all_models[package] = parsed
                    break
        # Apply refinement mixins: merge mixin attributes into target models
        for package, fpath in feature_paths.items():
            pyproject_path = os.path.join(fpath, "pyproject.toml")
            if not os.path.isfile(pyproject_path):
                continue
            with open(pyproject_path, "rb") as f:
                feat_data = project_toml.load(f)
            extends = (
                feat_data.get("tool", {})
                .get("splent", {})
                .get("refinement", {})
                .get("extends", {})
                .get("models", [])
            )
            if not extends:
                continue
            # Parse the mixin's models.py
            mixin_models = []
            src_root = os.path.join(fpath, "src")
            if os.path.isdir(src_root):
                for org_dir in os.listdir(src_root):
                    mpath = os.path.join(src_root, org_dir, package, "models.py")
                    if os.path.isfile(mpath):
                        mixin_models = _parse_models(mpath)
                        break
            # Merge each mixin into its target model
            for ext in extends:
                target_name = ext.get("target")
                mixin_name = ext.get("mixin")
                if not target_name or not mixin_name:
                    continue
                # Find the mixin class in parsed mixin_models
                mixin_cls = next(
                    (m for m in mixin_models if m["name"] == mixin_name), None
                )
                if not mixin_cls:
                    continue
                # Find the target model across all parsed features
                for feat_models in all_models.values():
                    for model in feat_models:
                        if model["name"] == target_name:
                            model["attributes"].extend(mixin_cls["attributes"])
                            model["methods"].extend(mixin_cls["methods"])
                            break

        click.echo(
            f"📋 Parsed models from {len(all_models)}/{len(feature_paths)} features."
        )
        puml_src = _generate_class_puml(product, all_models, uvl_data)

    elif mode_deps:
        puml_src = _generate_deps_puml(product, uvl_data)

    elif mode_deployment:
        puml_src = _generate_deployment_puml(
            product, workspace, product_dir, uvl_data, feature_paths
        )

    else:
        contracts = {}
        for feat in uvl_data["features"]:
            fpath = feature_paths.get(feat["package"])
            if fpath:
                contract = _read_contract(fpath)
                if contract:
                    contracts[feat["package"]] = contract
        click.echo(
            f"📋 Loaded contracts for {len(contracts)}/{len(uvl_data['features'])} features."
        )
        puml_src = _generate_feature_puml(product, uvl_data, contracts)

    # Write .puml
    puml_path = f"{base}.puml"
    os.makedirs(os.path.dirname(puml_path) or ".", exist_ok=True)
    with open(puml_path, "w", encoding="utf-8") as f:
        f.write(puml_src)
    click.secho(f"✅ PlantUML source written: {puml_path}", fg="green")

    # Render exports
    if export_pdf or export_png or export_svg:
        _render_exports(puml_path, base, export_pdf, export_png, export_svg)


cli_command = product_diagram
