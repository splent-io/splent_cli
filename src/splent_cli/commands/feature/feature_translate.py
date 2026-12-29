"""
feature:translate, Extract and compile translations for a feature.

Wraps pybabel extract/init/compile with SPLENT conventions:
- Extracts from the feature's src/ directory (Python + Jinja2)
- Stores translations in the feature's translations/ directory
- Supports per-feature or all-features mode
"""

import importlib.util
import os
import tempfile

import click

from splent_cli.utils.feature_package import answers_to, package_dir
from splent_cli.services import context
from splent_cli.utils.feature_utils import (
    editable_feature_dirs,
    get_normalize_feature_name_in_splent_format,
    load_product_features,
    local_ref,
    normalize_namespace,
    parse_feature_entry,
)
from splent_cli.utils.proc import run
from splent_cli.utils.cache_utils import features_cache
from splent_cli.utils.refs import unpinned


def _require_babel():
    """Abort with an actionable message if the Babel package is unavailable."""
    if importlib.util.find_spec("babel") is None:
        raise click.ClickException(
            "Babel is required for feature:translate but is not installed.\n"
            "Install it with: pip install Babel"
        )


def _resolve_feature_src(workspace, ns_safe, name):
    """Return the feature's source directory and translations directory."""
    # Editable at workspace root
    root = os.path.join(workspace, name)
    if os.path.isdir(root):
        src = str(package_dir(root, name, ns_safe))
        return root, src, os.path.join(src, "translations")

    # Cache
    cache = str(features_cache(workspace, ns_safe, name))
    if os.path.isdir(cache):
        src = str(package_dir(cache, name, ns_safe))
        return cache, src, os.path.join(src, "translations")

    return None, None, None


def _target_name(feature_ref):
    """The package name a feature argument names.

    Accepts ``auth``, ``splent_feature_auth``, ``<ns>/splent_feature_auth`` and
    any of those with ``@<version>``.
    """
    ref = unpinned(local_ref(feature_ref, note=True))
    if "/" in ref:
        ref = ref.split("/", 1)[1]
    return get_normalize_feature_name_in_splent_format(ref.strip())


def _working_copy_entry(workspace, feature_ref, name):
    """The entry of NAME's working copy at the workspace root, or None.

    A namespace in FEATURE_REF must be the copy's. Its translations are
    the feature's own files, so no product needs to declare it: a feature
    being written, or one released for products other than the active
    one, is translated where it is edited.
    """
    base = unpinned(local_ref(feature_ref))
    wanted = normalize_namespace(base.split("/", 1)[0]) if "/" in base else None
    for ns, leaf, path in editable_feature_dirs(workspace):
        if leaf == name and answers_to(wanted, ns, path):
            return f"{ns}/{leaf}"
    return None


def _run_pybabel(args, cwd):
    """Run pybabel command and return (success, output)."""
    import sys

    cmd = [
        sys.executable,
        "-c",
        "from babel.messages.frontend import main; main()",
    ] + args
    result = run(cmd, cwd=cwd, check=False, capture=True, timeout=300)
    if result.returncode != 0:
        return False, (result.stderr or "").strip()
    return True, (result.stdout or "").strip()


def _extract_feature(feature_root, src_dir, translations_dir, name):
    """Extract translatable strings from a feature."""
    os.makedirs(translations_dir, exist_ok=True)
    pot_file = os.path.join(translations_dir, "messages.pot")

    # Generate babel.cfg in a temp location so a failed run never leaves a
    # stray config behind in the feature directory.
    fd, babel_cfg = tempfile.mkstemp(prefix="babel-", suffix=".cfg")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("[python: **.py]\n[jinja2: **/templates/**.html]\n")

        ok, output = _run_pybabel(
            # -k for the lazy forms. pybabel knows _, gettext and ngettext
            # out of the box and nothing else, so every string wrapped in
            # lazy_gettext was silently absent from the catalog: the label
            # on a form field, which is exactly where lazy is the only
            # correct choice, because a form class is built once at import
            # time and an eager gettext there freezes whichever locale
            # happened to be active during startup.
            #
            # The symptom was a login form whose placeholders translated
            # and whose labels did not, in a product that looked fully
            # translated everywhere else.
            [
                "extract",
                "-F",
                babel_cfg,
                "-k",
                "_l",
                "-k",
                "lazy_gettext",
                "-k",
                "_n:1,2",
                "-o",
                pot_file,
                "src/",
            ],
            cwd=feature_root,
        )
    finally:
        try:
            os.remove(babel_cfg)
        except OSError:
            pass

    if ok:
        click.echo(f"  {name}: extracted to {os.path.basename(pot_file)}")
    else:
        click.secho(f"  {name}: extract failed, {output}", fg="red")
    return ok


def _init_locale(feature_root, translations_dir, locale, name):
    """Initialize a new locale for a feature."""
    pot_file = os.path.join(translations_dir, "messages.pot")
    if not os.path.isfile(pot_file):
        click.secho(f"  {name}: no .pot file, run --extract first", fg="yellow")
        return False

    locale_dir = os.path.join(translations_dir, locale)
    if os.path.isdir(locale_dir):
        # Update existing
        ok, output = _run_pybabel(
            ["update", "-i", pot_file, "-d", translations_dir, "-l", locale],
            cwd=feature_root,
        )
        action = "updated"
    else:
        ok, output = _run_pybabel(
            ["init", "-i", pot_file, "-d", translations_dir, "-l", locale],
            cwd=feature_root,
        )
        action = "initialized"

    if ok:
        click.echo(f"  {name}: {locale} {action}")
    else:
        click.secho(f"  {name}: {locale} failed, {output}", fg="red")
    return ok


def _compile_feature(feature_root, translations_dir, name):
    """Compile .po files to .mo for a feature."""
    if not os.path.isdir(translations_dir):
        return True

    # Check if there are any .po files
    has_po = False
    for root, dirs, files in os.walk(translations_dir):
        if any(f.endswith(".po") for f in files):
            has_po = True
            break
    if not has_po:
        return True

    ok, output = _run_pybabel(
        ["compile", "-d", translations_dir],
        cwd=feature_root,
    )
    if ok:
        click.echo(f"  {name}: compiled")
    else:
        click.secho(f"  {name}: compile failed, {output}", fg="red")
    return ok


@click.command(
    "feature:translate",
    short_help="Extract, init, or compile translations for features.",
)
@click.argument("feature_ref", required=False)
@click.option(
    "--extract", "do_extract", is_flag=True, help="Extract translatable strings to .pot"
)
@click.option(
    "--init",
    "init_locale",
    default=None,
    help="Initialize a new locale (e.g. --init es)",
)
@click.option("--compile", "do_compile", is_flag=True, help="Compile .po files to .mo")
def feature_translate(feature_ref, do_extract, init_locale, do_compile):
    """Extract, initialize, or compile translations for one or all features.

    \b
    Without FEATURE_REF, every feature the active product declares. A
    feature named is the product's, or else its working copy at the
    workspace root, which needs no product at all.

    \b
    Examples:
      splent feature:translate --extract                    # all features
      splent feature:translate notes --extract              # single feature
      splent feature:translate notes --init es              # add Spanish
      splent feature:translate --compile                    # compile all
    """
    if not do_extract and not init_locale and not do_compile:
        click.secho("Specify --extract, --init <locale>, or --compile.", fg="yellow")
        return

    target = _target_name(feature_ref) if feature_ref else None
    if target is None and context.is_detached():
        click.secho(
            "  No product selected. Run: splent product:select <name>, or name "
            "a feature.",
            fg="red",
        )
        raise SystemExit(1)

    _require_babel()

    workspace = str(context.workspace())
    product = None if context.is_detached() else context.require_app()
    features = []
    if product:
        product_dir = os.path.join(workspace, product)
        features = load_product_features(product_dir, os.getenv("SPLENT_ENV"))
    if not features and not target:
        click.secho("No features declared.", fg="yellow")
        return

    if target:
        features = [e for e in features if parse_feature_entry(e)[1] == target]
        if not features:
            entry = _working_copy_entry(workspace, feature_ref, target)
            if entry is None:
                declared = (
                    f"is not declared in {product}" if product else "is not declared"
                )
                click.secho(
                    f"Feature '{feature_ref}' {declared}, and has no working copy "
                    "at the workspace root.",
                    fg="red",
                )
                raise SystemExit(1)
            features = [entry]

    click.echo()

    failed = 0
    for entry in features:
        ns_safe, name, version = parse_feature_entry(entry)

        feature_root, src_dir, translations_dir = _resolve_feature_src(
            workspace, ns_safe, name
        )
        if not feature_root:
            if target:
                click.secho(
                    f"  {name}: no editable source in the workspace, skipped.",
                    fg="yellow",
                )
                failed += 1
            continue

        if do_extract:
            if not _extract_feature(feature_root, src_dir, translations_dir, name):
                failed += 1

        if init_locale:
            if not _init_locale(feature_root, translations_dir, init_locale, name):
                failed += 1

        if do_compile:
            if not _compile_feature(feature_root, translations_dir, name):
                failed += 1

    click.echo()
    if failed:
        click.secho(f"  {failed} step(s) failed.", fg="red")
        click.echo()
        raise SystemExit(1)


cli_command = feature_translate
