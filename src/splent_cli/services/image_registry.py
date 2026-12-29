"""Where a product release publishes its image, and under which names.

A product image goes to one or more container registries. The registries a
product lists are required: the release gate checks each before anything is
published and refuses when one is not ready. Mirrors are best effort: a
mirror without credentials, or one that refuses the push, is reported and
left out, and the release goes on.

    [tool.splent.release]
    registries = ["forge"]       # the default
    mirrors = ["dockerhub"]

Every registry gets the version tag and the ``stable`` channel tag. The
channel moves only when a release publishes, which is what a production host
following ``<image>:stable`` (a feature that redeploys from the registry)
relies on: nothing reaches production that nobody released. Docker Hub also gets ``latest``, the
tag it has always had.
"""

from __future__ import annotations

import dataclasses
import os
import tomllib

from splent_cli.services import remote
from splent_cli.utils import project_toml

FORGE = "forge"
DOCKERHUB = "dockerhub"
KNOWN = (FORGE, DOCKERHUB)
DEFAULT_REGISTRIES: tuple[str, ...] = (FORGE,)
CHANNEL_TAG = "stable"


class RegistryDeclarationError(ValueError):
    """``registries`` or ``mirrors`` in ``[tool.splent.release]`` is unusable."""


def _names(section: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if key not in section:
        return default
    raw = section[key]
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise RegistryDeclarationError(
            f'[tool.splent.release] {key} must be a list of names, for example {key} = ["{FORGE}"]'
        )
    names = tuple(dict.fromkeys(x.strip().lower() for x in raw if x.strip()))
    unknown = sorted(set(names) - set(KNOWN))
    if unknown:
        raise RegistryDeclarationError(
            f"[tool.splent.release] {key} names an unknown registry: "
            + ", ".join(unknown)
            + ". Known registries are "
            + ", ".join(KNOWN)
            + "."
        )
    return names


def declared_registries(pyproject_path: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(registries, mirrors)`` from the product's ``[tool.splent.release]``."""
    try:
        with open(pyproject_path, "rb") as f:
            data = project_toml.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return DEFAULT_REGISTRIES, ()
    section = data.get("tool", {}).get("splent", {}).get("release")
    if not isinstance(section, dict):
        return DEFAULT_REGISTRIES, ()
    registries = _names(section, "registries", DEFAULT_REGISTRIES)
    if not registries:
        raise RegistryDeclarationError(
            "[tool.splent.release] registries is empty, so the image would be "
            "published nowhere. Remove the key to publish to the forge, or "
            "release with --no-docker."
        )
    mirrors = tuple(m for m in _names(section, "mirrors", ()) if m not in registries)
    return registries, mirrors


@dataclasses.dataclass(frozen=True)
class ImageTarget:
    """One registry a release pushes the product image to."""

    registry: str
    repository: str
    tags: tuple[str, ...]
    mirror: bool = False

    @property
    def refs(self) -> list[str]:
        return [f"{self.repository}:{tag}" for tag in self.tags]

    @property
    def host(self) -> str | None:
        """The registry host, or None for Docker Hub (docker's default)."""
        if self.registry == DOCKERHUB:
            return None
        return self.repository.split("/", 1)[0]

    @property
    def path(self) -> str:
        """The repository without the host, as the registry API names it."""
        if self.registry == DOCKERHUB:
            return self.repository
        return self.repository.split("/", 1)[1]

    @property
    def label(self) -> str:
        return "Docker Hub" if self.registry == DOCKERHUB else self.host or "registry"

    def credentials(self) -> tuple[str | None, str | None]:
        if self.registry == DOCKERHUB:
            return os.getenv("DOCKERHUB_USERNAME") or None, os.getenv(
                "DOCKERHUB_PASSWORD"
            ) or None
        return forge_registry_user(), remote.account().token

    def credential_names(self) -> tuple[str, str]:
        if self.registry == DOCKERHUB:
            return "DOCKERHUB_USERNAME", "DOCKERHUB_PASSWORD"
        acct = remote.account()
        return acct.user_var, acct.token_var


def forge_registry_user() -> str | None:
    """The forge account the registry login uses.

    The configured username when there is one, otherwise the account the
    forge token belongs to, asked of the forge itself.
    """
    acct = remote.account()
    if acct.user:
        return acct.user
    if not acct.token:
        return None
    try:
        me = acct.whoami() or {}
    except Exception:  # noqa: BLE001 - an unknown user is reported by the gate
        return None
    return me.get("login") or me.get("username") or None


def image_targets(
    product: str,
    version: str,
    org: str,
    registries: tuple[str, ...] = DEFAULT_REGISTRIES,
    mirrors: tuple[str, ...] = (),
) -> list[ImageTarget]:
    """The registries, required ones first, with the names each gets."""
    normalized = version.lstrip("v")
    targets = []
    for name, mirror in [
        *((r, False) for r in registries),
        *((m, True) for m in mirrors),
    ]:
        if name == FORGE:
            repository = f"{remote.account().registry_host}/{org.lower()}/{product}"
            tags = (normalized, CHANNEL_TAG)
        else:
            user = os.getenv("DOCKERHUB_USERNAME") or "<DOCKERHUB_USERNAME>"
            repository = f"{user}/{product}"
            tags = (normalized, CHANNEL_TAG, "latest")
        targets.append(ImageTarget(name, repository, tags, mirror))
    return targets


def channel_image(product: str, org: str) -> str:
    """The image a production host follows to run every release of ``product``."""
    return f"{remote.account().registry_host}/{org.lower()}/{product}:{CHANNEL_TAG}"
