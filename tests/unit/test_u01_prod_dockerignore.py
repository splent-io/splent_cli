"""The production image carries no environment file, and nothing outside the product.

Dockerfile.<product>.prod builds with the product's own repository as its
only context. Without a filter the dev docker/.env (database, mail and captcha
secrets), the operator's deploy/.env (the production SECRET_KEY) and the
development links in features/ would reach the image that product:release
pushes to a registry.

BuildKit reads docker/Dockerfile.<product>.prod.dockerignore, next to the
Dockerfile, with paths relative to the context root, the product.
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

PRODUCT_EXCLUSIONS = [
    "**/.git",
    "**/node_modules",
    "**/__pycache__",
    "**/.pytest_cache",
    "**/.ruff_cache",
    "**/*.pyc",
    "features",
    ".splent",
    "deploy",
    "**/*.log",
    "*.sql",
    "*.sql.gz",
    "*.tar.gz",
    "archive",
    "protected_uploads",
    "src/*/static/uploads",
    "migration",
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
        assert "**/.env.*" in lines

    def test_it_keeps_the_example_templates(self, rendered):
        lines = _lines(rendered)
        assert "!docker/.env.example" in lines
        assert "!docker/.env.*.example" in lines

    @pytest.mark.parametrize("pattern", PRODUCT_EXCLUSIONS)
    def test_it_lists_every_exclusion(self, rendered, pattern):
        assert pattern in _lines(rendered)

    @pytest.mark.parametrize(
        "path",
        [
            "docker/.env",
            "docker/.env.deploy",
            "docker/.env.deploy.bak",
            "docker/.env.local",
            # The operator's settings and everything else the bundle holds.
            "deploy/.env",
            "deploy/.env.base",
            "deploy/docker-compose.yml",
            # Development links into a workspace cache, and local CLI state.
            "features/splent_io/splent_feature_auth/pyproject.toml",
            ".splent/logs/entrypoint.log",
            "node_modules/webpack/index.js",
            ".git/config",
            "protected_uploads/cv.pdf",
            "archive/2019/index.html",
            "src/probe_app/static/uploads/a.png",
            "migration/wp.xml",
            "dump.sql",
            "build.log",
            "pyproject.toml.bak",
            "pyproject.toml.bak.2026-10-09",
        ],
    )
    def test_secrets_and_bulk_stay_out_of_the_context(self, rendered, path):
        assert _excluded(_rules(rendered), path), path

    @pytest.mark.parametrize(
        "path",
        [
            "pyproject.toml",
            "package.json",
            "src/probe_app/__init__.py",
            "entrypoints/entrypoint.prod.sh",
            "scripts/05_1_start_app_prod.sh",
            # What the image installs and reads, pinned by product:build.
            "docker/requirements.lock",
            "splent.contracts.json",
            "docker/spl/probe_spl@v1/probe_spl.uvl",
            "uvl/probe_spl.uvl",
            "docker/.env.example",
            "docker/.env.prod.example",
            "docker/docker-compose.prod.yml",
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
        assert _excluded(rules, "docker/.env")
        assert _excluded(rules, "deploy/.env")
        assert not _excluded(rules, "docker/.env.prod.example")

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
            "COPY --from=builder --chown=splent:splent /workspace/ /workspace/"
        )
        assert instructions.index(delete) > instructions.index("COPY . probe_app/")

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


class TestNothingFromOutsideTheProduct:
    """A clone of the product builds the image: no workspace, no framework checkout."""

    def _instructions(self):
        text = render_template(
            "product/product_Dockerfile.prod.j2", product_ctx("probe_app")
        ).replace("\\\n", " ")
        return [
            ln.strip()
            for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]

    def test_the_only_copy_from_the_context_is_the_product(self):
        copies = [
            ln
            for ln in self._instructions()
            if ln.startswith("COPY ") and "--from=" not in ln
        ]
        # The lock, the overrides and pyproject.toml are copied ahead of the
        # rest, each to its own layer, so a commit that changes none of them
        # reinstalls nothing.
        assert copies == [
            "COPY docker/requirements.loc[k] docker/requirements.override[s] /tmp/lock/",
            "COPY pyproject.toml splent.line.tom[l] /tmp/product/",
            "COPY docker/requirements.override[s] probe_app/docker/",
            "COPY . probe_app/",
        ]

    def test_the_framework_and_the_cli_come_from_the_pyproject_pins(self):
        joined = "\n".join(self._instructions())
        assert "tomllib.load(open('/tmp/product/pyproject.toml', 'rb'))" in joined
        assert ".get('runtime'" in joined
        assert "pip install --user -r /tmp/runtime.txt" in joined
        assert "splent_framework/" not in joined
        assert "--upgrade splent_cli" not in joined


class TestALeanReproducibleImage:
    def _text(self):
        return render_template(
            "product/product_Dockerfile.prod.j2", product_ctx("probe_app")
        )

    def test_both_stages_run_on_the_same_debian(self):
        froms = [
            ln.split()[1] for ln in self._text().splitlines() if ln.startswith("FROM ")
        ]
        assert [f.split("@")[0] for f in froms] == [
            "python:3.13.18-trixie",
            "python:3.13.18-trixie",
            "deps",
            "python:3.13.18-slim-trixie",
        ]

    def test_every_base_image_is_pinned_by_digest(self):
        froms = [
            ln.split()[1] for ln in self._text().splitlines() if ln.startswith("FROM ")
        ]
        assert all("@sha256:" in f for f in froms if f != "deps")

    def test_node_comes_from_the_official_image_not_a_fetched_script(self):
        text = self._text()
        assert "curl -fsSL" not in text
        # The toolchain's Node, its official image pinned by digest.
        assert (
            "COPY --from=node:24.22.1-trixie-slim@sha256:"
            "43b9ba1142b8dcf33fa8f922ca1be85714adc444e0586c7cf7726daaeabc1bea "
            "/usr/local/bin/node /opt/node/bin/node" in text
        )
        # Outside /usr/local, which the runtime stage copies whole.
        assert "/usr/local/bin/node /usr/local" not in text

    def test_the_build_leftovers_never_reach_the_runtime_stage(self):
        text = self._text()
        cleanup = "RUN rm -rf probe_app/node_modules probe_app/build"
        assert cleanup in text
        assert text.index(cleanup) < text.index(
            "COPY --from=builder --chown=splent:splent /workspace/ /workspace/"
        )
        assert text.index(cleanup) > text.index("splent feature:compile --verify")
