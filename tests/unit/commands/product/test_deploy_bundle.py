"""The deploy bundle: a clone of the product, Docker, and nothing else.

A host clones the product's repository and runs, from deploy/,

    cp .env.example .env
    docker compose up -d

So the compose file names its own project, owns its network, pulls the image
a release published, refuses to start until the required settings are set,
and needs no path outside deploy/. The image builds from the product alone,
with the framework and the CLI pinned on PyPI.
"""

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner

from splent_cli.commands.product import product_build as build_module
from splent_cli.commands.product import product_deploy as deploy_module
from splent_cli.commands.product import product_release as release_module
from splent_cli.services import deploy_bundle

APP = "test_app"
IMAGE = "git.example.org/org/test_app:stable"


def _merged():
    """A merged deploy compose the way product:build had it before the bundle."""
    return {
        "services": {
            f"{APP}_web_deploy": {
                "image": f"{APP}:latest",
                "env_file": ["./.env.deploy"],
                "ports": ["${SPLENT_WEB_BIND_HOST:-0.0.0.0}:5123:5000"],
                "volumes": [
                    "uploads:/workspace/x",
                    "${SPLENT_HOST_DOCKER_DIR:-.}/.env.deploy:/workspace/test_app/docker/.env.deploy:ro",
                ],
                "networks": ["splent_network"],
            },
            f"{APP}_db_deploy": {
                "image": "mariadb:11.4",
                "env_file": ["./.env.deploy"],
                "ports": ["${SPLENT_DB_BIND_HOST:-0.0.0.0}:33123:3306"],
                "networks": ["splent_network"],
            },
            "splent_feature_autodeploy": {
                "build": {"context": "features/splent_feature_autodeploy"},
                "networks": ["splent_network"],
            },
        },
        "volumes": {"uploads": None},
        "networks": {
            "splent_network": {
                "external": True,
                "name": "${SPLENT_NETWORK:-splent_network}",
            }
        },
    }


class TestMakeSelfContained:
    def _bundle(self, **kw):
        kw.setdefault("image", IMAGE)
        kw.setdefault("build", None)
        kw.setdefault("required", ["SECRET_KEY", "MARIADB_PASSWORD"])
        return deploy_bundle.make_self_contained(_merged(), APP, **kw)

    def test_the_file_names_its_project_first(self):
        bundle = self._bundle()
        assert list(bundle)[0] == "name"
        assert bundle["name"] == f"{APP}_deploy"

    def test_no_network_has_to_exist_beforehand(self):
        bundle = self._bundle()
        assert "networks" not in bundle
        for svc in bundle["services"].values():
            assert "networks" not in svc

    def test_every_service_reads_the_bundles_env(self):
        services = self._bundle()["services"]
        assert services[f"{APP}_web_deploy"]["env_file"] == [".env"]
        assert services[f"{APP}_db_deploy"]["env_file"] == [".env"]

    def test_no_path_outside_the_bundle_is_mounted(self):
        web = self._bundle()["services"][f"{APP}_web_deploy"]
        assert web["volumes"] == ["uploads:/workspace/x"]

    def test_the_web_service_runs_the_published_image(self):
        web = self._bundle()["services"][f"{APP}_web_deploy"]
        assert web["image"] == "${SPLENT_IMAGE:-" + IMAGE + "}"
        assert "build" not in web

    def test_without_a_registry_it_builds_from_the_repository(self, monkeypatch):
        for var in build_module.FORGE_BUILD_ARG_VARS:
            monkeypatch.delenv(var, raising=False)
        web = self._bundle(image=f"{APP}:1.0.0", build=deploy_bundle.local_build(APP))[
            "services"
        ][f"{APP}_web_deploy"]
        assert web["image"] == "${SPLENT_IMAGE:-test_app:1.0.0}"
        # The forge is written even when the workspace leaves it to the
        # default, as the product's CI, which sets it, writes it.
        assert web["build"] == {
            "context": "..",
            "dockerfile": f"docker/Dockerfile.{APP}.prod",
            "args": {"SPLENT_FORGE_HOST": "git.splent.io"},
        }

    def test_compose_refuses_to_start_without_the_required_settings(self):
        bundle = self._bundle()
        assert list(bundle)[:2] == ["name", "x-required"]
        assert bundle["x-required"]["SECRET_KEY"] == (
            "${SECRET_KEY:?SECRET_KEY is required, set it in .env}"
        )
        assert "MARIADB_PASSWORD" in bundle["x-required"]

    def test_containers_take_their_values_from_env_file_only(self):
        """The checks never set a value: the shell cannot hand the web
        container one password and the database another."""
        for svc in self._bundle()["services"].values():
            assert "environment" not in svc or "SECRET_KEY" not in svc["environment"]

    def test_the_database_is_on_loopback_by_default(self):
        db = self._bundle()["services"][f"{APP}_db_deploy"]
        assert db["ports"] == [
            "${SPLENT_DB_BIND_HOST:-127.0.0.1}:${SPLENT_DB_PORT:-33123}:3306"
        ]

    def test_the_web_port_is_a_setting_with_the_old_port_as_default(self):
        web = self._bundle()["services"][f"{APP}_web_deploy"]
        assert web["ports"] == [
            "${SPLENT_WEB_BIND_HOST:-0.0.0.0}:${SPLENT_WEB_PORT:-5123}:5000"
        ]

    def test_docker_compose_accepts_it(self, tmp_path):
        """The real Compose, when the machine has one: config validates the file."""
        try:
            subprocess.run(
                ["docker", "compose", "version"], capture_output=True, check=True
            )
        except (OSError, subprocess.CalledProcessError):
            pytest.skip("no docker compose here")
        (tmp_path / "docker-compose.yml").write_text(
            yaml.safe_dump(self._bundle(), sort_keys=False)
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SECRET_KEY", "MARIADB_PASSWORD")
        }

        def config():
            return subprocess.run(
                ["docker", "compose", "config", "-q"],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                env=env,
            )

        (tmp_path / ".env").write_text("MARIADB_PASSWORD=y\n")
        missing = config()
        (tmp_path / ".env").write_text("SECRET_KEY=x\nMARIADB_PASSWORD=y\n")
        ok = config()

        assert missing.returncode != 0
        assert "SECRET_KEY is required" in missing.stderr
        assert ok.returncode == 0, ok.stderr


class TestReadme:
    def test_it_says_the_three_commands_and_what_is_required(self):
        text = deploy_bundle.readme(
            APP, image=IMAGE, published=True, required=["SECRET_KEY"]
        )
        assert "cp .env.example .env" in text
        assert "docker compose up -d" in text
        assert "- `SECRET_KEY`" in text
        assert "docker-compose.build.yml" in text
        assert "docker compose pull" in text

    def test_a_product_with_no_registry_builds_on_up(self):
        text = deploy_bundle.readme(APP, image=f"{APP}:1", published=False, required=[])
        assert "built from this repository" in text
        assert "docker compose up -d --build" in text


# ── product:build writes it ───────────────────────────────────────────────────


@pytest.fixture
def built(product_workspace, monkeypatch):
    """Run product:build --no-image on a product with a template and a feature secret."""
    docker = product_workspace / APP / "docker"
    (docker / ".env.prod.example").write_text(
        "SECRET_KEY=<SET>\nMARIADB_DATABASE=<SET>\nMARIADB_USER=<SET>\n"
        "MARIADB_PASSWORD=<SET>\nFLASK_APP=app\n"
    )
    (docker / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: {APP}:latest\n"
        "    env_file:\n      - ../deploy/.env\n"
        '    ports:\n      - "${SPLENT_WEB_BIND_HOST:-0.0.0.0}:5123:5000"\n'
    )
    monkeypatch.setattr(build_module, "_published_image", lambda *a: IMAGE)
    result = CliRunner(mix_stderr=False).invoke(
        build_module.product_build, ["--skip-preflight", "--no-image"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    return product_workspace / APP


class TestProductBuild:
    def test_the_bundle_is_written_in_deploy(self, built):
        bundle = built / "deploy"
        for name in (
            "docker-compose.yml",
            "docker-compose.build.yml",
            ".env.example",
            "README.md",
        ):
            assert (bundle / name).is_file(), name

    def test_the_build_override_never_pulls_the_name_it_builds(self, built):
        from splent_cli.utils import image_pins

        path = built / "deploy" / "docker-compose.build.yml"
        raw = yaml.safe_load(path.read_text())
        web = raw["services"][deploy_bundle.web_service(APP)]
        assert web["pull_policy"] == "build"
        assert not any(
            "pull_policy" in f
            for f in image_pins.compose_findings(raw, str(path.parent))
        )

    def test_secrets_are_empty_and_marked_required(self, built):
        lines = (built / "deploy" / ".env.example").read_text().splitlines()
        i = lines.index("SECRET_KEY=")
        assert deploy_bundle.is_required_marker(lines[i - 1])
        assert "MARIADB_PASSWORD=" in lines

    def test_database_names_are_filled_in(self, built):
        text = (built / "deploy" / ".env.example").read_text()
        assert f"MARIADB_DATABASE={APP}_db\n" in text
        assert f"MARIADB_USER={APP}_db_user\n" in text

    def test_the_image_to_run_is_a_live_setting(self, built):
        """The autodeploy agent reads it and has no default of its own."""
        text = (built / "deploy" / ".env.example").read_text()
        assert f"\nSPLENT_IMAGE={IMAGE}\n" in "\n" + text

    def test_the_compose_requires_what_the_example_leaves_empty(self, built):
        compose_data = yaml.safe_load(
            (built / "deploy" / "docker-compose.yml").read_text()
        )
        assert set(compose_data["x-required"]) == {"SECRET_KEY", "MARIADB_PASSWORD"}

    def test_the_framework_and_the_cli_are_pinned_in_pyproject(self, built):
        import tomllib

        runtime = tomllib.loads((built / "pyproject.toml").read_text())["tool"][
            "splent"
        ]["runtime"]
        assert runtime["splent_cli"] == build_module.cli_version()
        assert runtime["splent_framework"]
        assert runtime["gunicorn"] == ">=23,<24"
        assert not (built / "docker" / "requirements.prod.txt").exists()

    def test_the_table_comes_without_comments(self, built):
        text = (built / "pyproject.toml").read_text()
        assert "[tool.splent.runtime]" in text
        assert "#" not in text

    def test_the_old_docker_artifacts_go(self, product_workspace, monkeypatch):
        docker = product_workspace / APP / "docker"
        (docker / "docker-compose.deploy.yml").write_text("services: {}\n")
        (docker / ".env.deploy.example").write_text("A=1\n")
        (docker / ".env.deploy").write_text("SECRET_KEY=keep\n")
        (docker / "features" / "x").mkdir(parents=True)
        monkeypatch.setattr(build_module, "_published_image", lambda *a: None)
        result = CliRunner(mix_stderr=False).invoke(
            build_module.product_build, ["--skip-preflight", "--no-image"]
        )
        assert result.exit_code == 0, result.output
        assert not (docker / "docker-compose.deploy.yml").exists()
        assert not (docker / ".env.deploy.example").exists()
        assert not (docker / "features").exists()
        # The operator's settings are product:deploy's to move, never deleted.
        assert (docker / ".env.deploy").read_text() == "SECRET_KEY=keep\n"


class TestFrameworkVersion:
    def test_the_workspace_checkout_decides(self, tmp_path):
        fw = tmp_path / "splent_framework"
        fw.mkdir()
        (fw / "pyproject.toml").write_text(
            '[project]\nname = "splent_framework"\nversion = "9.8.7"\n'
        )
        assert build_module.framework_version(str(tmp_path)) == "9.8.7"

    def test_without_a_checkout_the_installed_source_decides(
        self, tmp_path, monkeypatch
    ):
        """A release run from a temporary workspace has no framework checkout;
        an editable install's stale metadata must not decide the pin."""
        from splent_cli.utils import running_version

        monkeypatch.setattr(running_version, "installed_version", lambda name: "1.31.0")
        assert build_module.framework_version(str(tmp_path)) == "1.31.0"


# ── product:deploy runs it ────────────────────────────────────────────────────


class TestLegacyMigration:
    def test_the_old_settings_move_with_their_values(self, tmp_path):
        product = tmp_path / APP
        (product / "docker").mkdir(parents=True)
        legacy = product / "docker" / ".env.deploy"
        legacy.write_text("SECRET_KEY=keep\n")
        os.chmod(legacy, 0o600)
        (product / "docker" / ".env.deploy.base").write_text("SECRET_KEY=<SET>\n")

        assert deploy_module.migrate_legacy_env(str(product)) is True

        target = product / "deploy" / ".env"
        assert target.read_text() == "SECRET_KEY=keep\n"
        assert oct(os.stat(target).st_mode & 0o777) == oct(0o600)
        assert (product / "deploy" / ".env.base").is_file()
        # A docker-compose.prod.yml that still names the old file finds it.
        assert legacy.is_symlink()
        assert legacy.read_text() == "SECRET_KEY=keep\n"

    def test_nothing_moves_when_the_bundle_has_its_own(self, tmp_path):
        product = tmp_path / APP
        (product / "docker").mkdir(parents=True)
        (product / "deploy").mkdir()
        (product / "docker" / ".env.deploy").write_text("A=old\n")
        (product / "deploy" / ".env").write_text("A=new\n")
        assert deploy_module.migrate_legacy_env(str(product)) is False
        assert (product / "deploy" / ".env").read_text() == "A=new\n"


class TestRequiredKeys:
    def test_the_marker_names_the_next_key(self, tmp_path):
        example = tmp_path / ".env.example"
        example.write_text(
            f"{deploy_bundle.REQUIRED_COMMENT}\nSECRET_KEY=\nFLASK_APP=app\n"
            "# a comment\nOTHER=\n"
        )
        assert deploy_module.required_keys(str(example)) == {"SECRET_KEY"}

    def test_empty_and_required_is_unset(self):
        assert deploy_module.is_unset("K", "", {"K"})
        assert deploy_module.is_unset("K", "<SET>", set())
        assert not deploy_module.is_unset("K", "", set())
        assert not deploy_module.is_unset("K", "v", {"K"})

    def test_an_operator_value_survives_a_required_key(self):
        sync = deploy_module.sync_with_template(
            {"SECRET_KEY": ""},
            set(),
            {"SECRET_KEY": "mine"},
            base_vars={"SECRET_KEY": ""},
            required={"SECRET_KEY"},
        )
        assert sync.env["SECRET_KEY"] == "mine"


def _deploy_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_HOST_PROJECT_DIR", raising=False)
    product = tmp_path / APP
    (product / "docker").mkdir(parents=True)
    (product / "deploy").mkdir()
    (product / "deploy" / ".env.example").write_text(
        f"{deploy_bundle.REQUIRED_COMMENT}\nMAIL_PASSWORD=\nSPLENT_IMAGE={IMAGE}\n"
    )
    (product / "deploy" / "docker-compose.yml").write_text(
        f"services:\n  {APP}_web_deploy:\n    image: x\n"
    )
    return product


class TestComposeEnvironment:
    def test_the_deploy_settings_come_from_the_file_not_the_shell(
        self, tmp_path, monkeypatch
    ):
        """The CLI has the development .env loaded. Its database password
        reached the web container while the database got the production one."""
        env_file = tmp_path / ".env"
        env_file.write_text("MARIADB_PASSWORD=prod\nSECRET_KEY=s\n")
        monkeypatch.setenv("MARIADB_PASSWORD", "dev")
        monkeypatch.setenv("UNRELATED", "kept")
        monkeypatch.delenv("SPLENT_HOST_PROJECT_DIR", raising=False)

        env = deploy_module.compose_environment(str(tmp_path), APP, (str(env_file),))

        assert "MARIADB_PASSWORD" not in env
        assert env["UNRELATED"] == "kept"

    def test_image_is_the_one_variable_put_back(self, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text("SPLENT_IMAGE=registry/x:stable\n")
        monkeypatch.setenv("SPLENT_IMAGE", "stale")

        env = deploy_module.compose_environment(
            str(tmp_path), APP, (str(env_file),), image="x:latest"
        )

        assert env["SPLENT_IMAGE"] == "x:latest"


class TestProductDeploy:
    def _run(self, args, fake):
        with (
            patch.object(deploy_module, "require_docker"),
            patch(
                "splent_cli.commands.product.product_derive._extract_host_ports",
                return_value=[],
            ),
            patch.object(deploy_module.subprocess, "run", side_effect=fake),
        ):
            return CliRunner(mix_stderr=False).invoke(
                deploy_module.product_deploy, args
            )

    def test_ci_generates_a_required_secret(self, tmp_path, monkeypatch):
        product = _deploy_ready(tmp_path, monkeypatch)
        fake = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

        result = self._run(["--ci"], fake)

        assert result.exit_code == 0, result.output + result.stderr
        written = (product / "deploy" / ".env").read_text()
        line = next(
            ln for ln in written.splitlines() if ln.startswith("MAIL_PASSWORD=")
        )
        assert len(line.split("=", 1)[1]) > 16

    def test_compose_runs_in_the_bundle(self, tmp_path, monkeypatch):
        product = _deploy_ready(tmp_path, monkeypatch)
        fake = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

        self._run(["--ci"], fake)

        up = next(c.args[0] for c in fake.call_args_list if "up" in c.args[0])
        assert up[up.index("--project-directory") + 1] == str(product / "deploy")
        assert up[up.index("-f") + 1] == str(product / "deploy" / "docker-compose.yml")
        assert up[up.index("--env-file") + 1] == str(product / "deploy" / ".env")

    def test_image_overrides_the_setting_without_touching_it(
        self, tmp_path, monkeypatch
    ):
        product = _deploy_ready(tmp_path, monkeypatch)
        fake = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

        self._run(["--ci", "--image", f"{APP}:latest"], fake)

        up = next(c for c in fake.call_args_list if "up" in c.args[0])
        assert up.kwargs["env"]["SPLENT_IMAGE"] == f"{APP}:latest"
        assert f"SPLENT_IMAGE={IMAGE}" in (product / "deploy" / ".env").read_text()
        # A local image is not pulled.
        assert not any("pull" in c.args[0] for c in fake.call_args_list)


# ── product:release refuses what a clone could not deploy ─────────────────────


class TestReleaseGuard:
    def _guard(self, tmp_path, monkeypatch, **overrides):
        product = tmp_path / APP
        product.mkdir()
        (product / "pyproject.toml").write_text(
            f'[project]\nname = "{APP}"\nversion = "1.0.0"\n[tool.splent]\nfeatures = []\n'
        )
        subprocess.run(["git", "init", "-q"], cwd=product, check=True)
        monkeypatch.setattr(
            "splent_cli.services.preflight.run_preflight",
            overrides.get("preflight", lambda **kw: True),
        )
        monkeypatch.setattr(
            release_module,
            "unpublished_runtime_pins",
            overrides.get("unpublished", lambda ws: []),
        )
        return lambda: release_module._guard_deployable(
            str(tmp_path), APP, str(product)
        )

    def test_a_clean_product_passes(self, tmp_path, monkeypatch):
        self._guard(tmp_path, monkeypatch)()

    def test_a_product_that_does_not_validate_is_refused(
        self, tmp_path, monkeypatch, capsys
    ):
        guard = self._guard(tmp_path, monkeypatch, preflight=lambda **kw: False)
        with pytest.raises(SystemExit):
            guard()

    def test_an_unpublished_framework_is_refused(self, tmp_path, monkeypatch):
        guard = self._guard(
            tmp_path, monkeypatch, unpublished=lambda ws: ["splent_framework==9.9.9"]
        )
        with pytest.raises(SystemExit):
            guard()

    def test_an_ignored_bundle_is_refused(self, tmp_path, monkeypatch):
        guard = self._guard(tmp_path, monkeypatch)
        (tmp_path / APP / ".gitignore").write_text("docker/spl/\n")
        with pytest.raises(SystemExit):
            guard()

    def test_a_dockerfile_from_an_older_cli_is_refused(
        self, tmp_path, monkeypatch, capsys
    ):
        guard = self._guard(tmp_path, monkeypatch)
        docker = tmp_path / APP / "docker"
        docker.mkdir()
        (docker / f"Dockerfile.{APP}.prod").write_text(
            "RUN pip install -r test_app/docker/requirements.prod.txt\n"
        )
        with pytest.raises(SystemExit):
            guard()
        assert f"splent product:sync-template {APP} --docker" in capsys.readouterr().out

    def test_a_floating_image_is_said_and_not_refused(
        self, tmp_path, monkeypatch, capsys
    ):
        guard = self._guard(tmp_path, monkeypatch)
        docker = tmp_path / APP / "docker"
        docker.mkdir()
        (docker / "docker-compose.prod.yml").write_text(
            f"services:\n  web:\n    image: {APP}:latest\n"
            "  cache:\n    image: redis:7.4\n"
        )
        guard()
        out = capsys.readouterr().out
        assert "not reproducible" in out
        assert "cache: redis:7.4 (tag 7.4 without a digest)" in out
        assert f"{APP}:latest" not in out


class TestWhichImageTheBundleRuns:
    """A product runs the published image only once a release published one."""

    def _repo(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        product = tmp_path / APP
        product.mkdir()
        (product / "pyproject.toml").write_text(f'[project]\nname = "{APP}"\n')
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q"], cwd=product, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", f"git@git.example.org:org/{APP}.git"],
            cwd=product,
            check=True,
        )
        subprocess.run(
            [*git, "commit", "-q", "--allow-empty", "-m", "x"], cwd=product, check=True
        )
        return product

    def test_never_released_builds_from_the_repository(self, tmp_path, monkeypatch):
        product = self._repo(tmp_path, monkeypatch)
        assert build_module._published_image(APP, str(product)) is None

    def test_released_runs_the_stable_channel(self, tmp_path, monkeypatch):
        product = self._repo(tmp_path, monkeypatch)
        subprocess.run(["git", "tag", "v0.1.0"], cwd=product, check=True)
        assert build_module._published_image(APP, str(product)) == (
            f"git.example.org/org/{APP}:stable"
        )

    def test_the_first_release_says_so_itself(self, tmp_path, monkeypatch):
        product = self._repo(tmp_path, monkeypatch)
        assert build_module._published_image(APP, str(product), released=True) == (
            f"git.example.org/org/{APP}:stable"
        )


class TestReviewFixes:
    def test_a_bare_database_port_goes_to_loopback(self):
        merged = _merged()
        merged["services"][f"{APP}_db_deploy"]["ports"] = ["33060:3306"]
        db = deploy_bundle.make_self_contained(
            merged, APP, image=IMAGE, build=None, required=[]
        )["services"][f"{APP}_db_deploy"]
        assert db["ports"] == [
            "${SPLENT_DB_BIND_HOST:-127.0.0.1}:${SPLENT_DB_PORT:-33060}:3306"
        ]

    def test_an_image_the_product_chose_is_left_alone(self):
        merged = _merged()
        merged["services"][f"{APP}_web_deploy"]["image"] = "mine/custom:1"
        web = deploy_bundle.make_self_contained(
            merged, APP, image=IMAGE, build=None, required=[]
        )["services"][f"{APP}_web_deploy"]
        assert web["image"] == "mine/custom:1"

    def test_only_a_choosable_secret_is_told_to_be_random(self):
        assert "openssl" in deploy_bundle.required_comment("SECRET_KEY")
        assert "openssl" in deploy_bundle.required_comment("MARIADB_PASSWORD")
        assert "openssl" not in deploy_bundle.required_comment("UVLHUB_API_KEY")
        assert deploy_bundle.is_required_marker(
            deploy_bundle.required_comment("UVLHUB_API_KEY")
        )

    def test_inspection_works_without_the_secrets(self, tmp_path):
        compose_file = tmp_path / "docker-compose.yml"
        compose_file.write_text(
            yaml.safe_dump(
                deploy_bundle.make_self_contained(
                    _merged(), APP, image=IMAGE, build=None, required=["SECRET_KEY"]
                )
            )
        )
        env = deploy_bundle.inspection_env(str(compose_file), {"SECRET_KEY": "real"})
        assert env["SECRET_KEY"] == "real"
        env = deploy_bundle.inspection_env(str(compose_file), {})
        assert env["SECRET_KEY"] == deploy_bundle.INSPECTION_PLACEHOLDER

    def test_a_local_build_uses_the_workspace_forge(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        assert deploy_bundle.local_build(APP)["args"] == {
            "SPLENT_FORGE_HOST": "git.example.org"
        }

    def test_the_default_forge_is_written_the_same_spelled_out_or_not(
        self, monkeypatch
    ):
        """A product's CI sets SPLENT_FORGE_HOST=git.splent.io and the workspace
        leaves it empty: the bundle the workspace wrote lacked the build
        arguments, and the CI's check that it is current failed until the
        variable was passed by hand."""
        for var in build_module.FORGE_BUILD_ARG_VARS:
            monkeypatch.delenv(var, raising=False)
        default = deploy_bundle.local_build(APP)
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.splent.io")
        monkeypatch.setenv("SPLENT_FORGE_SSH_HOST", "git.splent.io")
        monkeypatch.setenv("SPLENT_FORGE_SSH_PORT", "443")
        monkeypatch.setenv("SPLENT_FORGE_API", "https://git.splent.io/api/v1/")
        assert deploy_bundle.local_build(APP) == default
        assert default["args"] == {"SPLENT_FORGE_HOST": "git.splent.io"}

    def test_what_differs_from_the_hosts_defaults_is_written(self, monkeypatch):
        monkeypatch.setenv("SPLENT_FORGE_HOST", "git.example.org")
        monkeypatch.setenv("SPLENT_FORGE_SSH_HOST", "ssh.example.org")
        monkeypatch.setenv("SPLENT_FORGE_SSH_PORT", "2222")
        monkeypatch.setenv("SPLENT_FORGE_API", "https://api.example.org/v1")
        assert deploy_bundle.local_build(APP)["args"] == {
            "SPLENT_FORGE_HOST": "git.example.org",
            "SPLENT_FORGE_SSH_HOST": "ssh.example.org",
            "SPLENT_FORGE_SSH_PORT": "2222",
            "SPLENT_FORGE_API": "https://api.example.org/v1",
        }


class TestExportCommit:
    def test_only_what_the_commit_holds(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "tracked.txt").write_text("committed\n")
        subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True)
        (repo / "tracked.txt").write_text("changed, not committed\n")
        (repo / "splent.manifest.json").write_text("{}\n")
        out = tmp_path / "out"
        out.mkdir()

        build_module.export_commit(str(repo), str(out))

        assert sorted(p.name for p in out.iterdir()) == ["tracked.txt"]
        assert (out / "tracked.txt").read_text() == "committed\n"


class TestTheAppDoesNotRunAsRoot:
    def _dockerfile(self):
        from splent_cli.utils.template_drift import product_ctx, render_template

        return render_template("product/product_Dockerfile.prod.j2", product_ctx(APP))

    def _entrypoint(self):
        from splent_cli.utils.template_drift import product_ctx, render_template

        return render_template(
            "product/product_entrypoint.prod.sh.j2", product_ctx(APP)
        )

    def test_the_image_has_an_unprivileged_user_owning_the_app(self):
        text = self._dockerfile()
        assert "useradd --system --uid 10001 --gid splent" in text
        assert (
            "COPY --from=builder --chown=splent:splent /workspace/ /workspace/" in text
        )

    def test_the_entrypoint_hands_the_volumes_over_and_drops_root(self):
        text = self._entrypoint()
        assert "/proc/self/mountinfo" in text
        assert 'find "$mount_point" ! -user "$APP_USER" -exec chown' in text
        drop = 'exec setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups'
        assert drop in text
        # Nothing of the startup runs before the drop.
        assert text.index(drop) < text.index("run_step ")


class TestTheLock:
    FREEZE = (
        "alembic==1.20.0\n"
        "Flask==3.1.0\n"
        "splent-cli==1.31.0\n"
        "splent_feature_auth==1.19.2\n"
        "splent_framework==1.18.1\n"
        "test-app==1.0.0\n"
        "splent_feature_x @ git+https://git.example.org/org/x@v1\n"
        "-e /workspace/something\n"
    )

    def test_it_pins_third_party_packages_only(self):
        text = build_module.lock_text(self.FREEZE, APP)
        pins = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
        assert pins == ["alembic==1.20.0", "Flask==3.1.0"]

    def test_a_product_with_no_lock_gets_an_empty_one(self, tmp_path):
        path = build_module.ensure_lock(str(tmp_path))
        assert open(path).read() == build_module.LOCK_HEADER

    def test_the_dockerfile_applies_it_to_every_pip_install(self):
        from splent_cli.utils.template_drift import product_ctx, render_template

        text = render_template("product/product_Dockerfile.prod.j2", product_ctx(APP))
        constraint = "ENV PIP_CONSTRAINT=/tmp/constraints.txt"
        assert constraint in text
        lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        installs = [
            n
            for n, ln in enumerate(lines)
            if "pip install" in ln or "feature:pip-install" in ln
        ]
        assert len(installs) == 4
        assert all(lines.index(constraint) < n for n in installs)

    def test_a_fresh_resolution_builds_the_build_stage_without_it(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            build_module.subprocess, "run", lambda cmd, **kw: calls.append(cmd)
        )
        monkeypatch.setattr(build_module, "write_lock_from_image", lambda *a: 3)

        assert build_module.resolve_lock(APP, "/ws", "/ws/test_app/docker") == 3

        cmd = calls[0]
        assert cmd[cmd.index("--target") + 1] == "builder"
        assert "SPLENT_FRESH_LOCK=1" in cmd

    def test_the_release_resolves_it_before_its_commit(self, monkeypatch, tmp_path):
        bundle = build_module.DeployArtifacts(
            version="1", image="x", published=True, paths=["docker/requirements.lock"]
        )
        order = []
        monkeypatch.setattr(
            release_module, "write_deploy_artifacts", lambda *a, **k: bundle
        )
        monkeypatch.setattr(release_module, "require_docker", lambda: None)
        monkeypatch.setattr(
            release_module, "resolve_lock", lambda *a: order.append("lock") or 3
        )
        monkeypatch.setattr(
            release_module.subprocess,
            "run",
            lambda cmd, **kw: order.append(" ".join(cmd[:2])),
        )
        product = tmp_path / APP
        product.mkdir()
        (product / "pyproject.toml").write_text('[project]\nname = "test_app"\n')

        release_module.write_release_artifacts(str(tmp_path), APP, str(product))

        assert order == ["lock", "git add"]
        assert "docker/requirements.lock" in release_module.RELEASE_ARTIFACTS


class TestRuntimeTable:
    PYPROJECT = (
        '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
        "[tool.splent]\n"
        "# kept\n"
        'features = ["splent-io/splent_feature_auth@v1.0.0"]\n'
    )

    def _pins(self, monkeypatch, framework="1.18.1", cli="1.33.0"):
        monkeypatch.setattr(build_module, "framework_version", lambda ws: framework)
        monkeypatch.setattr(build_module, "cli_version", lambda: cli)

    def test_it_is_added_without_comments_and_nothing_else_moves(
        self, tmp_path, monkeypatch
    ):
        self._pins(monkeypatch)
        path = tmp_path / "pyproject.toml"
        path.write_text(self.PYPROJECT)

        build_module.write_runtime_pins(str(path), str(tmp_path))

        text = path.read_text()
        assert text.startswith(self.PYPROJECT)
        assert text.count("#") == self.PYPROJECT.count("#")
        assert (
            "\n[tool.splent.runtime]\n"
            + 'splent_framework = "1.18.1"\n'
            + 'splent_cli = "1.33.0"\n'
            + 'gunicorn = ">=23,<24"\n'
        ) in text

    def test_an_unchanged_build_does_not_write(self, tmp_path, monkeypatch):
        self._pins(monkeypatch)
        path = tmp_path / "pyproject.toml"
        path.write_text(self.PYPROJECT)
        build_module.write_runtime_pins(str(path), str(tmp_path))
        first = path.read_text()

        assert build_module.write_runtime_pins(str(path), str(tmp_path)) is None
        assert path.read_text() == first

    def test_a_new_cli_moves_only_its_pin(self, tmp_path, monkeypatch):
        self._pins(monkeypatch)
        path = tmp_path / "pyproject.toml"
        path.write_text(self.PYPROJECT)
        build_module.write_runtime_pins(str(path), str(tmp_path))
        text = path.read_text().replace(
            'gunicorn = ">=23,<24"', 'gunicorn = "==23.0.0"'
        )
        path.write_text(text)

        self._pins(monkeypatch, cli="1.34.0")
        build_module.write_runtime_pins(str(path), str(tmp_path))

        after = path.read_text()
        assert after == text.replace('splent_cli = "1.33.0"', 'splent_cli = "1.34.0"')

    def test_a_product_of_a_line_takes_the_versions_of_the_line(
        self, tmp_path, monkeypatch
    ):
        # A CLI newer than the line's wrote the whole line into the product,
        # which then kept those versions whatever the line said next.
        self._pins(monkeypatch, cli="1.34.0")
        path = tmp_path / "pyproject.toml"
        text = (
            '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
            '[tool.splent]\nline = "demo_spl@1.0.0"\nselect = ["auth"]\n'
        )
        path.write_text(text)
        (tmp_path / "splent.line.toml").write_text(
            '[line]\nname = "demo_spl"\nversion = "1.0.0"\n\n'
            '[model]\nfile = "demo_spl.uvl"\n\n'
            '[runtime]\nsplent_framework = "1.18.0"\nsplent_cli = "1.33.0"\n\n'
            '[features.auth]\npackage = "splent_io/splent_feature_auth"\n'
            'version = "v1.0.0"\n'
        )

        assert build_module.write_runtime_pins(str(path), str(tmp_path)) is None
        assert path.read_text() == text

    def test_the_current_dockerfile_is_not_stale(self, tmp_path):
        template = (
            Path(build_module.__file__).parents[2]
            / "templates"
            / "product"
            / "product_Dockerfile.prod.j2"
        )
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text(template.read_text())
        assert build_module.stale_dockerfile(str(dockerfile)) is None

    def test_older_dockerfiles_are_stale(self, tmp_path):
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text("COPY splent_framework/ splent_framework/\n")
        assert "workspace" in build_module.stale_dockerfile(str(dockerfile))
        dockerfile.write_text("RUN pip install -r app/docker/requirements.prod.txt\n")
        assert "[tool.splent.runtime]" in build_module.stale_dockerfile(str(dockerfile))
        assert build_module.stale_dockerfile(str(tmp_path / "missing")) is None

    def test_entries_read_as_pip_requirements(self):
        assert (
            build_module.runtime_requirement("splent_cli", "1.33.0")
            == "splent_cli==1.33.0"
        )
        assert (
            build_module.runtime_requirement("gunicorn", ">=23,<24")
            == "gunicorn>=23,<24"
        )
