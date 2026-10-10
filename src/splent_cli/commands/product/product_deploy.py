import os
import re
import subprocess
from dataclasses import dataclass, field

import click

from splent_cli.utils.io_utils import atomic_write, env_line
import yaml
from splent_cli.services import compose, context
from splent_cli.commands.product.product_build import (
    OPTIONAL_DEPLOY_KEYS,
    host_docker_dir_env,
    is_user_tunable_marker,
    load_env_file_with_markers,
    render_deploy_env,
)
from splent_cli.utils.proc import require_docker


# Suffixes that mark a value nobody has to choose: a random string is the
# right answer. TURNSTILE_SITE_KEY and friends end in _KEY too, but they are
# issued by a third party, so only the generic secret words qualify.
_GENERATED_SUFFIXES = ("_PASSWORD", "_SECRET", "_ROOT_PASSWORD")
_DATABASE_DEFAULTS = {
    "MARIADB_DATABASE": "{product}_db",
    "MARIADB_USER": "{product}_db_user",
    "MARIADB_TEST_DATABASE": "{product}_db_test",
}


def suggest_value(key: str, product: str) -> str | None:
    """A default for a ``<SET>`` variable, or None when only the operator
    knows the answer."""
    import secrets

    if key in _DATABASE_DEFAULTS:
        return _DATABASE_DEFAULTS[key].format(product=product)
    if key == "SECRET_KEY" or key.endswith(_GENERATED_SUFFIXES):
        return secrets.token_urlsafe(24)
    return None


# .env.deploy holds the database passwords and the SECRET_KEY, so only its
# owner may read it. Compose reads it as that owner (or as root in the CLI
# container), so nothing else needs to.
ENV_DEPLOY_MODE = 0o600


#: The template product:deploy merged into .env.deploy last time, kept next to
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

    product:deploy and product:env --merge --prod both write .env.deploy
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
        elif v.strip() == "<SET>":
            # A secret, filled in unless the file still says <SET>.
            result.env[k] = v if mine.strip() == "<SET>" else mine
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
    # operator set is theirs and stays, or uncommenting it in .env.deploy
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
PERSISTENCE_DIR_VARS = ("PROTECTED_UPLOADS_DIR", "ARCHIVE_DIR")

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
            f"docker-compose.deploy.yml mounts that path.\n"
            f"  Files written there are lost on every redeploy. Add a named "
            f"volume for it to the product's docker/docker-compose.prod.yml "
            f"and run 'splent product:build' again,\n"
            f"  or remove {var} from .env.deploy if the app does not use it.",
            fg="yellow",
        )


@click.command(
    "product:deploy",
    short_help="Deploy or stop the product using docker-compose.deploy.yml.",
)
@click.option("--down", is_flag=True, help="Stop the running deployment.")
@click.option("--ci", is_flag=True, help="Non-interactive mode for CI/CD pipelines.")
def product_deploy(down, ci):
    """
    Deploy the SPLENT product:

    \b
    - Ensures .env exists (creates it from .env.deploy.example if missing).
    - Prompts interactively for variables with <SET> values.
    - Checks for port conflicts before starting containers.
    - Writes final .env.
    - Executes `docker compose up -d` with docker-compose.deploy.yml.

    Use --down to stop a running deployment.
    """
    product = context.require_app()
    workspace = str(context.workspace())
    product_path = os.path.join(workspace, product)
    docker_dir = os.path.join(product_path, "docker")

    compose_path = os.path.join(docker_dir, "docker-compose.deploy.yml")
    env_path = os.path.join(docker_dir, ".env.deploy")
    env_example_path = os.path.join(docker_dir, ".env.deploy.example")

    # ---------------------------------------------------------
    # --down: stop deployment
    # ---------------------------------------------------------
    if down:
        if not os.path.isfile(compose_path):
            click.secho("  docker-compose.deploy.yml not found.", fg="red")
            raise SystemExit(1)

        require_docker()

        click.echo(click.style("  stopping ", dim=True) + f"{product} (prod)...")
        try:
            # Same project and same env file the deploy used, so this stops
            # what it started and nothing else. Without --env-file, Compose
            # would read the development .env sitting in this directory and
            # resolve the network to a different name than the one running.
            cmd = ["docker", "compose", "-p", compose.deploy_project_name(product)]
            if os.path.isfile(env_path):
                cmd += ["--env-file", env_path]
            subprocess.run(
                cmd + ["-f", compose_path, "down"],
                check=True,
                capture_output=True,
                cwd=docker_dir,
                env={**os.environ, **host_docker_dir_env(workspace, product)},
            )
            click.secho("  done.", fg="green")
        except subprocess.CalledProcessError:
            click.secho("  Failed to stop deployment.", fg="red")
            raise SystemExit(1)
        return

    # ---------------------------------------------------------
    # Validate required build artifacts
    # ---------------------------------------------------------
    if not os.path.isfile(env_example_path):
        click.secho(
            "  .env.deploy.example not found. Run 'splent product:build' first.",
            fg="red",
        )
        raise SystemExit(1)

    if not os.path.isfile(compose_path):
        click.secho(
            "  docker-compose.deploy.yml not found. Run 'splent product:build' first.",
            fg="red",
        )
        raise SystemExit(1)

    # ---------------------------------------------------------
    # Create or sync .env.deploy from template
    # ---------------------------------------------------------
    if not os.path.isfile(env_path):
        click.echo(
            click.style("  env      ", dim=True) + "creating .env.deploy from template"
        )
        with open(env_example_path, "r", encoding="utf-8") as src:
            content = src.read()
        atomic_write(env_path, content, dir_owner=True, mode=ENV_DEPLOY_MODE)

    # ---------------------------------------------------------
    # Sync .env.deploy with template (see sync_with_template)
    # ---------------------------------------------------------
    existing_vars, _ = load_env_file_with_markers(env_path)
    example_vars, tunable_keys = load_env_file_with_markers(env_example_path)
    sync = sync_with_template(
        example_vars,
        tunable_keys,
        existing_vars,
        base_vars=read_base(env_path),
        derived=derived_keys(product),
    )
    env_vars = sync.env
    report_sync(sync, "docker/.env.deploy")

    # ---------------------------------------------------------
    # Ask interactively for missing (<SET>) values
    # ---------------------------------------------------------
    missing_vars = []
    for key, value in env_vars.items():
        if value.strip() == "<SET>":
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
                # that ships a <SET> secret does not stop an unattended deploy.
                # What only the operator knows still has to come from them.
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
    # Save updated .env.deploy
    # ---------------------------------------------------------
    # The marker comments are carried over so the file itself tells the
    # operator which keys are theirs to edit.
    # As the directory's owner: the CLI runs as root in its container, and a
    # root-owned .env.deploy is a file the user cannot edit on the host.
    atomic_write(
        env_path,
        render_deploy_env(env_vars, tunable_keys),
        dir_owner=True,
        # Also for a file an earlier version wrote world-readable.
        mode=ENV_DEPLOY_MODE,
        force_mode=True,
    )
    write_base(env_path, example_vars)

    # ---------------------------------------------------------
    # Say when the app will not believe its proxy
    # ---------------------------------------------------------
    # Every SPLENT product in production sits behind a TLS front. Without
    # this setting the app takes the proxy for the caller: one address for
    # every client and plain http in every link it builds. A deployment that
    # predates the template line (or deleted it) is told once per deploy;
    # an explicit 0 says nothing is in front and silences it.
    proxies_unset = "SPLENT_TRUSTED_PROXIES" not in env_vars
    if proxies_unset:
        click.secho(
            "  SPLENT_TRUSTED_PROXIES is not set in .env.deploy, so the app "
            "believes no X-Forwarded header.\n"
            "  Behind a reverse proxy set it to the number of proxies (1 behind "
            "the usual TLS front). Set it to 0 when nothing is in front.",
            fg="yellow",
        )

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

    # The ports .env.deploy publishes, and only containers that are not this
    # product's own deployment: on a redeploy those hold the same ports and
    # Compose replaces them.
    own_projects = frozenset({compose.deploy_project_name(product)})
    port_conflicts = []
    for host_port, svc_name in _extract_host_ports(
        compose_path, ["--env-file", env_path]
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
    # versioned), and without the mark the CLI does not read .env.deploy, so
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

    # The network the product's containers meet on, one per product. Declared
    # external in every compose file, so it must exist before the first
    # container starts.
    compose.ensure_network(compose.network_name(product))

    # A registry image (SPLENT_IMAGE) is pulled first: Compose only pulls an
    # image it does not have, so a host that already ran an older build of
    # the same tag would otherwise redeploy that one.
    image = (env_vars.get("SPLENT_IMAGE") or "").strip()
    if "/" in image:
        click.echo(click.style("  image    ", dim=True) + f"pulling {image}")
        pulled = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                compose.deploy_project_name(product),
                "-f",
                compose_path,
                "--env-file",
                env_path,
                "pull",
                f"{product}_web_deploy",
            ],
            capture_output=True,
            text=True,
            cwd=docker_dir,
            env={**os.environ, **host_docker_dir_env(workspace, product)},
        )
        if pulled.returncode != 0:
            click.secho(f"  Could not pull {image}.", fg="red")
            detail = (pulled.stderr or pulled.stdout or "").strip().splitlines()
            for line in detail[-5:]:
                click.echo(f"    {line}")
            click.echo(
                "  Check SPLENT_IMAGE in docker/.env.deploy, and docker login to "
                "that registry when the image is private."
            )
            raise SystemExit(1)

    click.echo(click.style("  deploying ", dim=True) + f"{product} (prod)...")

    try:
        subprocess.run(
            [
                "docker",
                "compose",
                # Without this, Compose names the project after the directory
                # holding the compose file, which is 'docker' in every product.
                "-p",
                compose.deploy_project_name(product),
                "-f",
                compose_path,
                "--env-file",
                env_path,
                "up",
                "-d",
                "--build",
            ],
            check=True,
            capture_output=True,
            text=True,
            cwd=docker_dir,
            # The deploy compose addresses its bind mounts through
            # SPLENT_HOST_DOCKER_DIR. From inside the CLI container that has
            # to be the host path of <product>/docker; on a plain host it
            # stays unset and Compose resolves them next to the compose file.
            env={**os.environ, **host_docker_dir_env(workspace, product)},
        )

        # Show access URL
        app_port = None
        with open(compose_path) as cf:
            compose_data = yaml.safe_load(cf)
        for svc in compose_data.get("services", {}).values():
            for p in svc.get("ports", []):
                # Entries may be "5123:5000" or "<bind host>:5123:5000", and
                # the bind host may itself contain ":" when written as
                # ${VAR:-default}, so read the mapping from the right-hand end.
                parts = str(p).split(":")
                if len(parts) >= 2 and parts[-1] == "5000":
                    app_port = parts[-2]
                    break
            if app_port:
                break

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
            for attempt in range(45):
                try:
                    result = subprocess.run(
                        [
                            "docker",
                            "exec",
                            f"{product}_web_deploy",
                            "bash",
                            "-c",
                            "curl -s -o /dev/null -w '%{http_code}' http://localhost:5000/",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    code = result.stdout.strip()
                    if code in ("200", "302"):
                        healthy = True
                        break
                except (subprocess.TimeoutExpired, Exception):
                    pass
                time.sleep(2)

            if healthy:
                click.echo(
                    click.style("  health   ", dim=True)
                    + click.style(f"HTTP {code}", fg="green")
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
                click.echo(f"    docker logs {product}_web_deploy")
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
    if proxies_unset:
        click.echo()
        click.secho(
            "  SPLENT_TRUSTED_PROXIES is not set in docker/.env.deploy, so the "
            "app believes no X-Forwarded header.\n"
            "  Uncomment '# SPLENT_TRUSTED_PROXIES=1' there (2 with the nginx "
            "feature behind the TLS front, 0 when nothing is in front) and run "
            "product:deploy again.",
            fg="yellow",
        )


cli_command = product_deploy
