"""Whether the images a product runs are the same bytes on every pull.

A tag is a name the publisher can move: ``latest`` moves on every release,
``11.4`` on every patch, and even ``11.4.13`` can be pushed again. Only a
digest (``@sha256:...``) names fixed bytes, so two builds of one commit, a
month apart, start from the same image only when every reference has one.
"""

from __future__ import annotations

import os

DIGEST = "@sha256:"


def float_reason(ref: str) -> str | None:
    """Why *ref* can pull other bytes tomorrow, or None when it cannot.

    References Compose still has to interpolate (``${SPLENT_IMAGE:-...}``)
    and ``scratch`` are not checked: the first is decided where the variable
    is set, the second is no image at all.
    """
    ref = (ref or "").strip()
    if not ref or "${" in ref or ref == "scratch" or DIGEST in ref:
        return None
    name = ref.rsplit("/", 1)[-1]
    tag = name.split(":", 1)[1] if ":" in name else ""
    if not tag:
        return "no tag, so whatever latest is"
    if tag == "latest":
        return "latest"
    return f"tag {tag} without a digest"


def dockerfile_images(text: str) -> list[str]:
    """The images a Dockerfile pulls, in order: its ``FROM`` bases and the
    images ``COPY --from=`` takes files from. Earlier stages are left out."""
    stages: set[str] = set()
    images: list[str] = []
    for line in text.splitlines():
        words = line.strip().split()
        if not words:
            continue
        instruction = words[0].upper()
        if instruction == "FROM":
            args = [w for w in words[1:] if not w.startswith("--")]
            if not args:
                continue
            if args[0].lower() not in stages:
                images.append(args[0])
            if len(args) >= 3 and args[1].upper() == "AS":
                stages.add(args[2].lower())
        elif instruction == "COPY":
            for word in words[1:]:
                if not word.startswith("--from="):
                    continue
                source = word.split("=", 1)[1]
                if source.lower() not in stages and not source.isdigit():
                    images.append(source)
    return images


def _dockerfile_of(compose_dir: str, build) -> str:
    if isinstance(build, dict):
        context = build.get("context", ".")
        dockerfile = build.get("dockerfile", "Dockerfile")
    else:
        context, dockerfile = str(build), "Dockerfile"
    return os.path.join(compose_dir, context, dockerfile)


def compose_findings(raw: dict, compose_dir: str) -> list[str]:
    """What in a compose file, as written, can run other bytes tomorrow.

    *raw* is the file before Compose interpolates it. A service that builds
    its image is judged by its Dockerfile, and by whether Compose could pull
    the name it tags the build with instead of building it.
    """
    findings: list[str] = []
    services = raw.get("services") or {}
    if not isinstance(services, dict):
        return findings
    for name, service in services.items():
        if not isinstance(service, dict):
            continue
        build = service.get("build")
        image = str(service.get("image") or "")
        if build:
            if image and service.get("pull_policy") != "build":
                findings.append(
                    f"{name}: builds {image} here but Compose may pull that name "
                    "from a registry first (add pull_policy: build)"
                )
            path = _dockerfile_of(compose_dir, build)
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError:
                continue
            for ref in dockerfile_images(text):
                reason = float_reason(ref)
                if reason:
                    findings.append(
                        f"{name}: {os.path.basename(path)} pulls {ref} ({reason})"
                    )
        elif image:
            reason = float_reason(image)
            if reason:
                findings.append(f"{name}: {image} ({reason})")
    return findings


def load_compose(path: str) -> dict | None:
    """A compose file as written, before Compose interpolates anything, or
    None when it cannot be read as a mapping."""
    import yaml

    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def compose_file_for(docker_dir: str, env: str = "prod") -> str | None:
    """The compose file a build for *env* reads from *docker_dir*, as
    product:build chooses it: ``docker-compose.<env>.yml``, else
    ``docker-compose.yml``. None when there is neither."""
    for name in (f"docker-compose.{env}.yml", "docker-compose.yml"):
        path = os.path.join(docker_dir, name)
        if os.path.isfile(path):
            return path
    return None


def _image_name(ref: str) -> str:
    """The repository of an image reference, without registry, tag or digest."""
    name = ref.split("@", 1)[0].rsplit("/", 1)[-1]
    return name.split(":", 1)[0]


def file_findings(path: str, *, own_image: str | None = None) -> list[str]:
    """compose_findings of the compose file at *path*.

    *own_image* names the product's own web image, which the deploy bundle
    replaces with ``${SPLENT_IMAGE:-...}``, so its tag is not a finding.
    """
    raw = load_compose(path)
    if not raw:
        return []
    if own_image:
        services = raw.get("services") or {}
        if isinstance(services, dict):
            raw = dict(raw)
            raw["services"] = {
                name: service
                for name, service in services.items()
                if not (
                    isinstance(service, dict)
                    and not service.get("build")
                    and _image_name(str(service.get("image") or "")) == own_image
                )
            }
    return compose_findings(raw, os.path.dirname(path))


def feature_findings(feature_root: str) -> list[str]:
    """What, in every compose file of a feature's docker/, can run other
    bytes tomorrow, each finding led by the file it is in."""
    import glob

    findings: list[str] = []
    docker_dir = os.path.join(feature_root, "docker")
    for path in sorted(glob.glob(os.path.join(docker_dir, "docker-compose*.y*ml"))):
        name = os.path.basename(path)
        findings.extend(f"{name}: {finding}" for finding in file_findings(path))
    return findings


class ProductImages:
    """The floating images of a product: ``findings`` as (owner, finding),
    the owner being the product or ``feature@version``, and ``unchecked``,
    the features with no local copy to read."""

    def __init__(self) -> None:
        self.findings: list[tuple[str, str]] = []
        self.unchecked: list[str] = []

    @property
    def owners(self) -> list[str]:
        seen: list[str] = []
        for owner, _ in self.findings:
            if owner not in seen:
                seen.append(owner)
        return seen


def product_findings(
    workspace: str, product_dir: str, entries: list[str], env: str = "prod"
) -> ProductImages:
    """The images a build of the product for *env* would run that can be
    other bytes tomorrow: the product's own compose file and each declared
    feature's, chosen as product:build chooses them, at the copy the product
    runs (the pinned release, or the working copy of an editable feature)."""
    from splent_cli.utils.refinement_facts import product_source

    result = ProductImages()
    product = os.path.basename(os.path.normpath(product_dir))
    own = compose_file_for(os.path.join(product_dir, "docker"), env)
    if own:
        result.findings.extend(
            (product, finding) for finding in file_findings(own, own_image=product)
        )
    for entry in entries:
        source = product_source(workspace, product_dir, entry)
        label = f"{source.name}@{source.version}" if source.version else source.name
        if source.root is None:
            result.unchecked.append(label)
            continue
        path = compose_file_for(os.path.join(str(source.root), "docker"), env)
        if path:
            result.findings.extend((label, f) for f in file_findings(path))
    return result
