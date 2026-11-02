"""
splent feature:frontend-init

Move a feature to frontend/ (SD-01): its bundle is then built by the SPLENT
toolchain from frontend/package.json, against the feature's own
node_modules, instead of by its webpack.config.js against the product's.
"""

import json
import re
import shutil
from pathlib import Path

import click

from splent_cli.services import frontend
from splent_cli.commands.feature.feature_npm import editable_frontend_root
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.template_drift import feature_ctx, render_template
from splent_cli.utils.command_loader import old_name

# The SPLENT-owned files of a feature with frontend/, written as
# feature:sync-template would write them.
_OWNED = {
    ".gitignore": "feature/feature_.gitignore.j2",
    "MANIFEST.in": "feature/feature_MANIFEST.in.j2",
    "frontend/.npmrc": "feature/feature_frontend.npmrc.j2",
}

# A version in a vendored file's name: chart.js-4.5.1.umd.min.js.
_VERSION_IN_NAME = re.compile(r"-(\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?)(?=\.)")


def _namespace(root: Path, name: str) -> str:
    found = frontend.namespace_of(root, name)
    if not found:
        raise click.ClickException(f"{root} has no src/<org>/{name} package.")
    return found


def _describe_legacy(root: Path, config: Path, image: str) -> dict:
    """What CONFIG, a legacy webpack.config.js, says, evaluated in the
    toolchain (it is code), with paths relative to the feature."""
    inside = "/w/" + config.relative_to(root).as_posix()
    result = frontend._docker_run(
        image,
        mounts=[(root, "/w", True)],
        workdir="/opt/splent",
        command=["splent-legacy-config", inside],
        network=False,
        capture=True,
    )
    if result.returncode != 0:
        raise click.ClickException(
            f"{config.relative_to(root)} could not be read:\n"
            + "\n".join((result.stderr or result.stdout).strip().splitlines()[-6:])
        )
    described = json.loads(result.stdout)

    def relative(path):
        return (
            path[len("/w/") :]
            if isinstance(path, str) and path.startswith("/w/")
            else path
        )

    described["entry"] = {k: relative(v) for k, v in described.get("entry", {}).items()}
    described["alias"] = {k: relative(v) for k, v in described.get("alias", {}).items()}
    described["modules"] = [relative(m) for m in described.get("modules", [])]
    return described


def _entries(described: dict | None, assets: Path, root: Path, short: str) -> dict:
    """splent.entries for what the legacy config built, under the bundle
    name its templates load. Without a config, assets/js/scripts.js when the
    feature has one."""
    if described is None:
        return (
            {short: "./js/scripts.js"}
            if (assets / "js" / "scripts.js").is_file()
            else {}
        )
    entries = {}
    filename = described.get("filename") or "[name].bundle.js"
    for key, path in described.get("entry", {}).items():
        if not isinstance(path, str):
            raise click.ClickException(
                f"The legacy entry {key} is not one file ({path!r}); write "
                "splent.entries in frontend/package.json by hand."
            )
        bundle = filename.replace("[name]", key)
        name = re.sub(r"(\.bundle)?\.m?js$", "", bundle)
        target = "./" + Path(root / path).relative_to(assets).as_posix()
        entries[name] = (
            {"import": target, "type": "module"} if described.get("module") else target
        )
    return entries


def _package_of(request: str) -> str:
    """The package an import names: ``chart.js/auto`` is chart.js."""
    parts = request.rstrip("$").split("/")
    return "/".join(parts[:2]) if parts[0].startswith("@") else parts[0]


def _adopt(assets: Path, root: Path, described: dict | None):
    """The npm packages vendored in assets/vendor: ``(dependencies, paths to
    remove, aliases left as they are)``. A folder of vendor/npm is a package by its own
    package.json; a single file an alias points at is the package the alias
    names, at the version in the file's name."""
    vendor = assets / "vendor"
    dependencies: dict[str, str] = {}
    remove: list[Path] = []
    kept: list[str] = []
    npm_dir = vendor / "npm"
    if npm_dir.is_dir():
        for manifest in sorted(npm_dir.glob("*/package.json")) + sorted(
            npm_dir.glob("@*/*/package.json")
        ):
            pkg = json.loads(manifest.read_text(encoding="utf-8"))
            if pkg.get("name") and pkg.get("version"):
                dependencies[pkg["name"]] = pkg["version"]
                remove.append(manifest.parent)
    for request, target in (described or {}).get("alias", {}).items():
        if not isinstance(target, str):
            continue
        path = root / target
        try:
            path.relative_to(vendor)
        except ValueError:
            continue
        if npm_dir in path.parents:
            continue
        package = _package_of(request)
        version = _VERSION_IN_NAME.search(path.name)
        if not version:
            kept.append(request)
            continue
        dependencies[package] = version.group(1)
        remove.append(path)
        stem = package.split("/")[-1]
        remove += [
            other
            for other in sorted(path.parent.iterdir())
            if other != path
            and other.name.startswith((f"{stem}.", f"{stem}-"))
            and re.search(r"licen[cs]e|notice", other.name, re.I)
        ]
    return dependencies, remove, kept


def _leftovers(
    described: dict | None, root: Path, assets: Path, adopted: bool, kept=()
) -> list[str]:
    """What the legacy config sets that the preset and the adoption do not
    cover, and a person has to carry over to frontend/webpack.extra.js."""
    if described is None:
        return []
    left = [f"{key}" for key in described.get("other", [])]
    vendor = assets / "vendor"
    for request, target in described.get("alias", {}).items():
        path = root / target if isinstance(target, str) else None
        if path is None or vendor not in path.parents or not adopted:
            left.append(f"resolve.alias {request}")
        elif request in kept:
            left.append(
                f"resolve.alias {request}: the name of {target} has no version, so "
                "install the package with feature:npm"
            )
    for module in described.get("modules", []):
        if module == "node_modules":
            continue
        path = root / module
        if not (adopted and (path == vendor / "npm" or vendor in path.parents)):
            left.append(f"resolve.modules {module}")
    return left


@click.command(
    "feature:frontend-init",
    short_help="Give a feature a frontend/ of its own, built by the SPLENT toolchain.",
)
@click.argument("feature_ref")
@click.option(
    "--adopt-vendor",
    is_flag=True,
    help="Make the npm packages vendored in assets/vendor exact dependencies of "
    "frontend/package.json, remove the vendored copies, and drop the aliases and "
    "resolve.modules that pointed at them.",
)
def feature_frontend_init(feature_ref, adopt_vendor):
    """
    Write frontend/ for the working copy of FEATURE_REF, so the SPLENT
    toolchain builds its bundle from then on.

    \b
    frontend/package.json takes the entry and the bundle name of the
    feature's assets/js/webpack.config.js (read in the toolchain), or
    assets/js/scripts.js when there is no config. .gitignore and MANIFEST.in
    become the frontend variants, and frontend/.npmrc is written. With
    dependencies, npm installs them and writes frontend/package-lock.json.

    \b
    The webpack.config.js goes once everything it set has moved: its
    entry, a resolve.fallback (to frontend/webpack.extra.js), and with
    --adopt-vendor the aliases and resolve.modules into assets/vendor.
    Anything else keeps it, unused, and is named, for a person to carry
    over to frontend/webpack.extra.js.

    \b
    Examples:
      splent feature:frontend-init charts
      splent feature:frontend-init charts --adopt-vendor
    """
    root, name = editable_frontend_root(feature_ref)
    if frontend.declares(root):
        raise click.ClickException(f"{name} already has frontend/package.json.")
    namespace = _namespace(root, name)
    assets = frontend.assets_dir(root, namespace, name)
    short = name.removeprefix("splent_feature_")
    image = frontend.ensure_toolchain()

    config = assets / "js" / "webpack.config.js"
    described = _describe_legacy(root, config, image) if config.is_file() else None
    entries = _entries(described, assets, root, short)

    dependencies, remove, kept = ({}, [], [])
    if adopt_vendor:
        dependencies, remove, kept = _adopt(assets, root, described)
    leftovers = _leftovers(described, root, assets, adopt_vendor, kept)

    project = load_toml(str(root / "pyproject.toml")).get("project", {})
    frontend.write_package(
        root,
        frontend.new_package(
            namespace,
            name,
            license_=project.get("license"),
            entries=entries,
            dependencies=dependencies,
        ),
    )
    ctx = feature_ctx(namespace, name, frontend=True)
    for relative, template in _OWNED.items():
        (root / relative).write_text(render_template(template, ctx), encoding="utf-8")

    fallback = (described or {}).get("fallback") or {}
    if fallback:
        (root / "frontend" / "webpack.extra.js").write_text(
            "// What the feature's webpack.config.js set beyond the SPLENT preset,\n"
            "// merged over it (feature:frontend-init carried it over).\n"
            "module.exports = {\n"
            f"  resolve: {{ fallback: {json.dumps(fallback)} }},\n"
            "};\n",
            encoding="utf-8",
        )

    if dependencies:
        click.echo("  npm      installing the dependencies in the SPLENT toolchain...")
        result = frontend.npm(
            root,
            ["install", "--save-exact", "--ignore-scripts", "--no-audit", "--no-fund"],
            image=image,
            capture=True,
        )
        if result.returncode != 0:
            raise click.ClickException(
                "npm install failed, and frontend/package.json is written:\n"
                + "\n".join((result.stderr or result.stdout).strip().splitlines()[-8:])
            )

    for path in remove:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
    for directory in (assets / "vendor" / "npm", assets / "vendor"):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    if described is not None and not leftovers:
        config.unlink()

    click.echo()
    click.secho(f"  ✅ {name} has frontend/ of its own.", fg="green")
    click.echo(f"     entries       {', '.join(entries) or 'none'}")
    for package, version in sorted(dependencies.items()):
        click.echo(f"     dependency    {package} {version}")
    for path in remove:
        click.echo(f"     removed       {path.relative_to(root)}")
    if leftovers:
        click.secho(
            "     kept          assets/js/webpack.config.js, which the toolchain no "
            "longer reads. Carry these over to frontend/webpack.extra.js, then "
            "delete it:",
            fg="yellow",
        )
        for item in leftovers:
            click.secho(f"                   {item}", fg="yellow")
    elif described is not None:
        click.echo("     removed       assets/js/webpack.config.js")
    if (assets / "vendor").is_dir():
        click.secho(
            "     kept          assets/vendor, which still holds files that are not "
            "npm packages",
            fg="yellow",
        )
    click.echo()
    click.echo(f"  Build it with: splent feature:compile {short}")
    click.echo()


cli_commands = [
    feature_frontend_init,
    old_name("feature:frontend:init", feature_frontend_init),
]
