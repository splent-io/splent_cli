import os
import shutil
import stat
import click
from splent_cli.services import context
from splent_cli.utils import forge
from splent_cli.utils.io_utils import load_toml
from splent_cli.utils.toml_edit import write_toml
from splent_cli.utils.feature_utils import (
    normalize_namespace,
    read_features_from_data,
    write_features_to_data,
)
from splent_cli.utils.ci_workflow import keeps_ci_workflows


def _ensure_writable(path):
    """Best-effort: make a file user-writable so an in-place rewrite of a
    read-only cache file does not fail with PermissionError."""
    try:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IWUSR)
    except OSError:
        pass


@click.command(
    "feature:rename",
    short_help="Rename a local feature (non-versioned, non-remote only).",
)
@click.argument("old_name")
@click.argument("new_name")
@click.option(
    "--namespace",
    "-n",
    help="Namespace (defaults to SPLENT_FORGE_USER or 'splent-io').",
)
@context.requires_product
@keeps_ci_workflows
def feature_rename(old_name, new_name, namespace):
    """
    Safe rename for local, non-versioned, non-remote features.
    - Validates namespace and cache existence
    - Renames folder and src structure
    - Updates pyproject + symlink ONLY if feature is active
    - Prints final summary
    """

    # -----------------------------
    # Namespace resolution
    # -----------------------------
    github_user = forge.user()
    org = namespace or github_user or "splent-io"
    org_safe = normalize_namespace(org)

    workspace = str(context.workspace())
    cache_root = os.path.join(workspace, ".splent_cache", "features", org_safe)
    old_dir = os.path.join(cache_root, old_name)
    new_dir = os.path.join(cache_root, new_name)

    # -----------------------------
    # Validations
    # -----------------------------
    if not os.path.exists(old_dir):
        click.echo(
            click.style(
                f"❌ Feature '{old_name}' not found in namespace '{org_safe}'.",
                fg="red",
            )
        )
        raise SystemExit(1)

    if os.path.exists(new_dir):
        click.echo(
            click.style(
                f"⚠️  A feature named '{new_name}' already exists in '{org_safe}'.",
                fg="yellow",
            )
        )
        raise SystemExit(1)

    if "@" in old_name or "@" in new_name:
        click.echo(
            click.style("❌ Versioned features cannot be renamed manually.", fg="red")
        )
        raise SystemExit(1)

    if os.path.exists(os.path.join(old_dir, ".git")):
        click.echo(
            click.style(
                "❌ Feature is linked to a Git repository; cannot rename.", fg="red"
            )
        )
        raise SystemExit(1)

    # -----------------------------
    # Context
    # -----------------------------
    # Optional: the active product's pyproject.toml is updated when there is one.
    splent_app = context.active_app()
    pyproject_path = None
    features_list = []
    feature_is_active = False

    if splent_app:
        pyproject_path = os.path.join(workspace, splent_app, "pyproject.toml")
        if os.path.exists(pyproject_path):
            try:
                data = load_toml(pyproject_path, what="pyproject.toml")
                features_list = read_features_from_data(data)
                if old_name in features_list:
                    feature_is_active = True
            except click.ClickException as e:
                click.echo(
                    click.style(
                        f"⚠️  Could not read pyproject.toml: {e.format_message()}",
                        fg="yellow",
                    )
                )

    # -----------------------------
    # Rename in cache
    # -----------------------------
    click.echo(
        f"🚚 Renaming feature '{old_name}' → '{new_name}' in namespace '{org_safe}'..."
    )

    # Pass 1, before touching anything: read every file to rewrite and
    # compute its new content. A file that cannot be read (not UTF-8, no
    # permission) stops the rename here, with nothing changed.
    old_pkg_rel = os.path.join("src", org_safe, old_name)
    new_pkg_rel = os.path.join("src", org_safe, new_name)
    rewrites = []  # (relative path inside the feature, old content, new content)
    for root, _, files in os.walk(old_dir):
        for file in sorted(files):
            if not file.endswith((".py", ".html", ".toml", ".js")):
                continue
            path = os.path.join(root, file)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
            except (UnicodeDecodeError, OSError) as e:
                click.echo(
                    click.style(
                        f"❌ Cannot rename: {path} could not be read as UTF-8 "
                        f"text ({e}). Nothing was changed.",
                        fg="red",
                    )
                )
                raise SystemExit(1)
            new_content = content.replace(
                f"{org_safe}.{old_name}", f"{org_safe}.{new_name}"
            )
            new_content = new_content.replace(
                f"templates/{old_name}/", f"templates/{new_name}/"
            )
            if new_content != content:
                rewrites.append((os.path.relpath(path, old_dir), content, new_content))

    def _after_src_rename(rel):
        """Where a file of the old tree lives once src/<ns>/<old> is renamed."""
        if rel == old_pkg_rel or rel.startswith(old_pkg_rel + os.sep):
            return new_pkg_rel + rel[len(old_pkg_rel) :]
        return rel

    # Pass 2: apply. The folder move, the src rename and the rewrites form
    # one unit: if any step fails, every step already done is undone, in
    # reverse order, so the feature is left exactly as it was.
    moved = False
    src_renamed = False
    written = []  # (absolute path, original content)
    old_src = os.path.join(new_dir, old_pkg_rel)
    new_src = os.path.join(new_dir, new_pkg_rel)
    try:
        shutil.move(old_dir, new_dir)
        moved = True

        if os.path.exists(old_src):
            os.rename(old_src, new_src)
            src_renamed = True

        # -----------------------------
        # Update imports & templates
        # -----------------------------
        for rel, content, new_content in rewrites:
            path = os.path.join(new_dir, _after_src_rename(rel) if src_renamed else rel)
            # Cache files may be read-only; make writable before rewrite.
            _ensure_writable(path)
            written.append((path, content))
            with open(path, "w", encoding="utf-8") as f:
                f.write(new_content)
        modified_files = len(written)
    except Exception as e:
        rollback_errors = []
        for path, content in reversed(written):
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
            except OSError as rb:
                rollback_errors.append(f"{path}: {rb}")
        if src_renamed:
            try:
                os.rename(new_src, old_src)
            except OSError as rb:
                rollback_errors.append(f"{new_src}: {rb}")
        if moved:
            try:
                shutil.move(new_dir, old_dir)
            except Exception as rb:
                rollback_errors.append(f"{new_dir}: {rb}")

        if not moved:
            click.echo(click.style(f"❌ Rename failed: {e}", fg="red"))
        elif rollback_errors:
            click.echo(
                click.style(
                    f"❌ Rename failed ({e}) and rollback failed.\n"
                    "   Manual cleanup needed:\n"
                    + "".join(f"     {err}\n" for err in rollback_errors)
                    + f"   The feature should be back at '{old_dir}' with "
                    f"src/{org_safe}/{old_name}.",
                    fg="red",
                )
            )
        else:
            click.echo(
                click.style(
                    f"❌ Rename failed ({e}); rolled back to '{old_name}'.",
                    fg="red",
                )
            )
        raise SystemExit(1)

    # -----------------------------
    # Update symlink + pyproject if active
    # -----------------------------
    symlink_updated = False
    pyproject_updated = False

    if feature_is_active and splent_app and pyproject_path:
        product_features_dir = os.path.join(workspace, splent_app, "features", org_safe)
        old_link = os.path.join(product_features_dir, old_name)
        new_link = os.path.join(product_features_dir, new_name)

        # Update symlink
        if os.path.islink(old_link):
            os.unlink(old_link)
            rel_target = os.path.relpath(new_dir, product_features_dir)
            os.symlink(rel_target, new_link)
            symlink_updated = True

        # Update pyproject
        updated_features = [new_name if f == old_name else f for f in features_list]
        try:
            data = load_toml(pyproject_path, what="pyproject.toml")
            write_features_to_data(data, updated_features)
            write_toml(pyproject_path, data)
            pyproject_updated = True
        except Exception as e:
            msg = e.format_message() if isinstance(e, click.ClickException) else e
            click.echo(
                click.style(f"⚠️  Could not update pyproject.toml: {msg}", fg="yellow")
            )

    # -----------------------------
    # Summary
    # -----------------------------
    click.echo()
    click.echo(click.style("✅ Rename complete!", fg="green"))
    click.echo(click.style(f"📦 New path: {new_dir}", fg="blue"))
    click.echo(click.style(f"🏷️  Namespace: {org_safe}", fg="bright_black"))
    if splent_app:
        click.echo(click.style(f"🧩 Product: {splent_app}", fg="bright_black"))

    click.echo()
    click.echo(click.style("📊 Summary:", fg="bright_white"))
    click.echo(f"   ✏️  Modified files: {modified_files}")
    click.echo(f"   🔗 Symlink updated: {'✅' if symlink_updated else '—'}")
    click.echo(f"   🗂️  pyproject.toml updated: {'✅' if pyproject_updated else '—'}")
    click.echo(f"   ⚙️  Feature was active: {'✅' if feature_is_active else '❌'}")


cli_command = feature_rename
