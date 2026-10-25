"""The version of the CLI that is running, and of any package this Python runs.

An editable install records its version once, when it is installed, and the
checkout moves on with every release. So when the CLI runs from a checkout,
the checkout's pyproject.toml is the version; an installed wheel answers
through its metadata.

The same holds for every editable install, the framework's above all: the
containers run the workspace's checkouts, and after a release pip still
reported the version of the day each one was installed. A release gate
asking for ``splent_framework>=1.26`` then failed against a container that
runs 1.26, and check:env and version named different versions.
:func:`installed_version` reads the checkout for those.
"""

import json
import tomllib
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from urllib.parse import unquote, urlparse

from packaging.utils import canonicalize_name


def cli_version() -> str:
    import splent_cli

    pyproject = Path(splent_cli.__file__).resolve().parents[2] / "pyproject.toml"
    declared = _declared_version(pyproject, "splent_cli")
    if declared:
        return declared
    try:
        return version("splent_cli")
    except PackageNotFoundError:
        return "dev"


def installed_version(name: str) -> str | None:
    """The version of the distribution NAME this Python runs, None without it.

    For an editable install, the version its checkout's pyproject.toml
    declares, which is the code that runs; for anything else, or a checkout
    that declares none, the version pip recorded.
    """
    try:
        dist = distribution(name)
    except PackageNotFoundError:
        return None
    source = editable_source(dist)
    if source is not None:
        declared = _declared_version(source / "pyproject.toml", name)
        if declared:
            return declared
    return dist.version


def editable_source(dist) -> Path | None:
    """The directory an editable install of DIST points at, or None.

    pip records it in the distribution's direct_url.json (PEP 610) as a
    ``file://`` URL with ``dir_info.editable`` set.
    """
    try:
        raw = dist.read_text("direct_url.json")
    except (OSError, UnicodeDecodeError):
        return None
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    dir_info = record.get("dir_info")
    if not (isinstance(dir_info, dict) and dir_info.get("editable")):
        return None
    url = urlparse(str(record.get("url") or ""))
    if url.scheme != "file" or not url.path:
        return None
    return Path(unquote(url.path))


def _declared_version(pyproject: Path, name: str) -> str | None:
    """``[project].version`` of PYPROJECT when it is the project NAME."""
    try:
        project = tomllib.loads(pyproject.read_text()).get("project", {})
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(project, dict) or not project.get("version"):
        return None
    if canonicalize_name(str(project.get("name") or "")) != canonicalize_name(name):
        return None
    return str(project["version"])
