"""Whether what PyPI serves under a feature's name is that feature.

PyPI has one package per name, and a fork keeps the name of the original:
``my-team/splent_feature_x`` and ``splent-io/splent_feature_x`` are both
``splent_feature_x`` there, and what PyPI serves is the original's. Installing
by name gave the product the code it had replaced, with nothing said, whenever
the fork's version was one the original had released too.

The package says whose it is: an organization's own code is under its
namespace (``acme/splent_feature_x``), and a fork's is under the original's.
A fork that publishes to PyPI does it under a name of its own, which the
product records in ``[tool.splent.distributions]``.
"""

import io
import sys
import tarfile
import tempfile
import zipfile
from functools import lru_cache
from pathlib import Path

from splent_cli.utils.feature_utils import feature_distribution, normalize_namespace

#: The organization whose features are on PyPI under their own names.
PLATFORM = "splent_io"


def in_doubt(org: str, name: str, data: dict) -> bool:
    """Whether PyPI's package has to be looked at before it is taken for
    *org*'s feature. Not SPLENT's own, nor one with a PyPI name recorded."""
    return (
        normalize_namespace(org or PLATFORM) != PLATFORM
        and feature_distribution(data, name) == name
    )


def holds(archive: bytes, org: str, name: str) -> bool:
    """Whether a wheel or an sdist has the package *name* under *org*."""
    try:
        if zipfile.is_zipfile(io.BytesIO(archive)):
            with zipfile.ZipFile(io.BytesIO(archive)) as wheel:
                members = wheel.namelist()
        else:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as sdist:
                members = sdist.getnames()
    except (tarfile.TarError, zipfile.BadZipFile, OSError):
        return False
    wanted = f"/{normalize_namespace(org)}/{name}/"
    return any(wanted in f"/{member}/" for member in members)


@lru_cache(maxsize=None)
def pypi_serves(org: str, name: str, version: str) -> bool | None:
    """Whether PyPI serves *version* of *org*'s *name*: False when it has
    none or another organization's, None when it could not be read."""
    from splent_cli.utils import upgrade_plan

    try:
        url = upgrade_plan.pypi_file_url(name, version.removeprefix("v"))
        return bool(url) and holds(upgrade_plan.download(url), org, name)
    except upgrade_plan.LookupFailed:
        return None


def releases_of(feature, data: dict) -> list[str] | None:
    """The versions PyPI serves of a declared *feature* (an
    ``upgrade_plan.DeclaredFeature``), None when what it has is another
    organization's: a fork moves to its own tags, never to the original's
    releases. Raises ``LookupFailed`` when PyPI could not be read."""
    from splent_cli.utils import upgrade_plan

    versions = upgrade_plan.pypi_releases(feature.dist)
    newest = upgrade_plan.newest_final(versions)
    if not newest or not in_doubt(feature.ns_fs, feature.name, data):
        return versions
    ours = pypi_serves(feature.ns_fs, feature.name, newest)
    if ours is None:
        raise upgrade_plan.LookupFailed(
            f"PyPI could not be read for {feature.dist}",
            reason="its package could not be downloaded",
        )
    return versions if ours else None


def index_serves(org: str, name: str, version: str) -> bool:
    """The same of the index pip is configured with, asked through pip."""
    from splent_cli.utils.proc import run

    with tempfile.TemporaryDirectory(prefix="splent-pypi-") as tmp:
        run(
            [
                *(sys.executable, "-m", "pip", "download", "--quiet"),
                *("--no-deps", "--no-cache-dir", "--dest", tmp),
                f"{name}=={version.removeprefix('v')}",
            ],
            check=False,
            capture=True,
        )
        return any(holds(path.read_bytes(), org, name) for path in Path(tmp).iterdir())
