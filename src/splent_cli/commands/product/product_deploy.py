import os
import re
import subprocess
from dataclasses import dataclass, field

import click

from splent_cli.utils.io_utils import atomic_write, env_line
import yaml
from splent_cli.services import compose, context, deploy_bundle
from splent_cli.commands.product.product_build import (
    _DATABASE_NAMES,
    OPTIONAL_DEPLOY_KEYS,
    WEB_HEALTH_PROBE,
    host_deploy_dir_env,
    is_user_tunable_marker,
    load_env_file_with_markers,
    render_deploy_env,
)
from splent_cli.utils.proc import require_docker
from splent_cli.services import web_container
from splent_cli.utils.refs import bare_name, short_name


# Suffixes that mark a value nobody has to choose: a random string is the
# right answer. TURNSTILE_SITE_KEY and friends end in _KEY too, but they are
# issued by a third party, so only the generic secret words qualify.
_GENERATED_SUFFIXES = ("_PASSWORD", "_SECRET", "_ROOT_PASSWORD")
_DATABASE_DEFAULTS = _DATABASE_NAMES


def suggest_value(key: str, product: str) -> str | None:
    """A default for a ``<SET>`` variable, or None when only the operator
    knows the answer."""
    import secrets

    if key in _DATABASE_DEFAULTS:
        from splent_cli.services import context

        return _DATABASE_DEFAULTS[key].format(
            product=context.docker_name(product) or product
        )
    if key == "SECRET_KEY" or key.endswith(_GENERATED_SUFFIXES):
        return secrets.token_urlsafe(24)
    return None


# deploy/.env holds the database passwords and the SECRET_KEY, so only its
# owner may read it. Compose reads it as that owner (or as root in the CLI
# container), so nothing else needs to.
ENV_DEPLOY_MODE = 0o600


#: The template product:deploy merged into deploy/.env last time, kept next to
#: it. Comparing against it is how a deploy tells a value the operator edited
#: from one the template changed: without it, both look like "the file differs
#: from the template". Ignored by git and by the image like every .env.*.
ENV_DEPLOY_BASE_SUFFIX = ".base"

#: Keys the CLI derives for the product and the operator has no reason to edit.
#: Without a recorded base they still follow the template, so an upgrade that
#: renames one (the database host, the network) reaches deployments made
#: before the base existed.
_DERIVED_KEYS = frozenset({"SPLENT_ENV", "SPLENT_NETWORK"})


@dataclass
class TemplateSync:
    """What merging the template into an operator's env file did."""

    env: dict
    #: Keys the template changed and the operator had left alone.
    updated: list = field(default_factory=list)
    #: Keys the operator set that the template now sets differently.
    kept: list = field(default_factory=list)
    #: Keys the operator file had and the template no longer names.
    dropped: list = field(default_factory=list)
    #: User-tunable keys the operator deleted, which stay deleted.
    deleted_tunables: set = field(default_factory=set)


def derived_keys(product: str) -> frozenset:
    """The keys the CLI writes into every product's production template.

    Read from the CLI's own template rather than listed here, so a key the
    template gains is covered too. Secrets (<SET>) and user-tunable keys are
    the operator's and are left out.
    """
    from splent_cli.utils.template_drift import product_ctx, render_template

    keys = set(_DERIVED_KEYS)
    text = render_template("product/product_.env.prod.example.j2", product_ctx(product))
    tunable_next = False
    for line in text.splitlines():
        stripped = line.strip()
        if is_user_tunable_marker(stripped):
            tunable_next = True
            continue
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if not tunable_next and value.strip() != "<SET>":
            keys.add(key.strip())
        tunable_next = False
    return frozenset(keys)


def required_keys(example_path: str) -> set:
    """The keys the example marks as required (see deploy_bundle.REQUIRED_MARKER)."""
    keys: set = set()
    if not os.path.isfile(example_path):
        return keys
    marked = False
    with open(example_path, encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if deploy_bundle.is_required_marker(stripped):
                marked = True
                continue
            if stripped.startswith("#") or "=" not in stripped:
                if stripped and not stripped.startswith("#"):
                    marked = False
                continue
            if marked:
                keys.add(stripped.split("=", 1)[0].strip().removeprefix("export "))
            marked = False
    return keys


def is_unset(key: str, value: str, required: set) -> bool:
    """A value the operator still has to give: <SET>, or empty and required."""
    stripped = (value or "").strip()
    return stripped == deploy_bundle.SET_PLACEHOLDER or (
        key in required and not stripped
    )


def base_path(env_path: str) -> str:
    """Where the template behind ``env_path`` is recorded."""
    return env_path + ENV_DEPLOY_BASE_SUFFIX


def read_base(env_path: str) -> dict | None:
    """The template last merged into ``env_path``, or None if never recorded."""
    path = base_path(env_path)
    if not os.path.isfile(path):
        return None
    values, _ = load_env_file_with_markers(path)
    return values


def write_base(env_path: str, template_vars: dict) -> None:
    """Record the template just merged into ``env_path`` for the next merge."""
    atomic_write(
        base_path(env_path),
        "".join(env_line(k, v) for k, v in template_vars.items()),
        dir_owner=True,
        mode=ENV_DEPLOY_MODE,
        force_mode=True,
    )


def sync_with_template(
    example_vars: dict,
    tunable_keys: set,
    existing_vars: dict,
    base_vars: dict | None = None,
    derived: frozenset = frozenset(),
    required: frozenset | set = frozenset(),
) -> TemplateSync:
    """Bring an operator's env file up to date with its template.

    A three-way merge. ``base_vars`` is the template as it was when the file
    was last merged, so for every key that differs from the template now:

      * the operator's value equals the old template: the operator never
        touched it, the template moved, and the new template value is taken;
      * otherwise the operator changed it and their value is kept.

    Before this the template won every disagreement except secrets and
    user-tunable keys, so a setting the operator turned on (publishing in the
    marketplace, an API key the template ships empty) was silently undone on
    every deploy.

    With no recorded base (a file merged by an older CLI) nothing tells the
    two apart, so the operator's value is kept and reported, except for the
    ``derived`` keys the CLI computes for the product, which follow the
    template as they always did.

    Secrets the template ships as <SET> and user-tunable keys are the
    operator's in every case, and a tunable the operator deleted stays
    deleted. Keys the template no longer names are dropped and reported.

    product:deploy and product:env --merge --prod both write deploy/.env
    through this, so one cannot undo what the other kept.
    """
    result = TemplateSync(env={})
    # Keys the operator removed on purpose. Only meaningful for tunables: a
    # template-owned key that went missing is restored below.
    result.deleted_tunables = {
        k for k in tunable_keys if k in example_vars and k not in existing_vars
    }

    for k, v in example_vars.items():
        if k in result.deleted_tunables:
            # The operator deleted this tunable. Leave it out and let the
            # compose default apply.
            continue
        if k not in existing_vars or existing_vars[k] == v:
            result.env[k] = v
            continue
        mine = existing_vars[k]
        if k in tunable_keys:
            # Operator-owned value, kept exactly as they wrote it.
            result.env[k] = mine
        elif v.strip() == "<SET>" or k in required:
            # A secret, filled in unless the file still says <SET> or nothing.
            result.env[k] = v if is_unset(k, mine, set(required)) else mine
        elif base_vars is not None and k in base_vars:
            if mine == base_vars[k]:
                result.env[k] = v
                result.updated.append(k)
            else:
                result.env[k] = mine
                if base_vars[k] != v:
                    result.kept.append(k)
        elif k in derived:
            result.env[k] = v
            result.updated.append(k)
        else:
            result.env[k] = mine
            result.kept.append(k)

    # Optional operator settings (GUNICORN_WORKERS and the like) are not
    # live lines in any template, so the loop above never sees them. One the
    # operator set is theirs and stays, or uncommenting it in deploy/.env
    # would last until the next deploy.
    for k in sorted(OPTIONAL_DEPLOY_KEYS):
        if (
            k in existing_vars
            and k not in result.env
            and k not in result.deleted_tunables
        ):
            result.env[k] = existing_vars[k]

    result.dropped = [
        k
        for k in existing_vars
        if k not in result.env and k not in result.deleted_tunables
    ]
    return result


def report_sync(sync: TemplateSync, env_file: str) -> None:
    """Say what merging the template changed, by key name only.

    Values stay out of the output: half of them are passwords and keys.
    """

    def say(text: str) -> None:
        click.echo(click.style("  env      ", dim=True) + text)

    if sync.updated:
        say(
            f"updated {len(sync.updated)} variable(s) from the template: "
            + ", ".join(sync.updated)
        )
    if sync.kept:
        say(
            f"kept your value for {len(sync.kept)} variable(s) the template sets "
            f"differently: " + ", ".join(sync.kept)
        )
        say(f"  delete a line from {env_file} to take the template's value")
    if sync.dropped:
        say(
            f"dropped {len(sync.dropped)} variable(s) the template no longer "
            f"has: " + ", ".join(sync.dropped)
        )
    if sync.deleted_tunables:
        say(
            f"keeping {len(sync.deleted_tunables)} removed variable(s) out: "
            + ", ".join(sorted(sync.deleted_tunables))
        )


# Env vars whose value is a directory the running app writes to. Their contents
# only survive a redeploy if a volume in the compose file mounts that exact
# path, so product:deploy warns when one is set without a matching mount.
PERSISTENCE_DIR_VARS = ("SPLENT_STORAGE_DIR", "PROTECTED_UPLOADS_DIR", "ARCHIVE_DIR")

# ${VAR} and ${VAR:-default} as they appear in compose mount targets.
_COMPOSE_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}")


def _expand_compose_vars(value: str, env_vars: dict) -> str:
    """Resolve ${VAR} / ${VAR:-default} in a compose value against env_vars."""

    def replace(match):
        name, default = match.group(1), match.group(2)
        resolved = env_vars.get(name)
        if resolved:
            return resolved
        return default or ""

    return _COMPOSE_VAR_RE.sub(replace, value)


def _mount_targets(compose_data: dict, env_vars: dict) -> set:
    """Every container-side path mounted by any service in the compose file."""
    targets = set()
    for svc in compose_data.get("services", {}).values():
        for vol in svc.get("volumes", []) or []:
            if isinstance(vol, dict):
                target = _expand_compose_vars(str(vol.get("target", "")), env_vars)
            else:
                # "source:target" or "source:target:mode". Interpolate first:
                # a ${VAR:-default} target contains ":" of its own, so
                # splitting the raw string would cut the path in half.
                expanded = _expand_compose_vars(str(vol), env_vars)
                parts = expanded.split(":")
                target = parts[1] if len(parts) >= 2 else ""
            if target:
                targets.add(target.rstrip("/"))
    return targets


def _warn_unmounted_persistence_dirs(compose_path: str, env_vars: dict) -> None:
    """Warn about directories the app writes to that no volume preserves.

    A product scaffolded before the persistence volumes existed can pick up
    these variables from a synced .env.prod.example while its compose file
    still has no matching volume. The app would then write to a path that the
    next redeploy throws away, silently.
    """
    try:
        with open(compose_path, "r", encoding="utf-8") as cf:
            compose_data = yaml.safe_load(cf) or {}
    except (OSError, yaml.YAMLError):
        return

    targets = _mount_targets(compose_data, env_vars)

    for var in PERSISTENCE_DIR_VARS:
        value = (env_vars.get(var) or "").strip()
        if not value or value.rstrip("/") in targets:
            continue
        click.secho(
            f"  {var} is set to '{value}' but no volume in "
            f"deploy/docker-compose.yml mounts that path.\n"
            f"  Files written there are lost on every redeploy. Add a named "
            f"volume for it to the product's docker/docker-compose.prod.yml "
            f"and run 'splent product:build' again"
            # Every feature keeps its files in the storage: without the
            # variable they would go to another folder that no volume keeps.
            + (
                "."
                if var == "SPLENT_STORAGE_DIR"
                else f",\n  or remove {var} from deploy/.env if the app does "
                "not use it."
            ),
            fg="yellow",
        )


def _published_web_port(compose_path: str, env_vars: dict) -> str | None:
    """The host port the web service publishes, with the deployment's values."""
    try:
        with open(compose_path, encoding="utf-8") as cf:
            compose_data = yaml.safe_load(cf) or {}
    except (OSError, yaml.YAMLError):
        return None
    for svc in (compose_data.get("services") or {}).values():
        for p in (svc or {}).get("ports", []) or []:
            # "5123:5000" or "<bind host>:<port>:5000", either part possibly a
            # ${VAR:-default}: resolve first, then read from the right.
            parts = _expand_compose_vars(str(p), env_vars).split(":")
            if len(parts) >= 2 and parts[-1] == "5000":
                return parts[-2]
    return None


def migrate_legacy_env(product_path: str) -> bool:
    """Move the settings of a deployment made before the bundle into deploy/.env.

    ``docker/.env.deploy`` held them. It moves with its passwords and its
    permissions, the record of the last merged template moves with it, and a
    link is left where it was for a docker-compose.prod.yml that still names
    it. Returns True when it moved anything.
    """
    legacy = deploy_bundle.legacy_env_file(product_path)
    target = deploy_bundle.env_file(product_path)
    if os.path.islink(legacy) or not os.path.isfile(legacy) or os.path.exists(target):
        return False
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.rename(legacy, target)
    legacy_base = base_path(legacy)
    if os.path.isfile(legacy_base) and not os.path.exists(base_path(target)):
        os.rename(legacy_base, base_path(target))
    try:
        os.symlink(os.path.relpath(target, os.path.dirname(legacy)), legacy)
    except OSError:
        pass
    return True


def compose_environment(
    workspace: str, product: str, env_paths=(), image: str | None = None
) -> dict:
    """The environment ``docker compose`` runs with for the deploy bundle.

    The shell's, minus every variable the deployment's env files set: Compose
    lets the shell beat --env-file when it interpolates, and the CLI has the
    product's development .env loaded into its own process. Left in, a
    development value could reach a production setting. Only ``image`` (from
    --image) is put back, on purpose.
    """
    from splent_cli.utils.io_utils import parse_env_line

    owned: set = set()
    for path in env_paths:
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    parsed = parse_env_line(line)
                    if parsed:
                        owned.add(parsed[0])
    env = {k: v for k, v in os.environ.items() if k not in owned}
    env.update(host_deploy_dir_env(workspace, product))
    if image:
        env["SPLENT_IMAGE"] = image
    return env


# ── SPLENT_TRUSTED_PROXIES ──────────────────────────────────────────────

#: The setting, which a proxy feature that fronts the app also declares in
#: its [tool.splent.config]: how many values of each X-Forwarded header
#: reach the app through it.
TRUSTED_PROXIES = "SPLENT_TRUSTED_PROXIES"


@dataclass(frozen=True)
class ProxyFront:
    """A production feature that says how many proxies the app trusts."""

    feature: str  # its short name
    hops: int  # what its [tool.splent.config] declares


def declared_front(product_path: str) -> ProxyFront | None:
    """The production feature whose ``[tool.splent.config]`` declares
    SPLENT_TRUSTED_PROXIES, or None.

    A proxy the product deploys in front of the app knows how many values
    of each X-Forwarded header reach the app through it (one, for a proxy
    that is the only hop the app talks to and decides itself whether to
    believe a TLS front), and says so there, as it declares any setting.
    The first such feature in the product's order wins, and a value that
    is not a number is no declaration.
    """
    from splent_cli.commands.product.product_env import (
        _declared_config,
        _feature_pyproject,
    )
    from splent_cli.utils.feature_utils import load_product_features

    try:
        entries = load_product_features(product_path, "prod")
    except Exception:  # noqa: BLE001 - only the advice depends on it
        return None
    workspace = os.path.dirname(os.path.abspath(product_path))
    for entry in entries:
        ref = compose.normalize_feature_ref(entry)
        try:
            declared = _declared_config(_feature_pyproject(workspace, ref))
        except click.ClickException:
            continue
        try:
            hops = int((declared.get(TRUSTED_PROXIES) or "").strip())
        except ValueError:
            continue
        name = bare_name(ref)
        return ProxyFront(short_name(name), hops)
    return None


def trusted_proxies_advice(env_vars: dict, front: ProxyFront | None) -> list[str]:
    """What to tell the operator about SPLENT_TRUSTED_PROXIES, line by line.

    Empty when the value looks right. The number counts the proxies whose
    X-Forwarded values reach the app, one value per proxy, and the app
    ignores the headers when it finds fewer values than that.

    FRONT is the production feature that declares how many reach it
    (:func:`declared_front`). With one, the right number is what it
    declares, whatever sits in front of it: a TLS front before a proxy that
    forwards one value of each header still leaves one, and 2, which the
    CLI used to suggest there, made the app ignore the headers: http://
    links, cookies without Secure, no HSTS. Without one, nothing says how
    many proxies are in front, and a number that is set is left alone.
    """
    raw = (env_vars.get(TRUSTED_PROXIES) or "").strip()
    if not raw:
        if front is not None:
            return [
                "SPLENT_TRUSTED_PROXIES is not set in deploy/.env, so the app "
                "believes no X-Forwarded header.",
                f"The product runs {front.feature}, the hop the app talks to, "
                f"which declares {front.hops} in its [tool.splent.config], so "
                f"set it to {front.hops}, whether {front.feature} is the edge or "
                "sits behind a TLS front.",
            ]
        return [
            "SPLENT_TRUSTED_PROXIES is not set in deploy/.env, so the app "
            "believes no X-Forwarded header.",
            "Behind a reverse proxy set it to the number of proxies in front "
            "(1 behind the usual TLS front). Set it to 0 when nothing is in "
            "front.",
        ]
    try:
        hops = int(raw)
    except ValueError:
        return []
    if front is None or hops <= front.hops:
        return []
    return [
        f"SPLENT_TRUSTED_PROXIES is {hops} in deploy/.env, and the app talks to "
        f"{front.feature} alone, which declares that {front.hops} value(s) of "
        "each X-Forwarded header reach the app.",
        f"The app looks for {hops}, finds {front.hops} and ignores them all: "
        f"http:// links, cookies without Secure, no HSTS. Set it to "
        f"{front.hops}.",
    ]


def _compose_cmd(product: str, product_path: str, env_path: str, *args) -> list:
    """``docker compose`` aimed at the deploy bundle, as a host would run it."""
    return [
        "docker",
        "compose",
        "-p",
        deploy_bundle.project_name(product),
        "--project-directory",
        deploy_bundle.bundle_dir(product_path),
        "-f",
        deploy_bundle.compose_file(product_path),
        "--env-file",
        env_path,
        *args,
    ]


@click.command(
    "product:deploy",
    short_help="Deploy or stop the product from its deploy/ bundle.",
)
@click.option("--down", is_flag=True, help="Stop the running deployment.")
@click.option("--ci", is_flag=True, help="Non-interactive mode for CI/CD pipelines.")
@click.option(
    "--image",
    default=None,
    metavar="REF",
    help="Run this image instead of SPLENT_IMAGE in deploy/.env, for example "
    "the one product:build just made (<product>:latest).",
)
def product_deploy(down, ci, image):
    """
    Deploy the SPLENT product with its deploy/ bundle.

    \b
    The same docker compose up a host runs after cloning the product:
    - Creates deploy/.env from deploy/.env.example, or brings it up to date.
    - Asks for every required value that is still empty (--ci generates the
      secrets and takes the rest from the environment).
    - Checks for port conflicts before starting containers.
    - Runs `docker compose up -d` in deploy/.

    Use --down to stop a running deployment.
    """
    product = context.require_app()
    workspace = str(context.workspace())
    product_path = os.path.join(workspace, product)
    docker_dir = os.path.join(product_path, "docker")
    bundle_path = deploy_bundle.bundle_dir(product_path)

    compose_path = deploy_bundle.compose_file(product_path)
    env_path = deploy_bundle.env_file(product_path)
    env_example_path = deploy_bundle.env_example(product_path)
    if migrate_legacy_env(product_path):
        click.echo(
            click.style("  env      ", dim=True)
            + "moved docker/.env.deploy to deploy/.env, with every value in it"
        )

    # ---------------------------------------------------------
    # --down: stop deployment
    # ---------------------------------------------------------
    if down:
        if not os.path.isfile(compose_path):
            click.secho(
                "  deploy/docker-compose.yml not found. Run 'splent product:build' first.",
                fg="red",
            )
            raise SystemExit(1)

        require_docker()

        click.echo(click.style("  stopping ", dim=True) + f"{product} (prod)...")
        compose_env = deploy_bundle.inspection_env(
            compose_path, compose_environment(workspace, product, (env_path,))
        )
        args = ["down"]
        cmd = (
            _compose_cmd(product, product_path, env_path, *args)
            if os.path.isfile(env_path)
            else [
                "docker",
                "compose",
                "-p",
                deploy_bundle.project_name(product),
                "-f",
                compose_path,
                *args,
            ]
        )
        try:
            subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                cwd=bundle_path,
                env=compose_env,
            )
            click.secho("  done.", fg="green")
        except subprocess.CalledProcessError:
            click.secho("  Failed to stop deployment.", fg="red")
            raise SystemExit(1)
        return

    # ---------------------------------------------------------
    # Validate required build artifacts
    # ---------------------------------------------------------
    for path in (env_example_path, compose_path):
        if not os.path.isfile(path):
            click.secho(
                f"  {os.path.relpath(path, product_path)} not found. "
                "Run 'splent product:build' first.",
                fg="red",
            )
            raise SystemExit(1)

    # ---------------------------------------------------------
    # Create or sync deploy/.env from the example
    # ---------------------------------------------------------
    if not os.path.isfile(env_path):
        click.echo(
            click.style("  env      ", dim=True)
            + "creating deploy/.env from deploy/.env.example"
        )
        with open(env_example_path, "r", encoding="utf-8") as src:
            content = src.read()
        atomic_write(env_path, content, dir_owner=True, mode=ENV_DEPLOY_MODE)

    required = required_keys(env_example_path)
    existing_vars, _ = load_env_file_with_markers(env_path)
    example_vars, tunable_keys = load_env_file_with_markers(env_example_path)
    sync = sync_with_template(
        example_vars,
        tunable_keys,
        existing_vars,
        base_vars=read_base(env_path),
        derived=derived_keys(product),
        required=required,
    )
    env_vars = sync.env
    report_sync(sync, "deploy/.env")

    # ---------------------------------------------------------
    # Ask for the values still missing (<SET>, or required and empty)
    # ---------------------------------------------------------
    missing_vars = []
    for key, value in env_vars.items():
        if is_unset(key, value, required):
            if key == "SECRET_KEY":
                # Nobody should have to invent this one; a random value is
                # the right answer every time, and it stays put on redeploys
                # because a filled-in key is never asked for again.
                import secrets

                env_vars[key] = secrets.token_urlsafe(48)
                click.echo(
                    click.style("  secret   ", dim=True) + "SECRET_KEY generated"
                )
                continue
            if ci:
                # The environment first. Without it, whatever the interactive
                # deploy would offer as a default is taken (a random string
                # for a secret, the conventional database names), so a feature
                # that ships a required secret does not stop an unattended
                # deploy. What only the operator knows still has to come from
                # them.
                env_value = os.getenv(key) or suggest_value(key, product)
                if env_value:
                    env_vars[key] = env_value
                    if not os.getenv(key):
                        click.echo(
                            click.style("  secret   ", dim=True) + f"{key} generated"
                        )
                else:
                    missing_vars.append(key)
            else:
                # Offer an answer wherever one can be made up, so the ordinary
                # deploy is Enter, Enter, Enter: random strings for anything
                # that smells like a secret, the product's conventional names
                # for the database. What only the operator knows (a mail
                # host, a proxy address, an API key issued elsewhere) is
                # asked without a default.
                suggested = suggest_value(key, product)
                new_value = click.prompt(
                    f"  Value required for {key}",
                    default=suggested,
                    show_default=suggested is not None,
                    hide_input=False,
                )
                env_vars[key] = new_value

    if missing_vars:
        click.secho(
            f"  Missing required variables: {', '.join(missing_vars)}\n"
            f"  Set them as environment variables or run without --ci.",
            fg="red",
        )
        raise SystemExit(1)

    # ---------------------------------------------------------
    # Save deploy/.env
    # ---------------------------------------------------------
    # The marker comments are carried over so the file itself tells the
    # operator which keys are theirs to edit and which ones it needs.
    # As the directory's owner: the CLI runs as root in its container, and a
    # root-owned deploy/.env is a file the user cannot edit on the host.
    atomic_write(
        env_path,
        render_deploy_env(env_vars, tunable_keys, required=required),
        dir_owner=True,
        # Also for a file an earlier version wrote world-readable.
        mode=ENV_DEPLOY_MODE,
        force_mode=True,
    )
    write_base(env_path, example_vars)
    # The shell environment beats the env file in Compose's interpolation, so
    # --image reaches the web service and nothing in deploy/.env changes.
    compose_env = compose_environment(
        workspace, product, (env_path, env_example_path), image
    )

    # ---------------------------------------------------------
    # Say when the app will not believe its proxy
    # ---------------------------------------------------------
    # Every SPLENT product in production sits behind a TLS front. Without
    # this setting the app takes the proxy for the caller: one address for
    # every client and plain http in every link it builds. A deployment that
    # predates the template line (or deleted it) is told once per deploy;
    # an explicit 0 says nothing is in front and silences it. Above what the
    # proxy feature in front declares is as bad, and said too.
    proxy_advice = trusted_proxies_advice(env_vars, declared_front(product_path))
    if proxy_advice:
        click.secho("\n".join(f"  {line}" for line in proxy_advice), fg="yellow")

    # ---------------------------------------------------------
    # Warn about write directories no volume preserves
    # ---------------------------------------------------------
    _warn_unmounted_persistence_dirs(compose_path, env_vars)

    # ---------------------------------------------------------
    # Ensure docker is available before any container operations
    # ---------------------------------------------------------
    require_docker()

    # ---------------------------------------------------------
    # Port conflict check
    # ---------------------------------------------------------
    from splent_cli.commands.product.product_derive import (
        _extract_host_ports,
        _containers_using_port,
    )

    # The ports deploy/.env publishes, and only containers that are not this
    # product's own deployment: on a redeploy those hold the same ports and
    # Compose replaces them.
    own_projects = frozenset({deploy_bundle.project_name(product)})
    port_conflicts = []
    for host_port, svc_name in _extract_host_ports(
        compose_path, ["--env-file", env_path], env=compose_env
    ):
        blocking = _containers_using_port(host_port, own_projects)
        if blocking:
            port_conflicts.append(
                {"port": host_port, "service": svc_name, "containers": blocking}
            )

    if port_conflicts:
        click.secho(f"  {len(port_conflicts)} port conflict(s) found:", fg="yellow")
        all_containers: dict[str, str] = {}
        for conflict in port_conflicts:
            for cid, cname in conflict["containers"]:
                all_containers[cid] = cname
            container_list = ", ".join(n for _, n in conflict["containers"])
            click.secho(
                f"    port {conflict['port']:>5} <- {conflict['service']}"
                f"  (blocked by: {container_list})",
                fg="yellow",
            )
        click.echo()
        if ci:
            # Nobody is there to answer, and stopping another stack's
            # containers is not a decision a pipeline should take alone.
            click.secho(
                "  Cannot proceed with conflicts unresolved.\n"
                "  --ci does not stop other containers. Free the ports, or run "
                "without --ci to be asked.",
                fg="red",
            )
            raise SystemExit(1)
        if click.confirm(
            "  Stop and remove the conflicting containers?", default=False
        ):
            for cid, cname in all_containers.items():
                click.echo(f"  stopping {cname}...")
                for action in ("stop", "rm"):
                    done = subprocess.run(
                        ["docker", action, cid], capture_output=True, text=True
                    )
                    # A container started with --rm is already gone after
                    # the stop, which is what rm was for.
                    gone = action == "rm" and "No such container" in (done.stderr or "")
                    if done.returncode != 0 and not gone:
                        click.secho(
                            f"  Could not remove {cname} (docker {action} "
                            f"failed): {(done.stderr or '').strip()}",
                            fg="red",
                        )
                        raise SystemExit(1)
        else:
            click.secho("  Cannot proceed with conflicts unresolved.", fg="red")
            raise SystemExit(1)

    # ---------------------------------------------------------
    # Update product .env with SPLENT_ENV=prod
    # ---------------------------------------------------------
    # Not before the port conflicts are settled: written earlier, a deploy
    # refused over a conflict left the dev product marked prod.
    # Created when missing: a fresh clone has no docker/.env (it is not
    # versioned), and without the mark the CLI does not read deploy/.env, so
    # commands such as feature:auth create-user would miss the production
    # database.
    product_env_path = os.path.join(docker_dir, ".env")
    lines = []
    found = False
    if os.path.isfile(product_env_path):
        with open(product_env_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith("SPLENT_ENV="):
                    lines.append("SPLENT_ENV=prod\n")
                    found = True
                else:
                    lines.append(line)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    if not found:
        lines.append("SPLENT_ENV=prod\n")
    atomic_write(product_env_path, "".join(lines), dir_owner=True)

    # ---------------------------------------------------------
    # Deploy using docker compose
    # ---------------------------------------------------------
    click.echo()

    legacy = compose.legacy_deploy_project_notice(product)
    if legacy:
        click.secho(legacy, fg="yellow")
        click.echo()

    # A registry image is pulled first: Compose only pulls an image it does
    # not have, so a host that already ran an older build of the same tag
    # would otherwise redeploy that one.
    run_image = (image or env_vars.get("SPLENT_IMAGE") or "").strip()
    if "/" in run_image:
        click.echo(click.style("  image    ", dim=True) + f"pulling {run_image}")
        pulled = subprocess.run(
            _compose_cmd(
                product,
                product_path,
                env_path,
                "pull",
                deploy_bundle.web_service(product),
            ),
            capture_output=True,
            text=True,
            cwd=bundle_path,
            env=compose_env,
        )
        if pulled.returncode != 0:
            click.secho(f"  Could not pull {run_image}.", fg="red")
            detail = (pulled.stderr or pulled.stdout or "").strip().splitlines()
            for line in detail[-5:]:
                click.echo(f"    {line}")
            click.echo(
                "  Check SPLENT_IMAGE in deploy/.env, and docker login to "
                "that registry when the image is private."
            )
            raise SystemExit(1)

    click.echo(click.style("  deploying ", dim=True) + f"{product} (prod)...")

    try:
        subprocess.run(
            _compose_cmd(product, product_path, env_path, "up", "-d", "--build"),
            check=True,
            capture_output=True,
            text=True,
            cwd=bundle_path,
            # The bundle addresses its bind mounts through SPLENT_HOST_DEPLOY_DIR.
            # From inside the CLI container that has to be the host path of
            # <product>/deploy; on a plain host it stays unset and Compose
            # resolves them next to the compose file.
            env=compose_env,
        )

        # Show access URL
        app_port = _published_web_port(compose_path, env_vars)

        click.echo()
        if app_port:
            url = f"http://localhost:{app_port}"

            # Health check — wait for the app to respond
            click.echo(
                click.style("  health   ", dim=True) + "waiting for app to respond..."
            )
            import time

            healthy = False
            # The production web container is named ``<product>_web_deploy`` —
            # NOT ``<product>_web`` (that is the dev container). A cold start runs
            # migrations and compiles assets before gunicorn binds, so allow a
            # generous window (~90s) before declaring the app unhealthy.
            # The probe is the container's own healthcheck, the framework's
            # /readyz: "/" answers 400 to localhost once TRUSTED_HOSTS is set.
            for attempt in range(45):
                try:
                    result = subprocess.run(
                        [
                            "docker",
                            "exec",
                            web_container.name(product, "prod"),
                            "python3",
                            "-c",
                            WEB_HEALTH_PROBE,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if result.returncode == 0:
                        healthy = True
                        break
                except (subprocess.TimeoutExpired, Exception):
                    pass
                time.sleep(2)

            if healthy:
                click.echo(
                    click.style("  health   ", dim=True)
                    + click.style("ready", fg="green")
                )
                click.echo()
                click.echo(
                    click.style("  URL: ", bold=True)
                    + click.style(url, fg="cyan", bold=True)
                )
                click.secho("  done.", fg="green")
            else:
                click.echo(
                    click.style("  health   ", dim=True)
                    + click.style("app not responding", fg="red")
                )
                click.echo()
                click.echo(
                    click.style("  URL: ", bold=True)
                    + click.style(url, fg="cyan", bold=True)
                )
                click.secho(
                    "  deployed but app may not be healthy. Check logs with:",
                    fg="yellow",
                )
                click.echo(f"    docker logs {web_container.name(product, 'prod')}")
        else:
            click.secho("  done.", fg="green")
    except subprocess.CalledProcessError as e:
        click.secho("  Deployment failed.", fg="red")
        output = (e.stderr or e.stdout or "").strip()
        if output:
            for line in output.splitlines():
                click.echo(f"    {line}")
        raise SystemExit(1)

    # Said again last: in a CI log the notice above scrolls away under the
    # compose output. Never set automatically, because a deployment that
    # publishes the app port beyond the host would then let any client forge
    # X-Forwarded-For.
    if proxy_advice:
        click.echo()
        click.secho(
            "\n".join(f"  {line}" for line in proxy_advice)
            + "\n  Change it in deploy/.env and run product:deploy again.",
            fg="yellow",
        )


cli_command = product_deploy
