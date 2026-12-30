"""The production image ships the SPL's UVL model.

The framework orders features, and their migrations, by the constraints of
the product's UVL model, and looks for it in the SPL working copy or in
.splent_cache/spls/. A production image had neither (the build context leaves
the cache out), so every boot and every splent command in the container
warned "UVL model for SPL ... not found; features load in pyproject.toml
order", and the product could run in a different order than in dev.

product:build now stages the model in <product>/docker/spl/ as a cache entry,
and the production Dockerfile copies it into the image's cache. These tests
run the Dockerfile's own step against a build root laid out like the builder
stage and ask the framework where the model is.
"""

import logging
import re
import subprocess
import tomllib

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_build import product_build
from splent_cli.services import image_registry, spl_store
from splent_cli.utils.template_drift import (
    PRODUCT_GROUPS,
    product_ctx,
    render_template,
)
from tests.conftest import (
    make_spl_cache_entry,
    make_spl_working_copy,
    write_product_spl_pin,
)

APP = "test_app"
SPL = "demo_spl"
DOI = "10.5281/zenodo.123"
UVL = "features\n    Root\n        optional\n            Auth\n"


def _declare_spl(ws, version="4"):
    pyproject = ws / APP / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        f'[tool.splent]\nspl = "{SPL}"\nfeatures = []\n'
    )
    write_product_spl_pin(ws, APP, SPL, doi=DOI, version=version)


def _build(ws):
    result = CliRunner(mix_stderr=False).invoke(
        product_build, ["--skip-preflight", "--no-image"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    return result


def _offline(*args, **kwargs):
    raise click.ClickException("offline")


@pytest.fixture(autouse=True)
def no_uvlhub(monkeypatch):
    """Nothing here reaches UVLHub. A test that needs a download fakes it."""
    monkeypatch.setattr(spl_store, "fetch_uvl", _offline)


def _published(ws, text, *, version="4", doi=DOI):
    """What a fetch of the pinned DOI would leave in the cache."""

    def fetch(workspace, pin, **kwargs):
        entry = make_spl_cache_entry(ws, SPL, text, version=version, doi=doi)
        return str(entry / f"{SPL}.uvl")

    return fetch


def _staged_meta(ws):
    return tomllib.loads(
        (ws / APP / "docker" / "spl" / SPL / "metadata.toml").read_text()
    )


# ---------------------------------------------------------------------------
# product:build stages the model
# ---------------------------------------------------------------------------


class TestStaging:
    def test_build_stages_the_model_as_a_cache_entry(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_working_copy(ws, SPL, UVL, doi=DOI)
        make_spl_cache_entry(ws, SPL, UVL, version="4", doi=DOI)

        result = _build(ws)

        staged = ws / APP / "docker" / "spl" / SPL
        assert (staged / f"{SPL}.uvl").read_text() == UVL
        meta = _staged_meta(ws)
        assert meta["spl"]["name"] == SPL
        assert meta["spl"]["uvl"]["doi"] == DOI
        assert "Staged the UVL model" in result.output
        assert "differs" not in result.output

    def test_build_takes_the_model_from_the_cache_too(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_cache_entry(ws, SPL, UVL, version="4", doi=DOI)

        _build(ws)

        assert (ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl").read_text() == UVL

    def test_a_product_without_an_spl_ships_no_stale_model(self, product_workspace):
        ws = product_workspace
        stale = ws / APP / "docker" / "spl" / "old_spl"
        stale.mkdir(parents=True)
        (stale / "old_spl.uvl").write_text("features\n")

        _build(ws)

        assert not (ws / APP / "docker" / "spl").exists()

    def test_a_missing_model_is_reported(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)

        # No working copy, no cache, and no network for the fetch.
        result = _build(ws)

        assert "image ships without it" in result.output
        assert not (ws / APP / "docker" / "spl").exists()


# ---------------------------------------------------------------------------
# The image ships the model the product pins, not unpublished edits
# ---------------------------------------------------------------------------

EDITED = UVL + "            Notes\n"


class TestThePinnedModelWins:
    def test_an_edited_working_copy_does_not_reach_the_image(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_working_copy(ws, SPL, EDITED, doi=DOI)
        make_spl_cache_entry(ws, SPL, UVL, version="4", doi=DOI)

        result = _build(ws)

        staged = ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl"
        assert staged.read_text() == UVL
        assert _staged_meta(ws)["spl"]["uvl"]["doi"] == DOI
        assert "differs from the published model" in result.output
        assert DOI in result.output

    def test_the_pinned_model_is_downloaded_to_compare(
        self, product_workspace, monkeypatch
    ):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_working_copy(ws, SPL, EDITED, doi=DOI)
        monkeypatch.setattr(spl_store, "fetch_uvl", _published(ws, UVL))

        result = _build(ws)

        staged = ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl"
        assert staged.read_text() == UVL
        assert "differs from the published model" in result.output

    def test_an_unchecked_working_copy_does_not_claim_the_doi(self, product_workspace):
        """Offline, with only the working copy, the image ships it but its
        metadata records no DOI, so it is never presented as the published
        model."""
        ws = product_workspace
        _declare_spl(ws)
        make_spl_working_copy(ws, SPL, EDITED, doi=DOI)

        result = _build(ws)

        staged = ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl"
        assert staged.read_text() == EDITED
        meta = _staged_meta(ws)
        assert meta["spl"]["uvl"]["doi"] == ""
        assert meta["spl"]["uvl"]["version"] == ""
        assert "could not be checked" in result.output

    def test_a_pin_without_a_doi_ships_the_working_copy_quietly(
        self, product_workspace
    ):
        ws = product_workspace
        pyproject = ws / APP / "pyproject.toml"
        pyproject.write_text(
            f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
            f'[tool.splent]\nspl = "{SPL}"\nfeatures = []\n'
        )
        write_product_spl_pin(ws, APP, SPL)
        make_spl_working_copy(ws, SPL, UVL)

        result = _build(ws)

        assert (ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl").read_text() == UVL
        assert "could not be checked" not in result.output
        assert "differs" not in result.output


# ---------------------------------------------------------------------------
# A build that cannot get the model keeps the good copy it already staged
# ---------------------------------------------------------------------------


class TestAFailedStagingKeepsTheLastGoodCopy:
    def test_an_offline_build_keeps_the_versioned_copy(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_cache_entry(ws, SPL, UVL, version="4", doi=DOI)
        _build(ws)
        # The cache is gone (a fresh clone, a cleared cache) and so is the network.
        import shutil

        shutil.rmtree(ws / ".splent_cache")

        result = _build(ws)

        staged = ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl"
        assert staged.read_text() == UVL
        assert _staged_meta(ws)["spl"]["uvl"]["doi"] == DOI
        assert "staged by an earlier build" in result.output
        assert "image ships without it" not in result.output

    def test_a_copy_for_another_doi_is_not_kept(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)
        old = ws / APP / "docker" / "spl" / SPL
        old.mkdir(parents=True)
        (old / f"{SPL}.uvl").write_text(UVL)
        spl_store.write_metadata(old, spl_store.SplPin(name=SPL, doi="10.1/other"))

        result = _build(ws)

        assert not (ws / APP / "docker" / "spl").exists()
        assert "image ships without it" in result.output

    def test_a_copy_of_another_spl_is_not_kept(self, product_workspace):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_cache_entry(ws, SPL, UVL, version="4", doi=DOI)
        stale = ws / APP / "docker" / "spl" / "old_spl"
        stale.mkdir(parents=True)
        (stale / "old_spl.uvl").write_text("features\n")

        _build(ws)

        assert not stale.exists()
        assert (ws / APP / "docker" / "spl" / SPL / f"{SPL}.uvl").is_file()


# ---------------------------------------------------------------------------
# Every production image build stages it, product:release included
# ---------------------------------------------------------------------------


def _release_ready(ws, monkeypatch):
    _declare_spl(ws)
    make_spl_cache_entry(ws, SPL, UVL, version="4", doi=DOI)
    docker = ws / APP / "docker"
    (docker / f"Dockerfile.{APP}.prod").write_text("FROM scratch\n")
    monkeypatch.setenv("SPLENT_FORGE_USER", "me")
    monkeypatch.setenv("SPLENT_FORGE_TOKEN", "hunter2")
    return docker


class TestEveryImageBuildStagesTheModel:
    def test_the_release_commit_stages_the_model(self, product_workspace, monkeypatch):
        """Written and staged before the release commit, so the tag carries it."""
        from unittest.mock import patch

        from splent_cli.commands.product import product_release

        ws = product_workspace
        docker = _release_ready(ws, monkeypatch)
        with patch.object(product_release.subprocess, "run") as git:
            product_release.write_release_artifacts(
                str(ws), APP, str(ws / APP), publishes_image=False
            )

        assert (docker / "spl" / SPL / f"{SPL}.uvl").read_text() == UVL
        added = git.call_args.args[0]
        assert added[:3] == ["git", "add", "--"]
        assert "docker/spl" in added

    def test_the_release_replaces_a_model_staged_for_an_older_pin(
        self, product_workspace, monkeypatch
    ):
        from unittest.mock import patch

        from splent_cli.commands.product import product_release

        ws = product_workspace
        docker = _release_ready(ws, monkeypatch)
        old = docker / "spl" / SPL
        old.mkdir(parents=True)
        (old / f"{SPL}.uvl").write_text("features\n    Old\n")

        with patch.object(product_release.subprocess, "run"):
            product_release.write_release_artifacts(
                str(ws), APP, str(ws / APP), publishes_image=False
            )

        assert (old / f"{SPL}.uvl").read_text() == UVL

    def test_the_release_image_is_built_from_what_was_committed(
        self, product_workspace, monkeypatch
    ):
        """The image step does not stage again: it builds the commit."""
        from unittest.mock import patch

        from splent_cli.commands.product import product_build as build_mod
        from splent_cli.commands.product import product_release

        ws = product_workspace
        docker = _release_ready(ws, monkeypatch)
        committed = docker / "spl" / SPL
        committed.mkdir(parents=True)
        (committed / f"{SPL}.uvl").write_text("features\n    Committed\n")

        with (
            patch.object(product_release, "require_docker"),
            patch.object(product_release, "run") as run,
            patch.object(build_mod.subprocess, "run"),
            patch.object(build_mod, "export_commit"),
        ):
            run.return_value.returncode = 0
            product_release.release_docker_image(
                APP,
                "1.2.3",
                str(docker),
                image_registry.image_targets(APP, "1.2.3", "splent-io"),
            )

        assert (committed / f"{SPL}.uvl").read_text() == "features\n    Committed\n"

    def test_product_build_stages_once(self, product_workspace, monkeypatch):
        from unittest.mock import patch

        from splent_cli.commands.product import product_build as build_mod

        ws = product_workspace
        _release_ready(ws, monkeypatch)
        with patch.object(build_mod.subprocess, "run"):
            result = CliRunner(mix_stderr=False).invoke(
                product_build, ["--skip-preflight"]
            )
        assert result.exit_code == 0, result.output + result.stderr
        assert result.output.count("Staged the UVL model") == 1


# ---------------------------------------------------------------------------
# The Dockerfile puts it where the framework looks
# ---------------------------------------------------------------------------


def _dockerfile_step(product: str) -> str:
    """The shell of the RUN step that installs docker/spl/ into the cache."""
    text = render_template("product/product_Dockerfile.prod.j2", product_ctx(product))
    lines = text.splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("RUN ") and f"{product}/docker/spl" in line
    )
    step = []
    for line in lines[start:]:
        step.append(line.rstrip("\\").strip())
        if not line.rstrip().endswith("\\"):
            break
    return " ".join(step)[len("RUN ") :]


def _builder_root(tmp_path, ws, product=APP):
    """/workspace in the builder stage, after COPY <product>/ <product>/."""
    import shutil

    root = tmp_path / "image_workspace"
    root.mkdir()
    shutil.copytree(ws / product, root / product, symlinks=True)
    return root


def _framework_lookup(root, product, caplog):
    resolver = pytest.importorskip("splent_framework.utils.uvl_resolver")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=resolver.__name__):
        found = resolver.resolve_product_uvl(str(root / product), workspace=str(root))
    warned = [r.getMessage() for r in caplog.records if "not found" in r.getMessage()]
    return found, warned


class TestTheImage:
    def test_the_step_is_in_the_dockerfile_before_the_runtime_stage(self):
        text = render_template(
            "product/product_Dockerfile.prod.j2", product_ctx("probe_app")
        )
        builder, runtime = text.split("FROM python:3.13.18-slim", 1)
        assert "probe_app/docker/spl" in builder
        # The runtime stage takes all of /workspace from the builder.
        assert (
            "COPY --from=builder --chown=splent:splent /workspace/ /workspace/"
            in runtime
        )

    def test_the_framework_finds_the_model_and_does_not_warn(
        self, product_workspace, tmp_path, caplog
    ):
        ws = product_workspace
        _declare_spl(ws)
        make_spl_working_copy(ws, SPL, UVL, doi=DOI)
        _build(ws)
        root = _builder_root(tmp_path, ws)

        # Control: the image as it was, without the step, warns.
        found, warned = _framework_lookup(root, APP, caplog)
        assert found is None and warned

        subprocess.run(
            ["bash", "-c", _dockerfile_step(APP)], cwd=root, check=True, timeout=20
        )

        found, warned = _framework_lookup(root, APP, caplog)
        assert warned == []
        assert found == str(root / ".splent_cache" / "spls" / SPL / f"{SPL}.uvl")
        with open(found) as f:
            assert f.read() == UVL

    def test_the_cli_in_the_container_finds_it_too(self, product_workspace, tmp_path):
        ws = product_workspace
        _declare_spl(ws, version="")
        make_spl_working_copy(ws, SPL, UVL, doi=DOI)
        _build(ws)
        root = _builder_root(tmp_path, ws)
        subprocess.run(
            ["bash", "-c", _dockerfile_step(APP)], cwd=root, check=True, timeout=20
        )

        assert spl_store.product_uvl(root, APP) == str(
            root / ".splent_cache" / "spls" / SPL / f"{SPL}.uvl"
        )

    def test_the_step_is_harmless_without_a_staged_model(self, tmp_path):
        root = tmp_path / "image_workspace"
        (root / APP).mkdir(parents=True)
        subprocess.run(
            ["bash", "-c", _dockerfile_step(APP)], cwd=root, check=True, timeout=20
        )
        assert not (root / ".splent_cache").exists()

    def test_the_build_context_keeps_the_staged_model(self):
        from tests.unit.test_u01_prod_dockerignore import _excluded, _rules

        ignore = render_template(
            "product/product_Dockerfile.prod.dockerignore.j2", product_ctx("probe_app")
        )
        rules = _rules(ignore)
        assert not _excluded(rules, "probe_app/docker/spl/demo_spl/demo_spl.uvl")
        assert not _excluded(rules, "probe_app/docker/spl/demo_spl/metadata.toml")

    def test_sync_template_brings_the_step_to_existing_products(self):
        assert (
            PRODUCT_GROUPS["docker"]["docker/Dockerfile.{name}.prod"]
            == "product/product_Dockerfile.prod.j2"
        )
        assert re.search(
            r"docker/spl",
            render_template("product/product_Dockerfile.prod.j2", product_ctx("x")),
        )


def test_the_image_runs_the_product_from_its_source():
    """The package pip installs in /opt/product leaves the templates out, so a
    container started without the PYTHONPATH of deploy/.env had none."""
    dockerfile = render_template("product/product_Dockerfile.prod.j2", product_ctx(APP))
    runtime = dockerfile.split("Stage 4: Runtime", 1)[1]
    path = re.search(r"^ENV PYTHONPATH=(.+)$", runtime, re.M).group(1)
    assert path.split(":") == [f"/workspace/{APP}/src", "/opt/product"]
