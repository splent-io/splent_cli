"""
splent feature:hook-add

Add a new template hook registration to a feature's hooks.py.
Also updates [tool.splent.contract.provides].hooks in pyproject.toml.
"""

import copy
import json
import keyword
import os
import re
import tomllib
import click
from pathlib import Path

from splent_cli.services import context
from splent_cli.utils.feature_utils import local_ref, normalize_namespace
from splent_cli.utils.io_utils import atomic_write
from splent_cli.utils.command_loader import old_name


DEFAULT_NAMESPACE = os.getenv("SPLENT_DEFAULT_NAMESPACE", "splent_io")


# ─────────────────────────────────────────────────────────────────────────────
# Helpers (shared with feature:hook-remove)
# ─────────────────────────────────────────────────────────────────────────────


def resolve_editable(
    feature_ref: str, workspace: str, command: str
) -> tuple[Path, str, str]:
    """Resolve an editable feature the way feature:hooks does.

    The workspace root first, where feature:create and feature:unlock put
    editable features, then the legacy ``.splent_cache/features/<ns>/<name>``
    location. A ``name@version`` snapshot is refused: it is the released copy
    products pin, not something to edit.
    """
    base, _, version = local_ref(feature_ref, note=True).partition("@")
    if version:
        raise SystemExit(
            f"❌ {command} only works on editable features.\n"
            f"   Remove the version suffix: {base}"
        )

    if "/" in base:
        ns_raw, name = base.split("/", 1)
        ns = normalize_namespace(ns_raw)
    else:
        ns = DEFAULT_NAMESPACE
        name = base

    if not name.isidentifier():
        raise SystemExit(f"❌ Invalid feature name: {name!r}")

    root_path = Path(workspace) / name
    if root_path.is_dir():
        return root_path, ns, name

    legacy_path = Path(workspace) / ".splent_cache" / "features" / ns / name
    if legacy_path.is_dir():
        return legacy_path, ns, name

    raise SystemExit(
        f"❌ Editable feature not found: {name}\n"
        f"   Looked in {root_path} and {legacy_path}.\n"
        f"   Create it with 'splent feature:create {ns.replace('_', '-')}/{name}', "
        f"or run 'splent feature:unlock {name}' to edit a pinned one."
    )


def parse_hooks(hooks_path: Path) -> list[tuple[str, str]]:
    """The (slot, function name) pairs hooks.py registers, in order."""
    if not hooks_path.exists():
        return []
    text = hooks_path.read_text()
    return re.findall(
        r"""register_template_hook\s*\(\s*['"]([^'"]+)['"]\s*,\s*(\w+)\s*\)""",
        text,
    )


_HOOKS_HEADER = (
    "from splent_framework.hooks.template_hooks import register_template_hook\n"
    "from flask import render_template\n"
)


def _with_hook(current: str, slot: str, function_name: str) -> str:
    """hooks.py content with a function stub and its registration appended."""
    if not current:
        current = _HOOKS_HEADER
    if not current.endswith("\n"):
        current += "\n"

    addition = (
        f"\n\ndef {function_name}():\n"
        f'    return ""  # TODO: render your hook fragment here\n'
        f"\n\n"
        f'register_template_hook("{slot}", {function_name})\n'
    )
    return current + addition


# ── Targeted edit of [tool.splent.contract.provides].hooks ───────────────────
#
# Re-serialising the whole pyproject drops every comment, and a line regex
# over ``hooks =`` also hits [tool.splent.contract.extensible].hooks. So the
# value of that one key, in that one table, is located and replaced in the
# text, and the result is parsed back to check nothing else moved.

_PROVIDES_HEADER = re.compile(
    r"^[ \t]*\[[ \t]*tool[ \t]*\.[ \t]*splent[ \t]*\.[ \t]*contract[ \t]*\."
    r"[ \t]*provides[ \t]*\][ \t]*(?:#[^\n]*)?$",
    re.MULTILINE,
)
_KEY = re.compile(r"[ \t]*([A-Za-z0-9_\-]+|\"[^\"\n]*\"|'[^'\n]*')[ \t]*=[ \t]*")


def _skip_string(text: str, i: int) -> int:
    """Index just past the TOML string starting at ``i``."""
    for quote in ('"""', "'''"):
        if text.startswith(quote, i):
            j = i + 3
            while True:
                k = text.find(quote, j)
                if k == -1:
                    raise ValueError("unterminated string")
                backslashes = len(text[j:k]) - len(text[j:k].rstrip("\\"))
                if quote == '"""' and backslashes % 2:
                    j = k + 1
                    continue
                return k + 3
    quote = text[i]
    j = i + 1
    while j < len(text):
        ch = text[j]
        if quote == '"' and ch == "\\":
            j += 2
            continue
        if ch == quote:
            return j + 1
        if ch == "\n":
            break
        j += 1
    raise ValueError("unterminated string")


def _skip_value(text: str, i: int) -> int:
    """Index just past the TOML value starting at ``i``."""
    if text[i] in "\"'":
        return _skip_string(text, i)
    if text[i] in "[{":
        depth = 0
        j = i
        while j < len(text):
            ch = text[j]
            if ch in "\"'":
                j = _skip_string(text, j)
                continue
            if ch == "#":
                j = text.find("\n", j)
                if j == -1:
                    break
                continue
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth == 0:
                    return j + 1
            j += 1
        raise ValueError("unterminated array")
    end = text.find("\n", i)
    end = len(text) if end == -1 else end
    hash_at = text.find("#", i, end)
    if hash_at != -1:
        end = hash_at
    return len(text[:end].rstrip())


def _format_array(items: list[str], multiline: bool) -> str:
    if not items:
        return "[]"
    if multiline:
        return "[\n" + "".join(f"    {json.dumps(h)},\n" for h in items) + "]"
    return "[" + ", ".join(json.dumps(h) for h in items) + "]"


def _locate_hooks(text: str, start: int) -> tuple[int, int | None, int | None]:
    """Walk the key/value lines of the table body starting at ``start``.

    Returns (insert_at, value_start, value_end): where a new key would go
    (after the table's last key line) and the span of the ``hooks`` value,
    or None when the table has no such key.
    """
    i = start
    insert_at = start
    while i < len(text):
        line_end = text.find("\n", i)
        line_end = len(text) if line_end == -1 else line_end
        stripped = text[i:line_end].strip()
        if not stripped or stripped.startswith("#"):
            i = line_end + 1
            continue
        if stripped.startswith("["):
            break
        m = _KEY.match(text, i)
        if not m:
            raise ValueError(f"unexpected line: {stripped}")
        value_start = m.end()
        value_end = _skip_value(text, value_start)
        if m.group(1).strip("\"'") == "hooks":
            return insert_at, value_start, value_end
        nl = text.find("\n", value_end)
        i = len(text) if nl == -1 else nl + 1
        insert_at = i
    return insert_at, None, None


def _provides_hooks(data: dict) -> list:
    return (
        data.get("tool", {})
        .get("splent", {})
        .get("contract", {})
        .get("provides", {})
        .get("hooks", [])
    )


def rewrite_provides_hooks(text: str, update) -> tuple[str, bool]:
    """Apply ``update`` (old list -> new list) to provides.hooks in ``text``.

    Returns (new_text, changed). Only that key's value changes; comments,
    layout and every other key, including [tool.splent.contract.extensible]
    hooks, stay as they are. Raises ClickException when the file is not
    valid TOML or cannot be edited safely, before anything is written.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise click.ClickException(f"pyproject.toml is not valid TOML: {e}")

    current = list(_provides_hooks(data))
    hooks = update(current)
    if hooks == current:
        return text, False

    failure = click.ClickException(
        "Could not update [tool.splent.contract.provides].hooks in "
        "pyproject.toml safely. Edit that key by hand."
    )

    header = _PROVIDES_HEADER.search(text)
    try:
        if header is None:
            new_text = (
                text.rstrip("\n")
                + "\n\n[tool.splent.contract.provides]\n"
                + f"hooks = {_format_array(hooks, False)}\n"
            )
        else:
            body = header.end() + 1
            insert_at, value_start, value_end = _locate_hooks(text, body)
            if value_start is None:
                if insert_at > len(text):
                    insert_at = len(text)
                prefix = "" if text[:insert_at].endswith("\n") else "\n"
                line = f"{prefix}hooks = {_format_array(hooks, False)}\n"
                new_text = text[:insert_at] + line + text[insert_at:]
            else:
                multiline = "\n" in text[value_start:value_end]
                new_text = (
                    text[:value_start]
                    + _format_array(hooks, multiline)
                    + text[value_end:]
                )
        new_data = tomllib.loads(new_text)
    except (ValueError, tomllib.TOMLDecodeError):
        raise failure

    expected = copy.deepcopy(data)
    (
        expected.setdefault("tool", {})
        .setdefault("splent", {})
        .setdefault("contract", {})
        .setdefault("provides", {})
    )["hooks"] = hooks
    if new_data != expected:
        raise failure
    return new_text, True


def _check_slot(slot: str) -> None:
    if not slot or any(
        ch in "\"'\\" or ch.isspace() or not ch.isprintable() for ch in slot
    ):
        raise click.BadParameter(
            f"{slot!r} cannot be a slot name: use letters, digits, dots and "
            "underscores, with no quotes, backslashes or spaces.",
            param_hint="SLOT",
        )


def _check_function_name(function_name: str) -> None:
    if not function_name.isidentifier() or keyword.iskeyword(function_name):
        raise click.BadParameter(
            f"{function_name!r} is not a valid Python function name.",
            param_hint="FUNCTION_NAME",
        )


# ─────────────────────────────────────────────────────────────────────────────
# Command
# ─────────────────────────────────────────────────────────────────────────────


@click.command(
    "feature:hook-add",
    short_help="Add a new template hook to a feature's hooks.py.",
)
@click.argument("feature_ref")
@click.argument("slot")
@click.argument("function_name")
@context.requires_product
def feature_hook_add(feature_ref, slot, function_name):
    """
    Add a new template hook registration to a feature's hooks.py.

    \b
    FEATURE_REF    splent_feature_auth or splent-io/splent_feature_auth
    SLOT           Hook slot name, e.g.  layout.sidebar
    FUNCTION_NAME  Python function name for the hook callback

    \b
    The command:
      1. Adds an import if hooks.py does not exist yet.
      2. Appends a function stub for FUNCTION_NAME.
      3. Appends register_template_hook(SLOT, FUNCTION_NAME).
      4. Updates [tool.splent.contract.provides].hooks in pyproject.toml.

    \b
    Example:
      splent feature:hook-add splent_feature_notes layout.sidebar render_notes_sidebar
    """
    _check_slot(slot)
    _check_function_name(function_name)

    workspace = str(context.workspace())
    feature_path, ns, name = resolve_editable(
        feature_ref, workspace, "feature:hook-add"
    )

    package_dir = feature_path / "src" / ns / name
    if not package_dir.is_dir():
        raise SystemExit(f"❌ Feature package not found: {package_dir}")

    hooks_path = package_dir / "hooks.py"
    existing = parse_hooks(hooks_path)
    existing_slots = {s for s, _ in existing}
    existing_funcs = {f for _, f in existing}

    if slot in existing_slots:
        click.secho(
            f"❌ Slot '{slot}' is already registered in hooks.py.\n"
            f"   Run  splent feature:hooks {name}  to see current hooks.",
            fg="red",
        )
        raise SystemExit(1)

    if function_name in existing_funcs:
        click.secho(
            f"❌ Function name '{function_name}' is already defined in hooks.py.\n"
            f"   Choose a different function name.",
            fg="red",
        )
        raise SystemExit(1)

    # Work out both files before writing either, so a pyproject that cannot
    # be edited leaves hooks.py as it was.
    pyproject_path = feature_path / "pyproject.toml"
    new_pyproject = None
    if pyproject_path.exists():
        new_pyproject, changed = rewrite_provides_hooks(
            pyproject_path.read_text(encoding="utf-8"),
            lambda hooks: hooks if slot in hooks else sorted(set(hooks) | {slot}),
        )
        if not changed:
            new_pyproject = None

    current = hooks_path.read_text() if hooks_path.exists() else ""
    atomic_write(hooks_path, _with_hook(current, slot, function_name))
    click.secho(f"✅ Hook '{slot}' → {function_name}() added to hooks.py.", fg="green")

    if new_pyproject is not None:
        atomic_write(pyproject_path, new_pyproject)
    click.secho("✅ Contract updated in pyproject.toml.", fg="green")

    click.echo()
    click.echo("  Implement your hook at:")
    click.echo(f"  {hooks_path}")
    click.echo()


cli_commands = [feature_hook_add, old_name("feature:hook:add", feature_hook_add)]
