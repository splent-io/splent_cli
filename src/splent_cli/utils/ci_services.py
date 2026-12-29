"""The servers a product's features need while its CI runs their tests.

The test job of splent-validate.yml stands in for the product's web
container, with a MariaDB service for the test database. A feature that
brings a container of its own (redis, elasticsearch) declares it in its
docker compose file, and the code that uses it reaches it by the compose
service's name, through a URL in the feature's ``docker/.env.example``
(``REDIS_URL=redis://splent_feature_redis:6379``), which product:env copies
into the product's .env. Without that server the job is red.

For every feature the job loads (the base list plus ``features_dev``, the
selection ``SPLENT_ENV=dev`` reads) the development compose file is read,
and each of its services is

- **provided** when its image is one the CLI knows how to run as a CI
  service (:data:`KNOWN_IMAGES`). The service keeps the compose service's
  name and image (from Docker Hub when the image is published there too,
  :data:`DOCKER_HUB_IMAGES`), and the variables of the feature's
  ``.env.example`` that name it go into the job's environment, so the code
  finds it where it does in development;
- **left out** when no test reaches it (:data:`NOT_NEEDED_IN_TESTS`), a
  reverse proxy or a database UI;
- **missing** otherwise. A missing service leaves the test job out of the
  workflow, with a comment that says why, so a product's CI is never red by
  default for want of a server. ``tests = true`` under ``[tool.splent.ci]``
  puts the job back, and ``[tool.splent.ci.services.<service>]`` (``image``,
  and optionally ``env`` and ``options``) provides the service. Declared
  over a provided service, the image replaces the feature's and ``env``
  goes over the rest, which stays.

A setting two features declare with different values also goes into the
job's environment, with the value the product's .env would have.

A feature that is not in the workspace (a fresh clone before
product:resolve) runs servers nobody can read yet. When that is the only
gap, :func:`ci_test_context` says so in ``ci_unresolved`` and nothing may
write the workflow: it would be one without tests, for want of a resolve.
product:resolve fetches a pinned feature but only links an editable one,
which has to be cloned at the workspace root, so ``ci_unresolved_editable``
names those and :func:`fetch_commands` says what brings each one in.
"""

from __future__ import annotations

import json
import os
import re
import textwrap
from dataclasses import dataclass, field

#: A CI service id, and the host name the job reaches it by.
_SERVICE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
#: The test job's own services, which nothing else may be named.
RESERVED_SERVICES = frozenset({"db"})
#: A key of the job's or a service's environment.
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


@dataclass(frozen=True)
class ServiceKind:
    """How to run one kind of server as a CI service."""

    #: The container's environment, under whatever the compose file sets.
    env: dict[str, str] = field(default_factory=dict)
    #: docker create options, the health check the job waits for.
    options: str = ""
    #: The job's environment for the server, which what the feature's
    #: .env.example sets for the same keys overrides. ``{host}`` is the
    #: service's name.
    job_env: dict[str, str] = field(default_factory=dict)


#: Servers the test job can run, by the last part of the image name.
KNOWN_IMAGES: dict[str, ServiceKind] = {
    "redis": ServiceKind(
        options='--health-cmd "redis-cli ping" --health-interval 5s '
        "--health-timeout 5s --health-retries 30",
        job_env={"REDIS_URL": "redis://{host}:6379"},
    ),
    "elasticsearch": ServiceKind(
        env={
            "discovery.type": "single-node",
            "xpack.security.enabled": "false",
            "ES_JAVA_OPTS": "-Xms256m -Xmx512m",
        },
        options='--health-cmd "curl -fs http://localhost:9200/_cluster/health" '
        "--health-interval 10s --health-timeout 5s --health-retries 30",
        job_env={"ELASTICSEARCH_URL": "http://{host}:9200"},
    ),
    # splent_feature_mail sends through MAIL_HOST and MAIL_PORT, without
    # TLS unless MAIL_USE_TLS says so, and defaults to localhost, where the
    # job has no SMTP server.
    "mailhog": ServiceKind(
        job_env={"MAIL_HOST": "{host}", "MAIL_PORT": "1025", "MAIL_USE_TLS": "false"},
    ),
}

#: Registries a forge runner may not reach, by image repository, and the
#: Docker Hub repository that publishes the same image under the same tags.
#: splent-io's runner pulls from Docker Hub alone: the test job of a product
#: with elasticsearch could not start ("No such image:
#: docker.elastic.co/elasticsearch/elasticsearch:8.18.4"). Elastic publishes
#: each release to Docker Hub's official elasticsearch image too.
DOCKER_HUB_IMAGES: dict[str, str] = {
    "docker.elastic.co/elasticsearch/elasticsearch": "elasticsearch",
}

#: Servers no test reaches, by the last part of the image name, and why.
NOT_NEEDED_IN_TESTS: dict[str, str] = {
    "nginx": "a reverse proxy in front of the web container, which the job "
    "does not start",
    "phpmyadmin": "a database UI",
}


@dataclass(frozen=True)
class CIService:
    name: str
    image: str
    env: dict[str, str]
    options: str
    #: The feature whose compose file runs it, "" for one only the product
    #: declares.
    feature: str


@dataclass(frozen=True)
class MissingService:
    feature: str
    #: "" when the feature's compose file is not there to read.
    service: str
    image: str
    why: str
    #: The feature is not in the workspace.
    absent: bool = False
    #: For an absent editable feature, which product:resolve does not
    #: fetch, the namespace/name feature:install --editable clones.
    clone: str = ""


@dataclass
class CIPlan:
    services: list[CIService] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    missing: list[MissingService] = field(default_factory=list)


def image_kind(image: str) -> str:
    """``redis`` for ``redis:7.4``, ``elasticsearch`` for
    ``docker.elastic.co/elasticsearch/elasticsearch:8.18.4``."""
    last = image.split("@", 1)[0].rsplit("/", 1)[-1]
    return last.split(":", 1)[0].lower()


def on_docker_hub(image: str) -> str:
    """*image* as the test job pulls it: from Docker Hub when
    :data:`DOCKER_HUB_IMAGES` names the same image there
    (``elasticsearch:8.18.4``), else as the feature's compose file has it.

    A digest names bytes in the registry it came from, and Docker Hub's copy
    has another, so the job pulls Docker Hub's image by its tag alone."""
    repository, sep, tag = image.partition(":")
    hub = DOCKER_HUB_IMAGES.get(repository.lower())
    if not hub:
        return image
    return f"{hub}{sep}{tag.split('@', 1)[0]}"


def _ci_settings(data: dict) -> dict:
    ci = data.get("tool", {}).get("splent", {}).get("ci", {})
    return ci if isinstance(ci, dict) else {}


def _declared_services(data: dict) -> dict[str, CIService]:
    """``[tool.splent.ci.services.<name>]``: what the product provides
    itself. An entry without an image, or with a name that is not a service
    id, is ignored."""
    declared = _ci_settings(data).get("services", {})
    found: dict[str, CIService] = {}
    if not isinstance(declared, dict):
        return found
    for name, spec in declared.items():
        if not (isinstance(spec, dict) and _SERVICE_ID.match(str(name))):
            continue
        if str(name) in RESERVED_SERVICES:
            continue
        image = spec.get("image")
        if not isinstance(image, str) or not image.strip():
            continue
        env = spec.get("env", {})
        found[str(name)] = CIService(
            name=str(name),
            image=image.strip(),
            env={
                str(k): str(v)
                for k, v in (env.items() if isinstance(env, dict) else [])
                if _ENV_KEY.match(str(k))
            },
            options=" ".join(str(spec.get("options") or "").split()),
            feature="",
        )
    return found


def _compose_services(feature_dir: str) -> dict | None:
    """The services of a feature's development compose file, {} when it
    runs none in development, None when the file cannot be read."""
    import yaml

    from splent_cli.services import compose

    path = compose.resolve_file(feature_dir, "dev")
    if path is None:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    services = data.get("services") if isinstance(data, dict) else None
    if services is None:
        return {}
    return services if isinstance(services, dict) else None


def _literal_environment(spec: dict) -> dict[str, str]:
    """The compose service's environment, without what it interpolates."""
    raw = spec.get("environment") or {}
    pairs = []
    if isinstance(raw, dict):
        pairs = [(str(k), "" if v is None else str(v)) for k, v in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            key, sep, value = str(item).partition("=")
            if sep:
                pairs.append((key.strip(), value))
    return {k: v for k, v in pairs if _ENV_KEY.match(k) and "${" not in v}


def _env_example(feature_dir: str) -> list[tuple[str, str]]:
    from splent_cli.utils.io_utils import parse_env_line

    path = os.path.join(feature_dir, "docker", ".env.example")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    return [pair for line in lines if (pair := parse_env_line(line))]


def _names_host(value: str, host: str) -> bool:
    return re.search(rf"(?<![\w.-]){re.escape(host)}(?![\w.-])", value) is not None


def _absent(entry: str, feature: str) -> MissingService:
    """A feature the workspace does not hold. A pinned one is what
    product:resolve fetches. An editable one it only links from the
    workspace root, so it has to be cloned there."""
    base = entry.strip().split("@", 1)[0].split("features/")[-1]
    if "@" in entry.rsplit("/", 1)[-1]:
        return MissingService(
            feature,
            "",
            "",
            "is not in the workspace, so the services it runs are not known "
            "(splent product:resolve fetches it)",
            absent=True,
        )
    clone = base if "/" in base else f"splent-io/{base}"
    return MissingService(
        feature,
        "",
        "",
        "is an editable feature that is not at the workspace root, so the "
        "services it runs are not known (splent feature:install "
        f"{clone} --editable clones it there)",
        absent=True,
        clone=clone,
    )


def _add_services(
    plan: CIPlan,
    feature: str,
    feature_dir: str,
    declared: dict[str, CIService],
    seen: set[str],
    product_name: str,
) -> None:
    """Add to PLAN the servers the feature at FEATURE_DIR runs in development."""
    services = _compose_services(feature_dir)
    if services is None:
        plan.missing.append(
            MissingService(
                feature, "", "", "has a docker compose file that cannot be read"
            )
        )
        return
    env_example = _env_example(feature_dir)
    for name, spec in services.items():
        name = str(name)
        spec = spec if isinstance(spec, dict) else {}
        image = str(spec.get("image") or "")
        kind_name = image_kind(image) if image else ""
        if name in seen:
            continue
        if name in declared and kind_name in KNOWN_IMAGES:
            # Another image for a server the CLI runs: what the product
            # declares goes over what the feature and the CLI set.
            kind = KNOWN_IMAGES[kind_name]
            own = declared[name]
            service = CIService(
                name=name,
                image=own.image,
                env={**kind.env, **_literal_environment(spec), **own.env},
                options=own.options or kind.options,
                feature=feature,
            )
        elif name in declared:
            service = declared[name]
        elif kind_name in NOT_NEEDED_IN_TESTS:
            continue
        elif (
            kind_name in KNOWN_IMAGES
            and "${" not in image
            and _SERVICE_ID.match(name)
            and name not in RESERVED_SERVICES
        ):
            kind = KNOWN_IMAGES[kind_name]
            service = CIService(
                name=name,
                image=on_docker_hub(image),
                env={**kind.env, **_literal_environment(spec)},
                options=kind.options,
                feature=feature,
            )
        else:
            plan.missing.append(
                MissingService(
                    feature,
                    name,
                    image,
                    "a service the CI does not know how to run",
                )
            )
            continue
        seen.add(name)
        plan.services.append(service)
        named = {
            key: value.replace("__PRODUCT__", product_name)
            for key, value in env_example
            if _names_host(value, name)
        }
        defaults = KNOWN_IMAGES[kind_name].job_env if kind_name in KNOWN_IMAGES else {}
        for key, value in {
            **{k: v.format(host=name) for k, v in defaults.items()},
            **named,
        }.items():
            plan.env.setdefault(key, value)


def plan_ci_services(workspace, product_name: str, data: dict) -> CIPlan:
    """What the test job needs to run the tests of ``product_name``'s
    features, from its parsed ``pyproject.toml``."""
    from splent_cli.services import compose
    from splent_cli.utils.feature_utils import read_features_from_data

    plan = CIPlan()
    declared = _declared_services(data)
    seen: set[str] = set()

    for entry in read_features_from_data(data, "dev"):
        ref = compose.normalize_feature_ref(entry)
        feature = ref.split("/", 1)[-1].split("@", 1)[0]
        feature_dir = compose.feature_dir(str(workspace), ref) if workspace else ""
        if not feature_dir or not os.path.isdir(feature_dir):
            plan.missing.append(_absent(entry, feature))
            continue
        _add_services(plan, feature, feature_dir, declared, seen, product_name)

    for name, service in declared.items():
        if name not in seen:
            seen.add(name)
            plan.services.append(service)
    if workspace:
        for key, value in _contested_settings(workspace, product_name, data).items():
            plan.env.setdefault(key, value)
    return plan


def _contested_settings(workspace, product_name: str, data: dict) -> dict[str, str]:
    """The keys two features declare with different values, with the one that
    wins in the product's .env. A feature starts on its own default without
    one, so the tests would run it as no deployment does. The keys the
    product decides are left out: the framework reads those itself."""
    from splent_cli.commands.product.product_build import collect_feature_defaults
    from splent_cli.utils.feature_utils import read_features_from_data

    defaults = collect_feature_defaults(
        str(workspace), read_features_from_data(data, "dev"), product_name, lambda _: ""
    )
    decided = data.get("tool", {}).get("splent", {}).get("config") or {}
    return {k: defaults.values[k] for k in sorted(defaults.contested - set(decided))}


#: A value YAML may read as it is written, before checking that it does.
_PLAIN = re.compile(r"^[A-Za-z0-9_/][A-Za-z0-9._/:@+=-]*$")


def _quoted(value: str) -> str:
    """``value`` as a YAML scalar: as written when YAML reads it back as
    that same string (``redis:7.4``), else double-quoted, which a JSON
    string is (``"false"``, ``"-Xms256m -Xmx512m"``)."""
    import yaml

    text = str(value)
    if _PLAIN.match(text):
        try:
            if yaml.safe_load(text) == text:
                return text
        except yaml.YAMLError:
            pass
    return json.dumps(text)


def _comment(text: str) -> list[str]:
    return textwrap.wrap(text, 72)


def _missing_label(missing: MissingService) -> str:
    if not missing.service:
        return f"{missing.feature} {missing.why}"
    image = f" (image {missing.image})" if missing.image else ""
    return f"{missing.feature} runs {missing.service}{image}, {missing.why}"


def _opt_in_advice(missing: list[MissingService]) -> list[str]:
    """How to run the tests anyway, as sentences: the switch, then one for
    each service the product can provide itself."""
    named = list({m.service: m for m in missing if m.service}.values())
    advice = ["To run the tests anyway, set tests = true under [tool.splent.ci]."]
    for m in named:
        image = f'image = "{m.image}"' if m.image else "its image"
        advice.append(
            f"If they need {m.service}, add [tool.splent.ci.services.{m.service}] "
            f"with {image}."
        )
    return advice


def unresolved_label(features: list[str]) -> str:
    """``splent_feature_a, splent_feature_b and 5 more``."""
    shown = features[:2] if len(features) > 3 else features
    rest = len(features) - len(shown)
    if rest:
        return f"{', '.join(shown)} and {rest} more"
    if len(shown) > 1:
        return f"{', '.join(shown[:-1])} and {shown[-1]}"
    return shown[0] if shown else ""


def joined(items: list[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    if len(items) > 1:
        return f"{', '.join(items[:-1])} and {items[-1]}"
    return items[0] if items else ""


def resolve_hint() -> str:
    """The command that fetches the features the test job loads (the base
    list plus features_dev)."""
    from splent_cli.services import context

    return (
        "splent product:resolve"
        if context.resolve_env() == "dev"
        else "splent product:resolve --dev"
    )


def fetch_commands(unresolved: list[str], editable: list[str]) -> list[str]:
    """The commands that bring the features ``ci_unresolved`` names into
    the workspace. product:resolve fetches the pinned ones. An editable
    one, named in ``ci_unresolved_editable``, it only links from the
    workspace root, where feature:install --editable clones it."""
    cloned = {ref.rsplit("/", 1)[-1] for ref in editable}
    commands = []
    if any(name not in cloned for name in unresolved):
        commands.append(resolve_hint())
    commands += [f"splent feature:install {ref} --editable" for ref in editable]
    return commands


#: The last splent_cli whose product:test ran the features' tests alone.
#: The test job installs the CLI [tool.splent.runtime] pins, so a product
#: that keeps tests of its own and pins this one, or an older one, has a
#: green job that never ran them.
LAST_CLI_WITHOUT_OWN_TESTS = "1.36.0"


def _own_tests_left_out(workspace, product_name: str, data: dict) -> list[str]:
    """What to say when the CLI the test job installs skips the product's
    own tests: they are there, and the pinned splent_cli does not run them.

    Said only for an exact pin. Without one the job installs the latest
    release, and a range is left to whoever wrote it.
    """
    if not workspace:
        return []
    from packaging.version import InvalidVersion, Version

    from splent_cli.commands.product.product_test import OWN_TESTS_DIR, own_test_files

    if not own_test_files(os.path.join(str(workspace), product_name)):
        return []
    splent = data.get("tool", {}).get("splent", {})
    runtime = splent.get("runtime") if isinstance(splent, dict) else None
    spec = str(runtime.get("splent_cli") or "") if isinstance(runtime, dict) else ""
    try:
        pinned = Version(spec.strip().removeprefix("=="))
    except InvalidVersion:
        return []
    if pinned > Version(LAST_CLI_WITHOUT_OWN_TESTS):
        return []
    return [
        f"The test job installs splent_cli {pinned}, which [tool.splent.runtime] "
        f"pins, and its product:test runs only the features' tests, so the "
        f"product's own under {OWN_TESTS_DIR}/ never run there. Pin a splent_cli "
        f"later than {LAST_CLI_WITHOUT_OWN_TESTS}; product:build pins the one it runs."
    ]


def _rendered(services: list[CIService]) -> list[dict]:
    return [
        {
            "name": s.name,
            "image": _quoted(s.image),
            "env": [(k, _quoted(v)) for k, v in s.env.items()],
            # Lines of a folded block, which YAML joins with spaces.
            "options": textwrap.wrap(
                s.options, 66, break_long_words=False, break_on_hyphens=False
            ),
        }
        for s in services
    ]


def feature_test_context(feature_dir: str, feature: str, data: dict) -> dict:
    """What the CI of a feature runs beside its tests: its own servers, and
    those ``[tool.splent.ci.services]`` of its pyproject.toml declares.

    The tests run without a server the CI does not know, and it is said."""
    declared = _declared_services(data)
    plan = CIPlan()
    seen: set[str] = set()
    _add_services(plan, feature, feature_dir, declared, seen, feature)
    plan.services += [s for name, s in declared.items() if name not in seen]
    labels = [_missing_label(m) for m in plan.missing]
    said = [
        f"The tests run without a server the CI cannot provide. {label}. "
        "[tool.splent.ci.services.<name>] in pyproject.toml can declare it."
        for label in labels
    ]
    return {
        "ci_services": _rendered(plan.services),
        "ci_notes": [line for text in said for line in _comment(text)],
        "ci_messages": said,
    }


def ci_test_context(workspace, product_name: str, data: dict) -> dict:
    """The template variables of the test job, and the lines
    product:sync-template prints about it.

    ``ci_tests`` says whether the job is rendered, ``ci_services`` and
    ``ci_env`` are its extra services and environment, ``ci_notes`` the
    comment above it (or in its place) and ``ci_messages`` what the command
    tells the developer.

    ``ci_unresolved`` names the features that are not in the workspace
    when they are all that is missing. The workflow cannot be computed
    then, and no command writes it: the job would be left out until a
    resolve, and nobody would notice. ``ci_unresolved_editable`` holds the
    namespace/name of the editable ones among them, see
    :func:`fetch_commands`.
    """
    empty = {
        "ci_tests": False,
        "ci_services": [],
        "ci_env": [],
        "ci_notes": [],
        "ci_messages": [],
        "ci_unresolved": [],
        "ci_unresolved_editable": [],
    }
    tests = _ci_settings(data).get("tests")
    if tests is False:
        return empty
    plan = plan_ci_services(workspace, product_name, data)
    if plan.missing and all(m.absent for m in plan.missing):
        return {
            **empty,
            "ci_unresolved": [m.feature for m in plan.missing],
            "ci_unresolved_editable": [m.clone for m in plan.missing if m.clone],
        }
    run = tests is True or not plan.missing
    labels = [_missing_label(m) for m in plan.missing]
    notes: list[str] = []
    messages: list[str] = []
    if plan.missing and not run:
        reason = "; ".join(labels)
        advice = _opt_in_advice(plan.missing)
        notes = _comment(
            f"The test job is left out. {reason}, so the tests would fail "
            f"here. {advice[0]}"
        )
        for sentence in advice[1:]:
            notes += _comment(sentence)
        notes += _comment(f"Then run splent product:sync-template {product_name} --ci.")
        messages = [
            f"The test job is left out of splent-validate.yml. {label}."
            for label in labels
        ] + advice
    elif plan.missing:
        notes = _comment(
            "tests = true under [tool.splent.ci] runs the tests without what "
            f"this job cannot provide. {'; '.join(labels)}."
        )
        messages = [
            f"The test job runs without a service it cannot provide. {label}."
            for label in labels
        ]
    if run:
        messages += _own_tests_left_out(workspace, product_name, data)
    return {
        "ci_tests": run,
        "ci_services": _rendered(plan.services),
        "ci_env": [(k, _quoted(v)) for k, v in plan.env.items() if _ENV_KEY.match(k)],
        "ci_notes": notes,
        "ci_messages": messages,
        "ci_unresolved": [],
        "ci_unresolved_editable": [],
    }
