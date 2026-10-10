"""The production image carries no environment file.

Dockerfile.<product>.prod builds with the whole workspace as context and
COPYs <product>/, so without a filter the dev docker/.env (database, mail and
captcha secrets) and, on a host that already deployed, docker/.env.deploy
(the production SECRET_KEY) were baked into the image that product:release
pushes to a public registry.

BuildKit reads docker/Dockerfile.<product>.prod.dockerignore INSTEAD of the
workspace .dockerignore, so the generated file must also repeat every
exclusion of the workspace one, or the context grows back to several GB.
"""

import re
from pathlib import Path

import pytest
from click.testing import CliRunner

import splent_cli
from splent_cli.utils.template_drift import (
    PRODUCT_GROUPS,
    product_ctx,
    render_template,
    resolve_product_rel,
)
from tests.conftest import make_spl_working_copy

# Imported at module level: importing the command loads the workspace .env,
# and doing it inside the test would select a product after the workspace
# fixture cleared SPLENT_APP.
from splent_cli.commands.product.product_create import make_product  # noqa: E402

TEMPLATE = "product/product_Dockerfile.prod.dockerignore.j2"
TEMPLATES_DIR = Path(splent_cli.__file__).parent / "templates"

# Every exclusion of the workspace .dockerignore (which lives outside every
# repository, so it is spelled out here).
ROOT_EXCLUSIONS = [
    "**/.git",
    "**/node_modules",
    "**/__pycache__",
    "**/.pytest_cache",
    "**/.ruff_cache",
    "**/*.pyc",
    ".release_venv",
    ".splent_cache",
    ".drafts",
    "*.sql",
    "*.sql.gz",
    "*.tar.gz",
    "*.log",
    "*/archive",
    "*/protected_uploads",
    "*/src/*/static/uploads",
    "splent_cli/pre_restore_*.sql",
    "*/migration",
]


# ---------------------------------------------------------------------------
# A small .dockerignore evaluator with Docker's rules: patterns are anchored
# at the context root, "**" spans any number of path segments, "*" stays in
# one segment, an excluded directory excludes everything under it, and the
# last matching line wins ("!" re-includes).
# ---------------------------------------------------------------------------


def _pattern_regex(pattern: str) -> re.Pattern:
    out = ""
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
            continue
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
            continue
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        else:
            out += re.escape(c)
        i += 1
    return re.compile(out + r"\Z")


def _rules(text: str) -> list[tuple[bool, re.Pattern]]:
    rules = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        rules.append((negate, _pattern_regex(line.lstrip("!").strip("/"))))
    return rules


def _excluded(rules, path: str) -> bool:
    parts = path.split("/")
    prefixes = ["/".join(parts[: n + 1]) for n in range(len(parts))]
    excluded = False
    for negate, rx in rules:
        if any(rx.match(p) for p in prefixes):
            excluded = not negate
    return excluded


@pytest.fixture
def rendered():
    return render_template(TEMPLATE, product_ctx("probe_app"))


def _lines(text: str) -> list[str]:
    return [
        ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")
    ]


# ---------------------------------------------------------------------------
# The template
# ---------------------------------------------------------------------------


class TestTheProdDockerignoreTemplate:
    def test_it_excludes_the_env_files(self, rendered):
        lines = _lines(rendered)
        assert "**/.env" in lines
        assert "**/.env.deploy" in lines
        assert "**/.env.*" in lines

    def test_it_keeps_the_example_templates(self, rendered):
        lines = _lines(rendered)
        assert "!*/docker/.env.example" in lines
        assert "!*/docker/.env.*.example" in lines

    @pytest.mark.parametrize("pattern", ROOT_EXCLUSIONS)
    def test_it_repeats_every_workspace_exclusion(self, rendered, pattern):
        assert pattern in _lines(rendered)

    @pytest.mark.parametrize(
        "path",
        [
            "probe_app/docker/.env",
            "probe_app/docker/.env.deploy",
            "probe_app/docker/.env.deploy.bak",
            "probe_app/docker/.env.local",
            "splent_framework/.env",
            "probe_app/node_modules/webpack/index.js",
            "probe_app/.git/config",
            "probe_app/protected_uploads/cv.pdf",
            "probe_app/archive/2019/index.html",
            "probe_app/src/probe_app/static/uploads/a.png",
            "probe_app/migration/wp.xml",
            ".splent_cache/features/x/pyproject.toml",
            "dump.sql",
            # Logs and backups left next to the product, and the template
            # product:deploy records beside .env.deploy.
            "probe_app/build.log",
            "probe_app/pyproject.toml.bak",
            "probe_app/pyproject.toml.bak.2026-10-09",
            "probe_app/docker/.env.deploy.base",
        ],
    )
    def test_secrets_and_bulk_stay_out_of_the_context(self, rendered, path):
        assert _excluded(_rules(rendered), path), path

    @pytest.mark.parametrize(
        "path",
        [
            "probe_app/pyproject.toml",
            "probe_app/package.json",
            "probe_app/src/probe_app/__init__.py",
            "probe_app/entrypoints/entrypoint.prod.sh",
            "probe_app/scripts/05_1_start_app_prod.sh",
            # The framework reads the refinement contracts and the UVL in prod.
            "probe_app/splent.contracts.json",
            "probe_app/uvl/probe_spl.uvl",
            "probe_app/docker/.env.example",
            "probe_app/docker/.env.prod.example",
            "probe_app/docker/.env.deploy.example",
            "probe_app/docker/docker-compose.prod.yml",
            "splent_framework/pyproject.toml",
            "splent_framework/src/splent_framework/__init__.py",
        ],
    )
    def test_what_the_image_needs_stays_in(self, rendered, path):
        assert not _excluded(_rules(rendered), path), path


# ---------------------------------------------------------------------------
# Delivery: product:create writes it, product:sync-template brings it
# ---------------------------------------------------------------------------


class TestDelivery:
    def test_template_drift_lists_it_in_the_docker_group(self):
        docker = PRODUCT_GROUPS["docker"]
        assert docker.get("docker/Dockerfile.{name}.prod.dockerignore") == TEMPLATE
        assert (
            resolve_product_rel("docker/Dockerfile.{name}.prod.dockerignore", "x")
            == "docker/Dockerfile.x.prod.dockerignore"
        )
        assert (TEMPLATES_DIR / TEMPLATE).is_file()

    def test_product_create_writes_it(self, workspace):
        make_spl_working_copy(workspace, "demo_spl", "features\n  Root\n")
        result = CliRunner(mix_stderr=False).invoke(
            make_product, ["probe_app", "--spl", "demo_spl"]
        )

        assert result.exit_code == 0, result.stderr
        ignore = workspace / "probe_app/docker/Dockerfile.probe_app.prod.dockerignore"
        assert ignore.is_file()
        rules = _rules(ignore.read_text())
        assert _excluded(rules, "probe_app/docker/.env")
        assert _excluded(rules, "probe_app/docker/.env.deploy")
        assert not _excluded(rules, "probe_app/docker/.env.prod.example")

    def test_sync_template_brings_it_to_an_existing_product(self, workspace):
        from splent_cli.commands.product.product_sync_template import (
            product_sync_template,
        )

        product = workspace / "old_app"
        (product / "docker").mkdir(parents=True)
        (product / "pyproject.toml").write_text(
            '[project]\nname = "old_app"\n\n[tool.splent]\ncli_version = "1.0.0"\n'
        )

        result = CliRunner(mix_stderr=False).invoke(
            product_sync_template, ["old_app", "--docker", "--yes"]
        )

        assert result.exit_code == 0, result.output
        ignore = product / "docker/Dockerfile.old_app.prod.dockerignore"
        assert ignore.is_file()
        assert "**/.env.*" in _lines(ignore.read_text())


class TestSecondLayerInTheDockerfile:
    """The classic builder (DOCKER_BUILDKIT=0, or a Docker without BuildKit)
    ignores Dockerfile.<product>.prod.dockerignore and sends docker/.env in
    the context. Only the runtime stage is pushed, and it copies /workspace
    from the builder, so deleting the files in the builder keeps them out of
    the published image either way."""

    def _dockerfile(self):
        return render_template(
            "product/product_Dockerfile.prod.j2", product_ctx("probe_app")
        )

    def _instructions(self):
        """The Dockerfile's instructions, continuation lines joined."""
        joined = self._dockerfile().replace("\\\n", " ")
        return [ln.strip() for ln in joined.splitlines() if ln.strip()]

    def _env_delete(self):
        runs = [
            ln
            for ln in self._instructions()
            if ln.startswith("RUN ") and "-name '.env*'" in ln
        ]
        assert len(runs) == 1, runs
        return runs[0]

    def test_the_builder_deletes_the_env_files_before_the_runtime_copy(self):
        instructions = self._instructions()
        delete = self._env_delete()

        assert "probe_app/docker" in delete
        assert instructions.index(delete) < instructions.index(
            "COPY --from=builder /workspace/ /workspace/"
        )
        assert instructions.index(delete) > instructions.index(
            "COPY probe_app/ probe_app/"
        )

    def test_the_delete_spares_the_examples(self, tmp_path):
        import subprocess

        docker = tmp_path / "probe_app" / "docker"
        docker.mkdir(parents=True)
        names = (".env", ".env.deploy", ".env.local", ".env.prod.example", "x.yml")
        for name in names:
            (docker / name).write_text("K=V\n")

        script = self._env_delete()[len("RUN ") :]
        subprocess.run(["sh", "-c", script], cwd=tmp_path, check=True)

        assert sorted(p.name for p in docker.iterdir()) == [
            ".env.prod.example",
            "x.yml",
        ]
