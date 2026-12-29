"""Dependency overrides: a version of a package that replaces whatever any
requirement asks of it.

A feature declares one when a package it depends on pins a dependency more
tightly than it needs. flamapy-sat pins ``python-sat~=0.1.7``, a release with
no wheel for current Pythons, so every install compiled it for two minutes;
``python-sat>=1.8.dev19`` serves the same API from a wheel. The declaration is
uv's own, in the feature's pyproject.toml::

    [tool.uv]
    override-dependencies = ["python-sat>=1.8.dev19"]

so ``uv pip install`` in the feature's checkout already honours it. A product
collects the overrides of every feature it declares, and its own
``[tool.uv] override-dependencies``, which win over a feature's, into
``docker/requirements.overrides``. product:build writes that file, the
production image installs with it, and the development install collects the
same set from the features it links. pip has no overrides, so only uv applies
them.
"""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Iterable, Sequence

import click
from splent_cli.utils import project_toml

# Next to docker/requirements.lock, and versioned with it.
OVERRIDES_FILE = "requirements.overrides"

# The CLI's own [tool.uv] override-dependencies, for its uvl extra. A wheel
# does not carry them, so the CI workflows that install the CLI from PyPI
# render them from here. A test keeps the two in step.
CLI_OVERRIDES = ("python-sat>=1.8.dev19",)


def overrides_path(product_path: str) -> str:
    return os.path.join(product_path, "docker", OVERRIDES_FILE)


def declared_overrides(pyproject_path: str) -> list[str]:
    """``[tool.uv] override-dependencies`` of one pyproject.toml, or []."""
    try:
        with open(pyproject_path, "rb") as fh:
            data = project_toml.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    entries = data.get("tool", {}).get("uv", {}).get("override-dependencies") or []
    return [str(e).strip() for e in entries if str(e).strip()]


def read_overrides(path: str) -> list[str]:
    """The entries of a docker/requirements.overrides, or [] without one."""
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def _name(requirement: str) -> str:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    try:
        return canonicalize_name(Requirement(requirement).name)
    except InvalidRequirement as exc:
        raise click.ClickException(
            f"Invalid override {requirement!r} in [tool.uv] override-dependencies: {exc}"
        ) from None


def merge_overrides(
    product_entries: Iterable[str],
    feature_entries: Iterable[tuple[str, Iterable[str]]],
) -> list[str]:
    """One override per package, sorted by package.

    ``feature_entries`` is (who, entries) per feature. The product's own entry
    for a package wins over any feature's. Two features that override one
    package differently are refused, since neither can be picked for the
    other: the product settles it by overriding that package itself.
    """
    chosen: dict[str, str] = {}
    origin: dict[str, str] = {}
    own = {_name(entry): entry for entry in product_entries}
    for who, entries in feature_entries:
        for entry in entries:
            name = _name(entry)
            if name in own:
                continue
            if name in chosen and chosen[name] != entry:
                raise click.ClickException(
                    f"{origin[name]} overrides {chosen[name]!r} and {who} "
                    f"overrides {entry!r}. Override {name} in the product's "
                    f"[tool.uv] override-dependencies to choose."
                )
            chosen.setdefault(name, entry)
            origin.setdefault(name, who)
    chosen.update(own)
    return [chosen[name] for name in sorted(chosen)]


def product_overrides(
    workspace: str, product: str, features: Sequence[str]
) -> list[str]:
    """The overrides of a product and every feature it declares."""
    from splent_cli.services import compose

    product_pyproject = os.path.join(workspace, product, "pyproject.toml")
    per_feature = []
    for feature in features:
        clean = compose.normalize_feature_ref(feature)
        pyproject = os.path.join(
            compose.feature_dir(workspace, clean), "pyproject.toml"
        )
        per_feature.append((clean, declared_overrides(pyproject)))
    return merge_overrides(declared_overrides(product_pyproject), per_feature)


def without_overridden(text: str, overrides: Sequence[str]) -> str:
    """``text``, a constraints file, without the lines of the packages
    ``overrides`` replaces.

    uv applies an override to requirements but not to constraints, so a lock
    written before the override, still pinning python-sat==0.1.8.dev17, left
    no solution. The override is the newer decision and wins.
    """
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name

    replaced = {_name(entry) for entry in overrides}
    kept = []
    for line in text.splitlines(keepends=True):
        bare = line.split("#", 1)[0].strip()
        if bare and not bare.startswith("-"):
            try:
                if canonicalize_name(Requirement(bare).name) in replaced:
                    continue
            except InvalidRequirement:
                pass
        kept.append(line)
    return "".join(kept)


def overrides_text(overrides: Sequence[str]) -> str:
    return "".join(f"{entry}\n" for entry in overrides)


def overrides_for_env(workspace: str, product: str, env: str | None) -> list[str]:
    """The overrides of ``product`` and the features it declares for ``env``.

    Two features that disagree are reported and no override is applied, so
    the install that asked still runs, as pip would have run it.
    """
    from splent_cli.utils.feature_utils import read_features_from_data

    try:
        with open(os.path.join(workspace, product, "pyproject.toml"), "rb") as fh:
            data = project_toml.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    try:
        return product_overrides(workspace, product, read_features_from_data(data, env))
    except click.ClickException as exc:
        click.secho(f"    {exc.message} Installing without overrides.", fg="yellow")
        return []


# $1 is the path to install, the rest is the pip command to fall back on; the
# overrides arrive on stdin. Without setuptools in the image the first uv run
# fails and the second builds in isolation, as the development install does.
_CONTAINER_INSTALL = """\
f="$(mktemp)" || exit 1
cat > "$f"
p="$1"; shift
if command -v uv >/dev/null 2>&1 && {
    uv pip install --system -q --overrides "$f" --no-build-isolation -e "$p" ||
    uv pip install --system -q --overrides "$f" -e "$p"
}; then rc=0; else "$@"; rc=$?; fi
rm -f "$f"
exit "$rc"
"""


def container_install(
    container_id: str, pip_cmd: Sequence[str], target: str, overrides: Sequence[str]
) -> tuple[list[str], str | None]:
    """The argv, and its stdin, that installs ``target`` editable in a
    running container.

    ``pip_cmd`` is the pip command that installs it. With no overrides it
    runs as it is. With some, uv installs with them when the image has it,
    since pip would hold to a dependency's pin and undo the override, and
    ``pip_cmd`` runs only when uv is missing or refuses.
    """
    if not overrides:
        return ["docker", "exec", container_id, *pip_cmd], None
    return [
        "docker",
        "exec",
        "-i",
        container_id,
        "sh",
        "-c",
        _CONTAINER_INSTALL,
        "sh",
        target,
        *pip_cmd,
    ], overrides_text(overrides)


def local_install(
    pip_cmd: Sequence[str],
    target: str,
    overrides: Sequence[str],
    *,
    run=None,
    **run_kwargs,
):
    """Install ``target`` editable into this interpreter: with uv and the
    overrides when there are any and uv is on PATH, else with ``pip_cmd``.
    ``run`` is the caller's runner, splent_cli.utils.proc.run by default."""
    import shutil
    import tempfile

    if run is None:
        from splent_cli.utils.proc import run

    uv = shutil.which("uv") if overrides else None
    if uv:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".overrides", encoding="utf-8"
        ) as fh:
            fh.write(overrides_text(overrides))
            fh.flush()
            result = run(
                [
                    uv,
                    "pip",
                    "install",
                    "--python",
                    sys.executable,
                    "-q",
                    "--overrides",
                    fh.name,
                    "-e",
                    target,
                ],
                **run_kwargs,
            )
        if result.returncode == 0:
            return result
    return run(list(pip_cmd), **run_kwargs)


def write_overrides(product_path: str, overrides: Sequence[str]) -> bool:
    """Keep docker/requirements.overrides at ``overrides``, absent when there
    are none. Returns whether the file changed."""
    from splent_cli.utils.io_utils import atomic_write

    path = overrides_path(product_path)
    try:
        with open(path, encoding="utf-8") as fh:
            current = fh.read()
    except OSError:
        current = None
    if not overrides:
        if current is None:
            return False
        os.remove(path)
        return True
    text = overrides_text(overrides)
    if text == current:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write(path, text)
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m splent_cli.utils.dependency_overrides PRODUCT_DIR [FEATURE_DIR...]``

    Prints the overrides of the product and the features whose checkouts are
    given, one per line. The development install runs it on the features it
    links, which it reaches by path rather than by pin.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(main.__doc__, file=sys.stderr)
        return 2
    product_dir, feature_dirs = args[0], args[1:]
    try:
        merged = merge_overrides(
            declared_overrides(os.path.join(product_dir, "pyproject.toml")),
            [
                (
                    os.path.basename(d.rstrip("/")),
                    declared_overrides(os.path.join(d, "pyproject.toml")),
                )
                for d in feature_dirs
            ],
        )
    except click.ClickException as exc:
        print(exc.message, file=sys.stderr)
        return 1
    sys.stdout.write(overrides_text(merged))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
