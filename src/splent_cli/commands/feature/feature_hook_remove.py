"""
splent feature:hook-remove

Remove a template hook registration from a feature's hooks.py.
Optionally also removes the callback function definition.
Updates [tool.splent.contract.provides].hooks in pyproject.toml.
"""

import ast
import re
import click
from pathlib import Path

from splent_cli.services import context
from splent_cli.commands.feature.feature_hook_add import (
    resolve_editable,
    rewrite_provides_hooks,
)
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.command_loader import old_name


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _parse_hooks(hooks_path: Path) -> list[tuple[str, str]]:
    """Return list of (slot, function_name) from hooks.py."""
    if not hooks_path.exists():
        return []
    text = hooks_path.read_text()
    return re.findall(
        r"""register_template_hook\s*\(\s*['"]([^'"]+)['"]\s*,\s*(\w+)\s*\)""",
        text,
    )


def _remove_registration_line(text: str, slot: str, func: str) -> str:
    """Remove the register_template_hook(...) line for a specific slot+func."""
    lines = text.splitlines(keepends=True)
    pattern = re.compile(
        rf"""register_template_hook\s*\(\s*['"]({re.escape(slot)})['"]\s*,\s*{re.escape(func)}\s*\)"""
    )
    return "".join(line for line in lines if not pattern.search(line))


def _remove_function_body(text: str, func: str) -> tuple[str, str | None]:
    """
    Remove the module-level definition of `func`, decorators included.

    Returns (new_text, reason_kept). The function is kept, and the reason
    returned, when hooks.py does not parse, does not define it, or still
    refers to it somewhere else (another slot registered with the same
    callback, say), since deleting it would break the import.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text, "hooks.py is not valid Python"

    defs = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == func
    ]
    if not defs:
        return text, "it is not defined at module level in hooks.py"

    inside = {id(n) for d in defs for n in ast.walk(d)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == func and id(node) not in inside:
            return text, "it is still used elsewhere in hooks.py"

    lines = text.splitlines(keepends=True)
    for node in sorted(defs, key=lambda n: n.lineno, reverse=True):
        start = min([d.lineno for d in node.decorator_list] + [node.lineno])
        del lines[start - 1 : node.end_lineno]
    return "".join(lines), None


def _remove_trailing_blank_lines(text: str) -> str:
    """Collapse 3+ consecutive blank lines into 2."""
    return re.sub(r"\n{3,}", "\n\n", text)


# ─────────────────────────────────────────────────────────────────────────────
# Command
# ─────────────────────────────────────────────────────────────────────────────


@click.command(
    "feature:hook-remove",
    short_help="Remove a template hook from a feature's hooks.py.",
)
@click.argument("feature_ref")
@click.argument("slot")
@click.option(
    "--with-function",
    is_flag=True,
    help="Also remove the hook callback function definition.",
)
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation prompt.")
@context.requires_product
def feature_hook_remove(feature_ref, slot, with_function, yes):
    """
    Remove a template hook registration from a feature's hooks.py.

    \b
    FEATURE_REF   splent_feature_auth or splent-io/splent_feature_auth
    SLOT          Hook slot name to remove, e.g.  layout.sidebar

    By default only the register_template_hook(...) call is removed.
    Use --with-function to also delete the callback function body; it is
    kept if hooks.py still uses it elsewhere.

    \b
    Example:
      splent feature:hook-remove splent_feature_notes layout.sidebar
      splent feature:hook-remove splent_feature_notes layout.sidebar --with-function -y
    """
    workspace = str(context.workspace())
    feature_path, ns, name = resolve_editable(
        feature_ref, workspace, "feature:hook-remove"
    )

    hooks_path = feature_path / "src" / ns / name / "hooks.py"
    hooks = _parse_hooks(hooks_path)
    matches = [(s, f) for s, f in hooks if s == slot]

    if not matches:
        click.secho(
            f"❌ Hook slot '{slot}' not found in hooks.py.\n"
            f"   Run  splent feature:hooks {name}  to see registered hooks.",
            fg="red",
        )
        raise SystemExit(1)

    _, func_name = matches[0]

    if not yes:
        action = (
            f"Remove hook '{slot}' and function '{func_name}()' from {name}?"
            if with_function
            else f"Remove hook registration for slot '{slot}' from {name}?"
        )
        click.confirm(action, abort=True)

    # Work out both files before writing either, so a pyproject that cannot
    # be edited leaves hooks.py as it was.
    pyproject_path = feature_path / "pyproject.toml"
    new_pyproject = None
    if pyproject_path.exists():
        new_pyproject, changed = rewrite_provides_hooks(
            pyproject_path.read_text(encoding="utf-8"),
            lambda current: [h for h in current if h != slot],
        )
        if not changed:
            new_pyproject = None

    text = hooks_path.read_text()

    # Always remove the register_template_hook(...) line
    text = _remove_registration_line(text, slot, func_name)

    kept_because = None
    if with_function:
        text, kept_because = _remove_function_body(text, func_name)

    text = _remove_trailing_blank_lines(text)
    atomic_write(hooks_path, text)

    click.secho(f"✅ Hook registration '{slot}' removed from hooks.py.", fg="green")
    if with_function:
        if kept_because:
            click.secho(
                f"⚠  Function '{func_name}()' kept: {kept_because}.", fg="yellow"
            )
        else:
            click.secho(f"✅ Function '{func_name}()' removed.", fg="green")

    if new_pyproject is not None:
        atomic_write(pyproject_path, new_pyproject)
    click.secho("✅ Contract updated in pyproject.toml.", fg="green")
    click.echo()


cli_commands = [
    feature_hook_remove,
    old_name("feature:hook:remove", feature_hook_remove),
]
