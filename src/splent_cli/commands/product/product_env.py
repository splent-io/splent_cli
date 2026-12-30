import contextlib
import datetime
import io
import os
import tomllib
import shutil
import click
from splent_cli.services import context, compose
from splent_cli.utils.feature_utils import read_features_from_data
from splent_cli.utils.io_utils import (
    atomic_write,
    backup_file,
    env_line,
    load_toml,
    parse_env_line,
)
from splent_cli.utils import project_toml
from splent_cli.utils.refs import unpinned


# Kept under its old name: the merge and its tests use it.
_parse_env_line = parse_env_line


def _scalar(value) -> str | None:
    """A TOML scalar as an env file holds it, or None for anything else."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return str(value)
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return None


def _env_value(pyproject_path: str, key: str, value, param=None) -> str:
    """One declared value as the string the environment will carry.

    Raises ClickException for what an environment variable cannot hold
    without losing it: a table, a list of tables or of lists, and a list
    item with a comma in it, which the reader would split in two.

    A key some feature declares in [tool.splent.config_schema] (``param``)
    is written the way the framework reads it back at boot: a list item
    with a comma, or a map, as JSON (splent_framework.params.schema
    .env_text). A value the schema refuses raises ClickException too, so
    the environment never carries what the app would refuse to start with.
    """
    where = f"{key} in [tool.splent.config] of {pyproject_path}"
    if param is not None:
        from splent_framework.params.schema import PLACEHOLDER, ParamError, env_text

        if value == PLACEHOLDER:
            return value
        try:
            return env_text(param, value)
        except ParamError as e:
            raise click.ClickException(
                f"{where}: {e} ({param.short} declares it in "
                "[tool.splent.config_schema])"
            ) from None
    text = _scalar(value)
    if text is not None:
        return text
    if isinstance(value, list):
        items = [_scalar(item) for item in value]
        if any(item is None for item in items):
            raise click.ClickException(
                f"{where} is a list of tables or lists. An environment "
                "variable holds a list only as comma separated scalars: write "
                "one key per value instead."
            )
        with_comma = [item for item in items if "," in item]
        if with_comma:
            raise click.ClickException(
                f"{where} has an item with a comma ({with_comma[0]!r}). The "
                "list reaches the environment comma separated, so that item "
                "would arrive as two."
            )
        # A list is the natural way to write something the reader of the
        # .env will see comma separated, like a set of locales.
        return ",".join(items)
    kind = "a table" if isinstance(value, dict) else type(value).__name__
    raise click.ClickException(
        f"{where} is {kind}, and an environment variable only holds a string. "
        "Write one key per value instead (for example "
        f"{key}_<NAME> = ...), each read by the feature's config.py."
    )


def _declared_config(pyproject_path: str, params: dict | None = None) -> dict:
    """The ``[tool.splent.config]`` block of a pyproject, as strings.

    A feature declares the variables it reads and what they default to; a
    product declares the ones it decides differently. Both use the same
    key, because they are the same kind of statement made by two different
    owners, and the merge decides which wins.

    Values are stringified because an env file has no types. A boolean
    written as ``true`` in TOML reaches the environment as ``true``, which
    is what every config.py in this workspace already parses, and a list of
    scalars as a comma separated string. A value no environment variable
    can carry (a table, a list of tables) raises ClickException naming the
    key and the file: it used to be dropped without a word, and the feature
    then ran on its default while the pyproject said otherwise.

    ``params`` are the declared parameters the values are written for, by
    key (feature_params.product_params for a product's pyproject). Left
    out, they are the file's own [tool.splent.config_schema], which is the
    case of a feature's pyproject. A list or a map is then carried, typed.
    """
    try:
        with open(pyproject_path, "rb") as handle:
            data = project_toml.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return {}

    declared = data.get("tool", {}).get("splent", {}).get("config", {})
    if not isinstance(declared, dict):
        return {}

    if params is None:
        from splent_framework.params.schema import read_pyproject

        feature = unpinned(os.path.basename(os.path.dirname(pyproject_path)))
        params = read_pyproject(feature, data).params

    return {
        key: _env_value(pyproject_path, key, value, params.get(key))
        for key, value in declared.items()
    }


def declared_config_drift(workspace: str, product: str, env_name: str) -> list[str]:
    """The keys of the product's ``[tool.splent.config]`` whose value in its
    merged development .env is not the one the pyproject declares now.

    product:env --merge writes that block into docker/.env, and nothing
    wrote it again when the pyproject changed: product:up kept starting the
    stack with the old values. A palette made darker in a product's
    pyproject was still the old one in its development stack a month later,
    so the UI audit of the release measured colours the product no longer
    had, and failed.

    [] when there is nothing to compare: no docker/.env yet, or no template
    to merge it from (the .env is then the product's own file). A key the
    template states is the template's word, not the pyproject's, and is
    left out.
    """
    from splent_cli.commands.product.product_build import (
        load_env_file_with_markers,
        resolve_product_placeholders,
    )
    from splent_cli.utils.feature_params import product_params

    product_path = compose.product_path(product, workspace)
    docker_dir = os.path.join(product_path, "docker")
    target = os.path.join(docker_dir, ".env")
    template = next(
        (
            path
            for path in (
                os.path.join(docker_dir, f".env.{env_name}.example"),
                os.path.join(docker_dir, ".env.example"),
            )
            if os.path.isfile(path)
        ),
        None,
    )
    if template is None or not os.path.isfile(target):
        return []
    py_path = os.path.join(product_path, "pyproject.toml")
    try:
        data = load_toml(py_path, what="pyproject.toml")
    except (SystemExit, click.ClickException):
        return []

    stated, _ = load_env_file_with_markers(template)
    current, _ = load_env_file_with_markers(target)
    declared = _declared_config(py_path, product_params(workspace, data, env_name))
    drift = []
    for key, value in declared.items():
        if key in stated:
            continue
        if "__PRODUCT__" in value:
            value = resolve_product_placeholders(value, product, prod=False)
        if current.get(key) != value:
            drift.append(key)
    return sorted(drift)


def _feature_pyproject(workspace: str, clean_ref: str) -> str:
    """Where a feature's own pyproject lives, editable or pinned."""
    return os.path.join(compose.feature_dir(workspace, clean_ref), "pyproject.toml")


def _is_port_var(key: str, value: str) -> bool:
    """Check if an env var looks like a port declaration.

    Matches variables ending in _PORT or containing _PORT_ with a numeric value.
    Excludes internal ports (like MAIL_PORT=1025 which is a container-internal port).
    """
    if not value.strip().isdigit():
        return False
    key_upper = key.upper()
    # HOST_PORT suffix = definitely a host port mapping
    if key_upper.endswith("_HOST_PORT"):
        return True
    # _PORT_ONE, _PORT_TWO = mailhog pattern
    if "_PORT_ONE" in key_upper or "_PORT_TWO" in key_upper:
        return True
    return False


def _generate_feature_env(feature_name: str, env_name: str) -> tuple[int, str]:
    """Run feature:env --generate in this process and capture what it prints.

    It used to run as a separate `splent` process per feature, and starting
    the CLI costs over a second, so every derive spent a second or two per
    feature here before anything else happened.
    """
    from splent_cli.commands.feature.feature_env import feature_env

    buffer = io.StringIO()
    returncode = 0
    with contextlib.redirect_stdout(buffer):
        try:
            click.get_current_context().invoke(
                feature_env, feature_name=feature_name, generate=True, env_name=env_name
            )
        except SystemExit as exc:
            returncode = exc.code if isinstance(exc.code, int) else 1
        except click.exceptions.Exit as exc:
            returncode = exc.exit_code
        except click.ClickException as exc:
            exc.show(file=buffer)
            returncode = exc.exit_code
    return returncode, buffer.getvalue()


@click.command(
    "product:env", short_help="Generate or merge .env files for the active product."
)
@click.option(
    "--generate",
    is_flag=True,
    help="Generate the .env file for the product (and optionally all features).",
)
@click.option(
    "--merge", is_flag=True, help="Merge all feature .env files into the product .env."
)
@click.option(
    "--dev",
    "env_name",
    flag_value="dev",
    help="Use development env (.env.dev.example).",
)
@click.option(
    "--prod",
    "env_name",
    flag_value="prod",
    help="Use production env (.env.prod.example).",
)
@click.option(
    "--all",
    "process_all",
    is_flag=True,
    help="Also process all features declared in pyproject.toml (only for --generate).",
)
def product_env(generate, merge, env_name, process_all):
    """
    Manage environment files for the active product.

    Examples:
        splent product:env --generate --dev
        splent product:env --generate --prod
        splent product:env --generate --all --dev
        splent product:env --merge --dev
    """
    workspace = str(context.workspace())
    product = context.require_app()

    if not env_name:
        click.secho("  You must specify --dev or --prod.", fg="red")
        raise SystemExit(1)

    product_path = os.path.join(workspace, product)
    docker_dir = os.path.join(product_path, "docker")
    py_path = os.path.join(product_path, "pyproject.toml")

    if not os.path.exists(py_path):
        click.secho(f"  pyproject.toml not found at {py_path}", fg="red")
        raise SystemExit(1)

    if not os.path.exists(docker_dir):
        click.secho(f"  docker directory not found at {docker_dir}", fg="red")
        raise SystemExit(1)

    if not (generate or merge):
        click.secho("  You must specify either --generate or --merge.", fg="red")
        raise SystemExit(1)

    # ── Generate mode ─────────────────────────────────────────────────────
    if generate:
        env_file = os.path.join(docker_dir, ".env")
        example_specific = os.path.join(docker_dir, f".env.{env_name}.example")
        example_generic = os.path.join(docker_dir, ".env.example")

        if os.path.exists(env_file):
            click.echo(
                click.style("  product ", dim=True)
                + click.style(".env exists, skipping", dim=True)
            )
        else:
            selected = next(
                (c for c in (example_specific, example_generic) if os.path.exists(c)),
                None,
            )
            if selected:
                shutil.copyfile(selected, env_file)
                click.echo(
                    click.style("  product ", dim=True)
                    + f".env created from {os.path.basename(selected)}"
                )
            else:
                click.secho(
                    f"  product  no .env template found in {docker_dir}", fg="yellow"
                )

        if not process_all:
            return

        # Process all declared features
        data = load_toml(py_path, what="pyproject.toml")

        features = read_features_from_data(data, env_name)
        if not features:
            click.echo(click.style("  No features declared.", dim=True))
            return

        created, skipped, no_template, failed = 0, 0, 0, 0
        for f_entry in features:
            base_name = unpinned(f_entry)
            returncode, output = _generate_feature_env(base_name, env_name)
            output = output.strip()
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            cleaned = "\n".join(lines)

            if returncode != 0:
                if "docker directory not found" in cleaned:
                    no_template += 1
                else:
                    failed += 1
                    click.secho(f"  {base_name}: {cleaned}", fg="red")
                continue
            if "No .env template" in cleaned:
                no_template += 1
            elif "Created" in cleaned:
                created += 1
                short = base_name.split("/")[-1] if "/" in base_name else base_name
                click.echo(f"  {click.style('  +', fg='green')}  {short} .env created")
            else:
                skipped += 1

        if failed:
            click.secho(f"  {created} created, {failed} failed", fg="red")
            # The caller (product:derive) must stop here rather than start
            # containers without the env files they read.
            raise SystemExit(1)
        return

    # ── Merge mode ────────────────────────────────────────────────────────
    if merge:
        # Imported here: product_build imports this module.
        from splent_cli.commands.product.product_build import (
            collect_feature_defaults,
            load_env_file_with_markers,
            port_offset,
            render_deploy_env,
        )

        # Locate product base env file
        candidates = [
            os.path.join(docker_dir, f".env.{env_name}.example"),
            os.path.join(docker_dir, ".env.example"),
            os.path.join(docker_dir, ".env"),
        ]
        base_env = next((c for c in candidates if os.path.exists(c)), None)

        if not base_env:
            click.secho(
                f"  No .env template found for {product} ({env_name})", fg="red"
            )
            raise SystemExit(1)

        # Each environment writes to its own file so a `--prod` merge never
        # clobbers the development `.env` (which the dev containers read via
        # env_file). dev → docker/.env, prod → deploy/.env, the deploy
        # bundle's own settings.
        if env_name == "prod":
            from splent_cli.commands.product.product_deploy import migrate_legacy_env
            from splent_cli.services import deploy_bundle

            migrate_legacy_env(product_path)
            target_env = deploy_bundle.env_file(product_path)
            os.makedirs(os.path.dirname(target_env), exist_ok=True)
        else:
            target_env = os.path.join(docker_dir, ".env")

        # Everything is read and merged in memory before the target is
        # touched, so a broken pyproject leaves the previous file as it was.
        data = load_toml(py_path, what="pyproject.toml")
        features = read_features_from_data(data, env_name)

        merged, tunable_keys = load_env_file_with_markers(base_env)

        # What the product's own env file states, captured before anything
        # is merged into it. These keys are the product's last word: nothing
        # declared in a pyproject, its own included, may quietly replace one.
        stated_by_the_product = set(merged)

        host_project_dir = os.getenv("SPLENT_HOST_PROJECT_DIR", workspace)

        feature_env_files = {}  # clean ref → the feature's .env
        for feature in features:
            clean_ref = compose.normalize_feature_ref(feature)
            docker_dir_f = compose.feature_docker_dir(workspace, clean_ref)

            candidates_f = [
                os.path.join(docker_dir_f, ".env"),
                os.path.join(docker_dir_f, f".env.{env_name}.example"),
                os.path.join(docker_dir_f, ".env.example"),
            ]
            base_f = next((c for c in candidates_f if os.path.exists(c)), None)
            if not base_f:
                continue

            target_f = os.path.join(docker_dir_f, ".env")
            if base_f != target_f:
                shutil.copyfile(base_f, target_f)

            # Resolve __FEATURE_HOST_DIR__ in the feature's own .env so that
            # docker compose (which reads this file) sees the real host path.
            container_feature_root = os.path.dirname(docker_dir_f)
            relative = os.path.relpath(container_feature_root, workspace)
            f_host_dir = os.path.join(host_project_dir, relative)

            with open(target_f, "r", encoding="utf-8") as fh:
                content = fh.read()
            if "__FEATURE_HOST_DIR__" in content:
                content = content.replace("__FEATURE_HOST_DIR__", f_host_dir)
                with open(target_f, "w", encoding="utf-8") as fh:
                    fh.write(content)

            feature_env_files[clean_ref] = target_f

        # ── What each side declares ──────────────────────────────────────
        #
        # A feature declares the variables it reads and their defaults; a
        # product declares the ones it decides differently. Same key on both
        # sides, because it is the same kind of statement made by two owners.
        #
        # This exists so a product's .env example can go back to being
        # infrastructure. Feature settings used to be copied into it, which
        # meant a product carried variables it had no opinion about, and a
        # feature with no container had nowhere to declare a default at all,
        # since .env.example lives under docker/.
        #
        # Precedence, weakest first:
        #   feature docker/.env           (a feature over what it requires,
        #   feature [tool.splent.config]   and otherwise the later one)
        #   product [tool.splent.config]
        #   product .env.<env>.example    (captured in stated_by_the_product)
        #
        # The feature layers come from collect_feature_defaults, which
        # product:build calls too, so dev and the deploy template agree.
        defaults = collect_feature_defaults(
            workspace, features, product, feature_env_files.get
        )
        tunable_keys |= defaults.tunable
        for key, value in defaults.values.items():
            if key not in stated_by_the_product:
                merged[key] = value
        port_adjusted = [
            p for p in defaults.port_adjusted if p[0] not in stated_by_the_product
        ]
        declared_by_features = [
            k for k in defaults.declared if k not in stated_by_the_product
        ]

        from splent_cli.utils.feature_params import product_params, read_features
        from splent_cli.utils.front import front_settings

        product_declared = _declared_config(
            py_path, product_params(workspace, data, env_name)
        )
        for key, value in product_declared.items():
            # Beats the feature's default, which is the point of writing it
            # here, and loses to the product's own env file, which is the
            # escape hatch for a setting an operator needs to force.
            if key in stated_by_the_product:
                continue
            merged[key] = value

        # What the server in front has to take, from what the features ask.
        merged.update(
            front_settings(read_features(workspace, features), merged, product_path)
        )

        # Always set SPLENT_ENV to match the current merge target
        merged["SPLENT_ENV"] = env_name

        # The network this product's containers meet on. Every compose file
        # resolves its network through ${SPLENT_NETWORK:-splent_network}, so
        # this line is what separates one product's containers from another's:
        # without it they share a bridge, share DNS aliases, and each product's
        # database answers to a name any sibling product can resolve. Set here
        # rather than left to each product's .env because it is derived, not a
        # choice, and a product that got it wrong would look fine until a
        # second product of the same line came up.
        merged["SPLENT_NETWORK"] = compose.network_name(product)

        # How many browsers the product's Chrome node runs at once, for the
        # UI audit: from this machine, unless the product says otherwise.
        from splent_cli.services import ui_audit

        if env_name != "prod":  # the grid is part of the development stack
            merged.setdefault(
                ui_audit.SESSIONS_VARIABLE, str(ui_audit.default_sessions())
            )

        # Replace __PRODUCT__ placeholder with the actual product name.
        # product_build imports this module, so the helper is imported here.
        from splent_cli.commands.product.product_build import (
            resolve_product_placeholders,
        )

        product_replaced = []
        for k, v in merged.items():
            if "__PRODUCT__" in v:
                merged[k] = resolve_product_placeholders(
                    v, product, prod=env_name == "prod"
                )
                product_replaced.append(k)

        if env_name == "prod":
            # deploy/.env is the operator's file: it holds the passwords and
            # the SECRET_KEY the running database was created with. The same
            # three-way merge product:deploy uses keeps every value the
            # operator set and takes every one the template changed.
            from splent_cli.commands.product.product_deploy import (
                ENV_DEPLOY_MODE,
                derived_keys,
                read_base,
                report_sync,
                sync_with_template,
                write_base,
            )

            template = dict(merged)
            if os.path.isfile(target_env):
                existing, _ = load_env_file_with_markers(target_env)
                sync = sync_with_template(
                    template,
                    tunable_keys,
                    existing,
                    base_vars=read_base(target_env),
                    derived=derived_keys(product),
                )
                merged = sync.env
                report_sync(sync, os.path.relpath(target_env, product_path))
                backup_file(target_env, mode=ENV_DEPLOY_MODE)
            atomic_write(
                target_env,
                render_deploy_env(merged, tunable_keys),
                dir_owner=True,
                mode=ENV_DEPLOY_MODE,
                force_mode=True,
            )
            write_base(target_env, template)
        else:
            atomic_write(
                target_env,
                "".join(env_line(k, v) for k, v in merged.items()),
            )

        # This process may hold the file's previous values, and what follows
        # in it (product:derive starting the stacks) must see the new ones.
        from splent_cli.utils.dynamic_imports import reload_product_env

        reload_product_env(target_env)

        if product_replaced:
            click.echo(
                click.style("  product  ", dim=True)
                + f"resolved __PRODUCT__ in {len(product_replaced)} variable(s) → {product}"
            )

        if declared_by_features:
            click.echo(
                click.style("  declared ", dim=True)
                + f"{len(declared_by_features)} default(s) from feature pyprojects"
            )
        if product_declared:
            click.echo(
                click.style("  product  ", dim=True)
                + f"{len(product_declared)} value(s) this product decides"
            )

        if port_adjusted:
            click.echo(
                click.style("  ports    ", dim=True)
                + f"adjusted {len(port_adjusted)} feature port(s) (+{port_offset(product)})"
            )

        click.echo(
            click.style("  merged   ", dim=True)
            + f"{len(feature_env_files)} feature .env file(s) into product .env"
        )
