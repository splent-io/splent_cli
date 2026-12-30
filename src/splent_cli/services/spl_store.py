"""Where SPL models live, and how a name becomes a UVL file on disk.

Three places hold a model, and they are tried in this order:

1. The working copy, ``<workspace>/splent_spl_<name>/``. This is the
   developer's own repository, the mirror image of ``splent_feature_<name>/``.
   It is where a model is edited and where a model that has never been
   published lives. It is never written to by the resolver.
2. The cache, ``<workspace>/.splent_cache/spls/<name>@<version or DOI>/``.
   This mirrors ``.splent_cache/features/<org>/<feature>@<version>``. It is
   derived data: deleting it costs one download and nothing else. The leaf is
   keyed on the version when the pin records one and on the DOI otherwise,
   never on the name alone, so two products pinning two versions of one SPL
   never share a directory.
3. UVLHub, by DOI. Whatever comes down is written into the cache, so the
   next resolution and every resolution after it works offline.

The bootstrap problem and its answer
------------------------------------
A product declares only the NAME of its SPL, and a name cannot be turned
into a download without something that maps names to DOIs. A central
directory would have to be reachable from every deployment, including the
deployment of the marketplace itself, which is circular.

So the product records the DOI alongside the name, in its own
``pyproject.toml``:

.. code-block:: toml

    [tool.splent]
    spl = "cms_spl"

    [tool.splent.spl_model]
    mirror = "uvlhub.io"
    doi = "10.5281/zenodo.21610307"
    concept_doi = "10.5281/zenodo.21610306"
    version = "v2"

``doi`` pins the exact bytes, the way ``org/repo@version`` pins a feature.
``concept_doi`` is the DOI of the line rather than of one version. UVLHub
persists it and it never changes, so :func:`read_pin` gives ``spl:outdated``
enough to say "you pin v2, the line is on v5" without a directory service.

With that, deriving a product needs the product's own repository and UVLHub.
It never needs the marketplace and never needs this workspace to hold any
particular other repository.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

import click

from splent_cli.services import context, line_model
from splent_cli.utils import project_toml
from splent_cli.utils.io_utils import atomic_write

WORKING_COPY_PREFIX = "splent_spl_"
CACHE_ROOT_PARTS = (".splent_cache", "spls")
METADATA_FILENAME = "metadata.toml"
DEFAULT_MIRROR = "uvlhub.io"


# ---------------------------------------------------------------------------
# The pin: what a product records so its SPL name resolves on its own
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SplPin:
    """Everything needed to fetch one SPL model, plus what it belongs to.

    ``doi`` is the version DOI and is what gets downloaded. ``concept_doi``
    identifies the line across versions and is what tells a developer they
    have fallen behind. ``version`` is human-facing and is what the cache
    directory is keyed on when it is known.
    """

    name: str
    doi: str | None = None
    concept_doi: str | None = None
    version: str | None = None
    mirror: str = DEFAULT_MIRROR
    file: str | None = None
    description: str = ""

    @property
    def remote_file(self) -> str:
        """Filename to ask UVLHub for.

        The name on UVLHub is not always ``<name>.uvl`` (sample_splent_spl up
        to v3 published ``sample_splent_app.uvl``, and products pinned to those
        versions still need it), so it is recorded separately and only
        defaulted when nothing said otherwise.
        """
        return self.file or f"{self.name}.uvl"

    @property
    def fetchable(self) -> bool:
        return bool(self.doi and self.mirror)


# ---------------------------------------------------------------------------
# Built-in pins: the models a fresh workspace knows before it holds anything
# ---------------------------------------------------------------------------

# A workspace fresh from Getting started holds splent_cli and splent_framework
# and nothing else, so no working copy, cache entry or product can name a
# model yet. Without this, the very first command of the first tutorial
# (spl:list) printed an empty list and spl:fetch had no DOI to download. The
# sample line is the one every tutorial derives from, so the CLI ships its pin.
# It is the least authoritative source there is: any product, working copy or
# cache entry that says something else wins.
BUILTIN_PINS: dict[str, SplPin] = {
    "sample_splent_spl": SplPin(
        name="sample_splent_spl",
        doi="10.5281/zenodo.23076870",
        concept_doi="10.5281/zenodo.18873371",
        version="v4",
        file="sample_splent_spl.uvl",
        description="Sample SPLENT app, the product line the tutorials use",
    ),
}


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def working_copy_dirname(name: str) -> str:
    """Directory name for the editable copy of *name*.

    SPL names already carry a ``_spl`` suffix by convention, and
    ``splent_spl_cms_spl`` reads like a stutter, so the suffix is dropped:
    ``cms_spl`` is edited in ``splent_spl_cms/``. The literal form is still
    accepted when resolving, so a repository cloned under the un-stripped name
    is never orphaned.
    """
    core = name[: -len("_spl")] if name.endswith("_spl") else name
    return f"{WORKING_COPY_PREFIX}{core or name}"


def working_copy_candidates(workspace: str | os.PathLike, name: str) -> list[Path]:
    """Every directory that may hold the editable copy, best first.

    The conventional folders come first, then any folder at the workspace
    root whose ``metadata.toml`` names the line, whatever it is called: a
    repository cloned as ``shop-line`` is still the working copy of
    ``shop_line``.
    """
    root = Path(workspace)
    stripped = working_copy_dirname(name)
    literal = f"{WORKING_COPY_PREFIX}{name}"
    seen: list[Path] = [root / stripped]
    if literal != stripped:
        seen.append(root / literal)
    seen.extend(path for path in _declared_copies(root, name) if path not in seen)
    return seen


def _declared_name(folder: Path) -> str | None:
    """The ``[spl].name`` the folder's metadata.toml declares, if any."""
    if not (folder / METADATA_FILENAME).is_file():
        return None
    spl = _load_toml(folder / METADATA_FILENAME).get("spl")
    name = spl.get("name") if isinstance(spl, dict) else None
    return name if isinstance(name, str) and name else None


def _declared_copies(root: Path, name: str) -> list[Path]:
    """Folders at *root*, hidden ones left out, that declare the line *name*."""
    return [
        entry
        for entry in sorted(_safe_iterdir(root))
        if entry.is_dir()
        and not entry.name.startswith(".")
        and _declared_name(entry) == name
    ]


def working_copy(workspace: str | os.PathLike, name: str) -> Path | None:
    """The editable copy of *name* if one exists in the workspace."""
    for candidate in working_copy_candidates(workspace, name):
        if candidate.is_dir():
            return candidate
    return None


def create_working_copy(
    workspace: str | os.PathLike, name: str, source_uvl: str | os.PathLike
) -> Path:
    """Start a working copy of *name* from the model at *source_uvl*.

    For editing a model that so far only exists in the cache. The cache is
    derived data (a later fetch or a cleared cache would silently undo an edit
    made there), so a lasting change belongs in ``splent_spl_<name>/``, which
    then wins over the cache for every product that uses the line. The
    metadata of the cached copy (its DOI and version) travels with it, so the
    working copy still says which published model it started from.
    """
    source = Path(source_uvl)
    target_dir = working_copy_candidates(workspace, name)[0]
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / uvl_filename(name)
    atomic_write(str(target), source.read_text(encoding="utf-8"))

    meta = source.parent / METADATA_FILENAME
    if meta.is_file():
        atomic_write(
            str(target_dir / METADATA_FILENAME), meta.read_text(encoding="utf-8")
        )
    else:
        write_metadata(target_dir, read_pin(workspace, name))
    gitignore = target_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*.uvl.bak\n", encoding="utf-8")

    _give_to_workspace_owner(workspace, target_dir)
    return target


def _give_to_workspace_owner(workspace: str | os.PathLike, directory: Path) -> None:
    """The CLI runs as root in its container; the working copy is the user's."""
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    try:
        st = os.stat(workspace)
    except OSError:
        return
    if st.st_uid == 0:
        return
    for path in [directory, *directory.rglob("*")]:
        try:
            os.lchown(path, st.st_uid, st.st_gid)
        except OSError:
            pass


def cache_root(workspace: str | os.PathLike) -> Path:
    return Path(workspace).joinpath(*CACHE_ROOT_PARTS)


def doi_slug(doi: str) -> str:
    """A DOI as a single filesystem-safe path segment.

    ``10.5281/zenodo.20837624`` becomes ``10.5281_zenodo.20837624``. Kept
    readable rather than hashed, because the point of the directory name is
    that a developer can look at the cache and see which record is in it.
    """
    return re.sub(r"[^A-Za-z0-9._-]+", "_", doi.strip()).strip("_")


def _shown(name) -> str:
    """*name* quoted for a message, with control characters made visible."""
    text = str(name or "")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        return repr(text)
    return f"'{text}'"


def _checked_name(name: str) -> str:
    """*name* when it can be a single directory and file name, else refuse.

    The name comes from a product's pyproject.toml, a metadata.toml or a
    marketplace answer, and it is joined onto the cache root and used as the
    model's file name. A separator or ``..`` would lead the write elsewhere.
    """
    text = str(name or "")
    if (
        not text.strip()
        or "/" in text
        or "\\" in text
        or ".." in text
        or text.startswith(".")
        or any(ord(char) < 32 or ord(char) == 127 for char in text)
    ):
        raise click.ClickException(
            f"{_shown(name)} is not a valid SPL name: it must be a single "
            "directory name, with no path separators, no '..' and no control "
            "characters."
        )
    return text


def cache_dir(
    workspace: str | os.PathLike,
    name: str,
    version: str | None = None,
    doi: str | None = None,
) -> Path:
    """Cache directory for a model, keyed like a cached feature.

    ``<name>@<version>`` when a version is pinned, so two products pinning two
    versions never fight over one directory.

    ``<name>@<doi slug>`` when there is no version but there is a DOI. Pins
    are often written with an empty version, so in practice most land here. Keying those on
    the name alone made every product in a workspace share one directory: the
    first one to resolve won, and every other product silently derived from a
    model it does not pin. The DOI is what the pin actually promises, so the
    DOI is what the directory is named after.

    Plain ``<name>`` only when neither is known.

    The version is slugged the way the DOI is, so a label such as ``v4`` or
    ``4`` keeps its name while one carrying ``/`` or ``..`` can never point
    the directory outside the cache.
    """
    name = _checked_name(name)
    version_slug = doi_slug(version) if version else ""
    if version_slug:
        leaf = f"{name}@{version_slug}"
    elif doi:
        leaf = f"{name}@{doi_slug(doi)}"
    else:
        leaf = name
    return cache_root(workspace) / leaf


def cached_doi(directory: str | os.PathLike) -> str | None:
    """The DOI recorded in a cache directory's ``metadata.toml``, if any."""
    meta = Path(directory) / METADATA_FILENAME
    if not meta.is_file():
        return None
    data = _load_toml(meta)
    spl = data.get("spl", {}) if isinstance(data.get("spl"), dict) else {}
    uvl = spl.get("uvl", {}) if isinstance(spl.get("uvl"), dict) else {}
    recorded = str(uvl.get("doi") or "").strip()
    return recorded or None


def _contradicts(directory: str | os.PathLike, doi: str | None) -> bool:
    """True when *directory* cannot be shown to hold the model of *doi*.

    A ``metadata.toml`` naming another DOI contradicts it. So does one that
    does not parse: it could have named anything, and reading it as "records
    nothing" would let it serve any DOI. A directory with no metadata at all
    was written before DOIs were tracked and is accepted.
    """
    if not doi:
        return False
    meta = Path(directory) / METADATA_FILENAME
    if not meta.is_file():
        return False
    try:
        with open(meta, "rb") as handle:
            tomllib.load(handle)
    except tomllib.TOMLDecodeError:
        return True
    except OSError:
        return False
    recorded = cached_doi(directory)
    return bool(recorded and recorded != doi)


def cache_candidates(
    workspace: str | os.PathLike,
    name: str,
    version: str | None = None,
    doi: str | None = None,
) -> list[Path]:
    """Cache directories to look in, most specific first.

    When *doi* is known, a directory whose recorded DOI contradicts it is not
    a candidate. A directory that records nothing is still accepted: it was
    written before DOIs were tracked, and refusing it would strand caches that
    are probably fine. A directory that names a different DOI is refused,
    because using it would derive a product from a model it does not pin, and
    so is one whose ``metadata.toml`` does not parse.
    """
    dirs = [cache_dir(workspace, name, version)] if version else []
    if doi:
        dirs.append(cache_dir(workspace, name, None, doi))
    dirs.append(cache_dir(workspace, name, None))
    if not version:
        # A pin without a version can still be served by whatever versioned
        # copy is already on disk, which is what keeps `spl:fetch` then
        # offline work honest.
        root = cache_root(workspace)
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                if entry.is_dir() and entry.name.startswith(f"{name}@"):
                    dirs.append(entry)

    seen: list[Path] = []
    for candidate in dirs:
        if candidate in seen:
            continue
        if _contradicts(candidate, doi):
            continue
        seen.append(candidate)
    return seen


def uvl_filename(name: str) -> str:
    """The model's filename on disk, whatever it is called on UVLHub."""
    return f"{name}.uvl"


# ---------------------------------------------------------------------------
# Reading pins
# ---------------------------------------------------------------------------


def _load_toml(path: Path) -> dict:
    try:
        with open(path, "rb") as handle:
            if path.name == "pyproject.toml":
                return project_toml.load(handle)
            return tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def pin_from_metadata(name: str, data: dict) -> SplPin:
    """Build a pin from a ``metadata.toml`` body."""
    spl = data.get("spl", {}) if isinstance(data.get("spl"), dict) else {}
    uvl = spl.get("uvl", {}) if isinstance(spl.get("uvl"), dict) else {}
    return SplPin(
        name=str(spl.get("name") or name),
        doi=(str(uvl.get("doi")).strip() or None) if uvl.get("doi") else None,
        concept_doi=(
            (str(uvl.get("concept_doi")).strip() or None)
            if uvl.get("concept_doi")
            else None
        ),
        version=(str(uvl.get("version")).strip() or None)
        if uvl.get("version")
        else None,
        mirror=str(uvl.get("mirror") or DEFAULT_MIRROR),
        file=(str(uvl.get("file")).strip() or None) if uvl.get("file") else None,
        description=str(spl.get("description") or ""),
    )


def pin_from_pyproject(data: dict) -> SplPin | None:
    """Build a pin from a product's parsed ``pyproject.toml``.

    Returns None when the product declares no SPL at all. A product that
    declares a name but no DOI still gets a pin, because a workspace that has
    the working copy on disk does not need one.
    """
    splent = data.get("tool", {}).get("splent", {})
    name = splent.get("spl")
    if not name or not isinstance(name, str):
        return None
    model = splent.get("spl_model", {})
    if not isinstance(model, dict):
        model = {}

    def _val(key: str) -> str | None:
        raw = model.get(key)
        if raw is None:
            return None
        text = str(raw).strip()
        return text or None

    return SplPin(
        name=name,
        doi=_val("doi"),
        concept_doi=_val("concept_doi"),
        version=_val("version"),
        mirror=_val("mirror") or DEFAULT_MIRROR,
        file=_val("file"),
    )


def read_pin(
    workspace: str | os.PathLike,
    name: str,
    *,
    product: str | None = None,
    include_products: bool = True,
    doi: str | None = None,
) -> SplPin:
    """Best pin available for *name*, from every place that knows something.

    Order, most authoritative first:

    1. the product asking, when one is asking, because its pin is the record
       that travels with the deployment;
    2. the working copy, because an author editing the model knows more about
       it than anything downstream does;
    3. any product in the workspace that pins this SPL. The commands that most
       need a DOI (spl:fetch, spl:list, spl:info) all run detached, so without
       this they would have nowhere to read one from. ``include_products=False``
       leaves them out, for the commands that ask what the workspace itself
       holds (spl:outdated, spl:pin), where a sibling product's pin is not it;
    4. the cache: the entry recording the chosen DOI when there is one, else
       the newest entry. It is whatever a previous fetch happened to record
       and is therefore the most likely to be stale;
    5. the pin the CLI ships, for the sample line.

    A pin is one unit. The DOI comes from the first source that records one
    (or from *doi* when the caller names it), and the concept DOI, version,
    file and mirror only from sources that record that same DOI or none at
    all. Merging field by field paired one source's DOI with another's
    version and file, which downloaded a file that DOI does not have, or
    cached it under a version it is not.
    """
    sources: list[SplPin] = []

    if product:
        product_pin = read_product_pin(workspace, product)
        if product_pin and product_pin.name == name:
            sources.append(product_pin)

    copy = working_copy(workspace, name)
    if copy is not None:
        sources.append(pin_from_metadata(name, _load_toml(copy / METADATA_FILENAME)))

    if include_products:
        for entry in _safe_iterdir(Path(workspace)):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if product and entry.name == product:
                continue
            candidate_pin = read_product_pin(workspace, entry.name)
            if candidate_pin and candidate_pin.name == name and candidate_pin.doi:
                sources.append(candidate_pin)

    chosen = (doi or "").strip() or next((src.doi for src in sources if src.doi), None)

    cached = _cache_pins(workspace, name)
    matching = [pin for pin, _ in cached if chosen and pin.doi == chosen]
    if matching:
        sources.append(matching[0])
    elif cached:
        sources.append(_newest(cached))

    builtin = BUILTIN_PINS.get(name)
    if builtin is not None:
        sources.append(builtin)

    if not chosen:
        chosen = next((src.doi for src in sources if src.doi), None)

    merged = SplPin(name=name, doi=chosen)
    for source in sources:
        agrees = not source.doi or source.doi == chosen
        merged = SplPin(
            name=name,
            doi=chosen,
            concept_doi=merged.concept_doi or (source.concept_doi if agrees else None),
            version=merged.version or (source.version if agrees else None),
            mirror=merged.mirror
            if merged.mirror != DEFAULT_MIRROR or not agrees
            else source.mirror,
            file=merged.file or (source.file if agrees else None),
            description=merged.description or source.description,
        )
    return merged


def _cache_pins(workspace: str | os.PathLike, name: str) -> list[tuple[SplPin, float]]:
    """(pin, metadata mtime) for every cache entry of *name* that parses."""
    found: list[tuple[SplPin, float]] = []
    for entry in _safe_iterdir(cache_root(workspace)):
        if not entry.is_dir():
            continue
        if entry.name != name and not entry.name.startswith(f"{name}@"):
            continue
        meta = entry / METADATA_FILENAME
        try:
            with open(meta, "rb") as handle:
                data = tomllib.load(handle)
            mtime = meta.stat().st_mtime
        except (OSError, tomllib.TOMLDecodeError):
            continue
        found.append((pin_from_metadata(name, data), mtime))
    return found


def _newest(cached: list[tuple[SplPin, float]]) -> SplPin:
    """The newest of several cache entries.

    By version when every entry's label reads as a number (``v2`` < ``v10``),
    because the fetch time says when it was downloaded, not when it was
    published. By the time metadata.toml was written otherwise.
    """
    keys = [_version_key(pin.version) for pin, _ in cached]
    if all(key is not None for key in keys):
        return max(zip(keys, cached), key=lambda item: item[0])[1][0]
    return max(cached, key=lambda item: item[1])[0]


def _version_key(label: str | None) -> tuple[int, ...] | None:
    """``v4``, ``4`` and ``1.2.0`` as comparable numbers, else None."""
    text = (label or "").strip().lower()
    if text.startswith("v"):
        text = text[1:]
    parts = text.split(".")
    if not text or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def compare_versions(left: str | None, right: str | None) -> int | None:
    """1 when *left* is newer, -1 when older, 0 when equal, None when unknown.

    Version labels are free-form, so only labels that both read as numbers
    are compared. Anything else is "cannot tell", never a guess.
    """
    a, b = _version_key(left), _version_key(right)
    if a is None or b is None:
        return None
    return (a > b) - (a < b)


def workspace_model(workspace: str | os.PathLike, name: str) -> SplPin | None:
    """The model this workspace itself holds for *name*, if it records a DOI.

    The working copy's metadata, else the newest cache entry. Products are
    never it (a sibling product's pin is not what the workspace holds), and
    neither is the pin the CLI ships.
    """
    copy = working_copy(workspace, name)
    if copy is not None:
        pin = pin_from_metadata(name, _load_toml(copy / METADATA_FILENAME))
        if pin.doi:
            return pin
    cached = [(pin, mtime) for pin, mtime in _cache_pins(workspace, name) if pin.doi]
    return _newest(cached) if cached else None


def read_product_pin(workspace: str | os.PathLike, product: str) -> SplPin | None:
    """The pin recorded by *product*'s own pyproject.toml, if any."""
    path = Path(workspace) / product / "pyproject.toml"
    if not path.is_file():
        return None
    return pin_from_pyproject(_load_toml(path))


def active_product_pin(workspace: str | os.PathLike) -> SplPin | None:
    """The pin of the active product, when there is one."""
    product = context.active_app()
    if not product:
        return None
    return read_product_pin(workspace, product)


# ---------------------------------------------------------------------------
# Writing pins into a product
# ---------------------------------------------------------------------------

_MODEL_HEADER = "[tool.splent.spl_model]"
_SPLENT_HEADER = "[tool.splent]"
_SPL_KEY_RE = re.compile(r"^\s*spl\s*=")


def render_pin_block(pin: SplPin) -> str:
    """The ``[tool.splent.spl_model]`` block as it is written to disk."""
    lines = [
        _MODEL_HEADER,
        f'mirror = "{_toml_escape(pin.mirror or DEFAULT_MIRROR)}"',
        f'doi = "{_toml_escape(pin.doi or "")}"',
        f'concept_doi = "{_toml_escape(pin.concept_doi or "")}"',
        f'version = "{_toml_escape(pin.version or "")}"',
    ]
    if pin.file:
        lines.append(f'file = "{_toml_escape(pin.file)}"')
    return "\n".join(lines)


def _table_header(line: str) -> str | None:
    """The table a line opens, normalised, or None when it opens none.

    A header may carry a trailing comment (``[tool.splent.spl_model]  # ...``)
    and spaces inside the brackets. Matching the raw line missed those, so a
    re-pin appended a second block and the file no longer parsed.
    """
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    if "#" in stripped:
        stripped = stripped.split("#", 1)[0].rstrip()
    if not stripped.endswith("]"):
        return None
    return re.sub(r"\s+", "", stripped)


def _block_bounds(lines: list[str]) -> tuple[int, int] | None:
    """Span of an existing spl_model block, comments above it included."""
    for index, line in enumerate(lines):
        if _table_header(line) != _MODEL_HEADER:
            continue
        start = index
        while start > 0 and lines[start - 1].lstrip().startswith("#"):
            start -= 1
        end = index + 1
        while end < len(lines):
            if _table_header(lines[end]) is not None:
                break
            end += 1
        # Comments that introduce the NEXT table belong to it, not to this one.
        while end - 1 > index and lines[end - 1].lstrip().startswith("#"):
            end -= 1
        while end - 1 > index and not lines[end - 1].strip():
            end -= 1
        return start, end
    return None


def _with_spl_name(lines: list[str], name: str) -> list[str]:
    """*lines* with ``[tool.splent].spl`` set to *name*."""
    entry = f'spl = "{_toml_escape(name)}"'
    for index, line in enumerate(lines):
        if _table_header(line) != _SPLENT_HEADER:
            continue
        end = index + 1
        while end < len(lines) and _table_header(lines[end]) is None:
            if _SPL_KEY_RE.match(lines[end]):
                return [*lines[:end], entry, *lines[end + 1 :]]
            end += 1
        return [*lines[: index + 1], entry, *lines[index + 1 :]]
    # No [tool.splent] table at all: open one right before the pin block.
    bounds = _block_bounds(lines)
    at = bounds[0] if bounds else len(lines)
    return [*lines[:at], _SPLENT_HEADER, entry, "", *lines[at:]]


def write_product_pin(
    pyproject_path: str | os.PathLike, pin: SplPin, *, allow_switch: bool = False
) -> None:
    """Record *pin* in a product's pyproject.toml, replacing any older block.

    The block is machine-managed, so it is replaced wholesale when present and
    appended at the end of the file when not. It is never inserted into the
    middle of ``[tool.splent]``: opening a sub-table there would silently
    reparent every key that follows it.

    ``[tool.splent].spl`` is written in the same edit when the product does
    not declare an SPL yet. A product that declares a different one is
    refused unless *allow_switch*, which moves the declaration too: a pin
    under one name and a DOI of another line resolves the wrong model.

    The new text is parsed and checked (name and DOI) before anything is
    written, so a failure leaves the file exactly as it was.
    """
    path = Path(pyproject_path)
    text = path.read_text(encoding="utf-8")
    try:
        current = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(
            f"{path} is not valid TOML ({exc}). Fix it before recording the SPL "
            "model pin. Nothing was written."
        )
    splent = current.get("tool", {}).get("splent", {})
    declared = splent.get("spl") if isinstance(splent, dict) else None
    if declared and declared != pin.name and not allow_switch:
        raise click.ClickException(
            f'{path} declares spl = "{declared}", not {pin.name}. Nothing was written.'
        )

    lines = text.splitlines()
    block = render_pin_block(pin).splitlines()

    bounds = _block_bounds(lines)
    if bounds is not None:
        start, end = bounds
        lines[start:end] = block
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(block)
    if declared != pin.name:
        lines = _with_spl_name(lines, pin.name)

    new_text = "\n".join(lines) + "\n"
    try:
        written = pin_from_pyproject(tomllib.loads(new_text))
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(
            f"{path} would not be valid TOML after recording the SPL model pin "
            f"({exc}). Nothing was written."
        )
    expected_doi = (pin.doi or "").strip() or None
    if written is None or written.name != pin.name or written.doi != expected_doi:
        raise click.ClickException(
            f"{path} did not validate after recording the SPL model pin. "
            "Nothing was written."
        )

    atomic_write(str(path), new_text)


def write_metadata(directory: str | os.PathLike, pin: SplPin) -> Path:
    """Write a ``metadata.toml`` describing *pin* into *directory*.

    Every value is escaped and the text is parsed before it is written. A
    broken file reads as "records no DOI", which used to let the cache serve
    that model for any DOI.
    """
    target = Path(directory) / METADATA_FILENAME
    body = [
        "[spl]",
        f'name = "{_toml_escape(pin.name)}"',
        f'description = "{_toml_escape(pin.description)}"',
        "",
        "[spl.uvl]",
        f'mirror = "{_toml_escape(pin.mirror or DEFAULT_MIRROR)}"',
        f'doi = "{_toml_escape(pin.doi or "")}"',
        f'concept_doi = "{_toml_escape(pin.concept_doi or "")}"',
        f'version = "{_toml_escape(pin.version or "")}"',
        f'file = "{_toml_escape(pin.remote_file)}"',
    ]
    text = "\n".join(body) + "\n"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(
            f"Could not record the metadata of '{pin.name}' in {target}: {exc}"
        )
    recorded = data.get("spl", {})
    if recorded.get("name") != pin.name or recorded.get("uvl", {}).get("doi") != (
        pin.doi or ""
    ):
        raise click.ClickException(
            f"Could not record the metadata of '{pin.name}' in {target}."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(str(target), text)
    return target


def _toml_escape(value: str | None) -> str:
    """*value* as the inside of a TOML basic string."""
    out: list[str] = []
    for char in str(value or ""):
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif char == '"':
            out.append('\\"')
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    return "".join(out)


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def source_uvl(workspace: str | os.PathLike, name: str) -> str | None:
    """The model in the working copy as its author writes it, to edit it.

    To read the model use :func:`find_uvl`: this file may import others.
    """
    copy = working_copy(workspace, name)
    if copy is None:
        return None
    local = copy / uvl_filename(name)
    if local.is_file():
        return str(local)
    # An author may keep the model under the name UVLHub knows it by.
    for candidate in sorted(copy.glob("*.uvl")):
        return str(candidate)
    return None


def find_uvl(
    workspace: str | os.PathLike,
    name: str,
    *,
    version: str | None = None,
    doi: str | None = None,
) -> str | None:
    """Path to the model if it is already on disk. Never touches the network.

    Pass *doi* whenever the caller has a pin. Without it the cache answers with
    whatever copy of *name* it happens to hold, which is how a product ended up
    deriving from another product's version of the same SPL.

    A working copy that imports the models of its features comes back as one
    file with all of them (:mod:`splent_cli.services.line_model`).
    """
    local = source_uvl(workspace, name)
    if local is not None:
        return line_model.whole(local)

    for directory in cache_candidates(workspace, name, version, doi):
        cached = directory / uvl_filename(name)
        if cached.is_file():
            return str(cached)
    return None


def fetch_uvl(
    workspace: str | os.PathLike,
    pin: SplPin,
    *,
    force: bool = False,
    quiet: bool = False,
) -> str:
    """Download the model named by *pin* into the cache and return its path.

    The cache is the only thing written. A working copy belongs to the
    developer and is never overwritten by a fetch, and a target that would
    resolve outside ``.splent_cache/spls/`` is refused before anything is
    downloaded.

    A cached copy is reused only when its ``metadata.toml`` records the
    pinned DOI or nothing at all. When the version directory holds another
    DOI's model (two pins sharing a version label), this pin is cached in its
    DOI-keyed directory instead, so neither overwrites the other.
    """
    from splent_cli.commands.uvl.uvl_utils import resolve_uvlhub_raw_url

    if not pin.fetchable:
        raise click.ClickException(
            f"No DOI recorded for '{pin.name}', so there is nothing to download.\n"
            f"  Either create the model locally (splent spl:create {pin.name}), or\n"
            f"  record its DOI in the product's pyproject.toml under "
            f"[tool.splent.spl_model]."
        )

    target_dir = cache_dir(workspace, pin.name, pin.version, pin.doi)
    if _contradicts(target_dir, pin.doi):
        target_dir = cache_dir(workspace, pin.name, None, pin.doi)
    _require_inside_cache(workspace, target_dir)
    target = target_dir / uvl_filename(pin.name)
    if target.is_file() and not force and not _contradicts(target_dir, pin.doi):
        return str(target)

    url = resolve_uvlhub_raw_url(pin.mirror, pin.doi, pin.remote_file)
    if not quiet:
        click.echo(f"  Downloading UVL from {url}")

    import requests

    try:
        response = requests.get(url, timeout=20)
    except requests.RequestException as exc:
        raise click.ClickException(f"Failed to download UVL: {exc}")

    if response.status_code != 200:
        raise click.ClickException(f"UVLHub returned {response.status_code} for {url}")

    target_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(str(target), response.text)
    write_metadata(target_dir, pin)
    # Derived data, but in the user's workspace: root (the CLI container)
    # must not be the only one able to clear it.
    _give_to_workspace_owner(workspace, target_dir)

    if not quiet:
        click.echo(f"  UVL cached at {target}")
    return str(target)


def _require_inside_cache(workspace: str | os.PathLike, directory: Path) -> None:
    """Refuse a cache directory that resolves anywhere but under the cache root.

    Names and versions are checked where the path is built, but a symlink
    planted in the cache would still lead the write elsewhere.
    """
    root = cache_root(workspace).resolve()
    resolved = directory.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise click.ClickException(
            f"Refusing to write the SPL model to {resolved}: it is not inside {root}."
        )


def resolve_uvl(
    workspace: str | os.PathLike,
    name: str,
    *,
    product: str | None = None,
    pin: SplPin | None = None,
    allow_fetch: bool = True,
    quiet: bool = False,
) -> str:
    """Turn an SPL name into a readable UVL path.

    Working copy, then cache, then UVLHub by DOI. Raises ClickException with
    the three places it looked when it comes up empty.
    """
    resolved_pin = pin or read_pin(workspace, name, product=product)

    local = find_uvl(
        workspace, name, version=resolved_pin.version, doi=resolved_pin.doi
    )
    if local:
        return local

    if allow_fetch and resolved_pin.fetchable:
        if not quiet:
            click.secho(
                f"  No local model for '{name}', fetching it from UVLHub...",
                fg="yellow",
            )
        return fetch_uvl(workspace, resolved_pin, quiet=quiet)

    raise click.ClickException(missing_model_message(workspace, name, resolved_pin))


def product_uvl(
    workspace: str | os.PathLike,
    product: str,
    *,
    allow_fetch: bool = False,
    quiet: bool = True,
) -> str | None:
    """The UVL a product derives from, or None when it has none on disk.

    The default is offline. Most callers are diagnostics or run inside a
    container during boot, where a silent network round trip is the wrong
    thing to do; the ones that genuinely need the file ask for ``allow_fetch``.
    """
    pin = read_product_pin(workspace, product)
    if pin is None:
        return None
    local = find_uvl(workspace, pin.name, version=pin.version, doi=pin.doi)
    if local or not allow_fetch or not pin.fetchable:
        return local
    try:
        return fetch_uvl(workspace, pin, quiet=quiet)
    except click.ClickException:
        return None


def missing_model_message(
    workspace: str | os.PathLike, name: str, pin: SplPin | None = None
) -> str:
    """What to tell someone whose model is nowhere to be found."""
    pin = pin or SplPin(name=name)
    looked = [
        str(p / uvl_filename(name)) for p in working_copy_candidates(workspace, name)
    ]
    looked.extend(
        str(d / uvl_filename(name))
        for d in cache_candidates(workspace, name, pin.version, pin.doi)
    )
    lines = [f"No UVL model found for '{name}'.", "  Looked in:"]
    lines.extend(f"    {path}" for path in looked)
    if pin.fetchable:
        lines.append(f"  Download it with: splent spl:fetch {name}")
    else:
        lines.append(
            "  Nothing records a DOI for it. Record one under [tool.splent.spl_model]"
        )
        lines.append(
            f"  in the product's pyproject.toml, or run: splent spl:create {name}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]*$")


def known_spls(workspace: str | os.PathLike) -> list[str]:
    """Every SPL this workspace can name, from all three homes plus products.

    Working copies and cache entries are self-describing. Products contribute
    the SPLs they pin, which is what makes a workspace holding only products
    and no models still able to list, fetch and validate them.
    """
    root = Path(workspace)
    names: set[str] = set()

    for entry in _safe_iterdir(root):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        declared = _declared_name(entry)
        if declared:
            if _NAME_RE.match(declared):
                names.add(declared)
            continue
        if not entry.name.startswith(WORKING_COPY_PREFIX):
            continue
        core = entry.name[len(WORKING_COPY_PREFIX) :]
        if core and _NAME_RE.match(core):
            names.add(core if core.endswith("_spl") else f"{core}_spl")

    # Only directories that can be an SPL: a stray '.trash' or editor
    # leftover under the cache is not one, and naming it would make every
    # command that walks the list refuse it.
    for entry in _safe_iterdir(cache_root(root)):
        name = entry.name.split("@", 1)[0]
        if entry.is_dir() and _NAME_RE.match(name):
            names.add(name)

    for entry in _safe_iterdir(root):
        if not entry.is_dir() or not (entry / "pyproject.toml").is_file():
            continue
        pin = pin_from_pyproject(_load_toml(entry / "pyproject.toml"))
        if pin and _NAME_RE.match(pin.name):
            names.add(pin.name)

    names.update(BUILTIN_PINS)

    return sorted(names)


def products_pinning(workspace: str | os.PathLike, name: str) -> list[tuple[str, str]]:
    """(product, pinned version) for every product in the workspace using *name*.

    Publishing a new version does not move any product onto it. Saying which
    products are still on the old one is the difference between a DOI that was
    minted and a DOI that is in use.
    """
    found: list[tuple[str, str]] = []
    for entry in _safe_iterdir(Path(workspace)):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        pin = read_product_pin(workspace, entry.name)
        if pin and pin.name == name:
            found.append((entry.name, pin.version or pin.doi or "unpinned"))
    return found


def _safe_iterdir(path: Path) -> list[Path]:
    try:
        return sorted(path.iterdir())
    except (OSError, FileNotFoundError):
        return []
