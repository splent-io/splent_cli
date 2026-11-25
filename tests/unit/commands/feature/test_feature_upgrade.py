"""feature:upgrade plans a consistent set with pip, then applies it in place.

PyPI, pip and the forge are the fakes of ``upgrade_world``: pip answers with
a report built from a small index, picking the newest version that satisfies
each requirement, as the real resolver does. Versions live in the cache, so
nothing is cloned, and their migrations are files the command really reads.
"""

import os
import shutil
import tomllib

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_upgrade as module
from splent_cli.commands.feature.feature_upgrade import feature_upgrade
from splent_cli.utils import upgrade_plan
from splent_cli.utils.manifest import read_manifest, set_feature_state
from tests.unit.commands.feature.upgrade_world import (
    editable_dir,
    git_checkout,
    install,
    script,
    version_dir,
)

AUTH = "splent_feature_auth"
THEME = "splent_feature_theme"
NOTES = "splent_feature_notes"

INITIAL = script("990210b54b52", doc="splent_feature_auth")
ROLE = script(
    "auth0002_role",
    "990210b54b52",
    doc="Add role to user (shared authorization vocabulary for role_required).",
)

PYPROJECT = """\
[project]
name = "test_app"
version = "1.0.0"

[project.optional-dependencies]
core = ["splent_framework"]

[tool.splent]
# Pins move only with feature:upgrade.
features = [
    "splent_io/splent_feature_auth@{auth}",  # roles came in 1.18.0
    "splent_io/splent_feature_theme@{theme}",
]
features_dev = []
features_prod = []

[tool.splent.config]
# Read once, by auth's role migration. Promote the staff afterwards.
AUTH_MIGRATION_LEGACY_ROLE = "user"
"""


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


def _write(ws, auth="v1.6.2", theme="v0.12.1") -> str:
    text = PYPROJECT.format(auth=auth, theme=theme)
    (ws / "test_app" / "pyproject.toml").write_text(text)
    return text


def _pyproject(ws) -> str:
    return (ws / "test_app" / "pyproject.toml").read_text()


def _splent(ws) -> dict:
    return tomllib.loads(_pyproject(ws))["tool"]["splent"]


def _links(ws) -> list[str]:
    links = ws / "test_app" / "features" / "splent_io"
    return sorted(os.listdir(links)) if links.is_dir() else []


@pytest.fixture
def world(product_workspace, monkeypatch):
    """auth v1.6.2 to v1.18.0 adds the role migration; theme is current."""
    world = install(
        monkeypatch,
        product_workspace,
        {AUTH: ["1.6.2", "1.18.0"], THEME: ["0.10.0", "0.12.1"]},
    )
    version_dir(product_workspace, AUTH, "v1.6.2", {"990210b54b52_auth.py": INITIAL})
    version_dir(
        product_workspace,
        AUTH,
        "v1.18.0",
        {"990210b54b52_auth.py": INITIAL, "auth0002_role.py": ROLE},
    )
    version_dir(product_workspace, THEME, "v0.10.0")
    version_dir(product_workspace, THEME, "v0.12.1")
    return world


class TestPlan:
    def test_dry_run_prints_the_plan_and_changes_nothing(self, runner, world):
        before = _write(world.ws)

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 0, result.output + result.stderr
        assert _pyproject(world.ws) == before
        assert _links(world.ws) == []
        assert not (world.ws / "test_app" / "splent.manifest.json").exists()
        assert world.validated == []
        out = result.output
        assert "auth" in out and "v1.6.2" in out and "v1.18.0" in out
        assert "auth0002_role" in out
        assert "Add role to user" in out
        assert "Dry run, nothing was changed." in out

    def test_pip_is_asked_for_what_the_production_image_installs(self, runner, world):
        """Every feature at or above its pin, the framework range of the
        product, and the newest CLI on PyPI."""
        _write(world.ws)

        runner.invoke(feature_upgrade, ["--dry-run"])

        assert world.index.asked[0] == [
            "splent_feature_auth>=1.6.2",
            "splent_feature_theme>=0.12.1",
            "splent_framework",
            "splent_cli==1.27.1",
        ]

    def test_an_up_to_date_product_says_so_and_that_pip_resolves_the_set(
        self, runner, world
    ):
        _write(world.ws, auth="v1.18.0")

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 0, result.output
        assert "Every feature is at its newest consistent version." in result.output
        assert (
            "pip resolves these 2 features together with splent_framework 1.16.1 "
            "and splent_cli 1.27.1." in result.output
        )

    def test_a_pip_conflict_is_shown_and_nothing_changes(self, runner, world):
        before = _write(world.ws)
        world.index.conflict = (
            "ERROR: Cannot install splent_feature_auth>=1.6.2 because these "
            "package versions have conflicting dependencies.\n"
            "The conflict is caused by:\n"
            "    splent_feature_auth 1.18.0 depends on splent_framework>=1.17\n"
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "splent_feature_auth 1.18.0 depends on splent_framework>=1.17" in (
            result.output
        )
        assert "Nothing was changed." in result.output
        assert _pyproject(world.ws) == before

    def test_a_forge_tag_pypi_does_not_serve_is_planned(self, runner, world):
        """Development installs tags and a production build falls back to the
        tag, so the newest tag is the target, checked through its dependencies."""
        _write(world.ws)
        world.forge[AUTH] = "v1.19.0"
        version_dir(
            world.ws,
            AUTH,
            "v1.19.0",
            {"990210b54b52_auth.py": INITIAL, "auth0002_role.py": ROLE},
        )

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 0, result.output
        assert "v1.19.0 is not on PyPI" in result.output
        assert "v1.6.2   v1.19.0" in result.output

    def test_pypi_only_offers_what_pypi_serves_and_says_why(self, runner, world):
        _write(world.ws)
        world.forge[AUTH] = "v1.19.0"

        result = runner.invoke(feature_upgrade, ["--dry-run", "--pypi-only"])

        assert result.exit_code == 0, result.output
        assert "v1.19.0 is tagged on the forge and not on PyPI" in result.output
        assert "v1.18.0" in result.output

    def test_a_version_that_does_not_install_with_the_rest_is_explained(
        self, runner, world
    ):
        _write(world.ws)
        world.index.versions[AUTH].append("1.19.0")
        world.index.incompatible.add((AUTH, "1.19.0"))
        world.forge[AUTH] = "v1.19.0"

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert "v1.19.0 is on PyPI but does not install together with the rest" in (
            result.output
        )

    def test_a_version_that_drops_a_migration_is_refused(self, runner, world):
        """The database stays at a revision the new code would not know."""
        version_dir(
            world.ws,
            AUTH,
            "v1.6.2",
            {
                "990210b54b52_auth.py": INITIAL,
                "legacy_x.py": script("legacy_x", "990210b54b52"),
            },
        )
        _write(world.ws, theme="v0.10.0")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "legacy_x" in result.output
        assert "stays at v1.6.2" in result.output
        features = _splent(world.ws)["features"]
        assert features == [
            "splent_io/splent_feature_auth@v1.6.2",
            "splent_io/splent_feature_theme@v0.12.1",
        ]
        # pip was asked again with auth held where it is, so theme's version
        # is one that installs with auth v1.6.2.
        assert "splent_feature_auth==1.6.2" in world.index.asked[-1]


class TestApply:
    def test_comments_survive_and_only_the_pins_change(self, runner, world):
        before = _write(world.ws, theme="v0.10.0")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output + result.stderr
        after = _pyproject(world.ws)
        changed = [
            (a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b
        ]
        assert len(before.splitlines()) == len(after.splitlines())
        assert changed == [
            (
                '    "splent_io/splent_feature_auth@v1.6.2",  # roles came in 1.18.0',
                '    "splent_io/splent_feature_auth@v1.18.0",  # roles came in 1.18.0',
            ),
            (
                '    "splent_io/splent_feature_theme@v0.10.0",',
                '    "splent_io/splent_feature_theme@v0.12.1",',
            ),
        ]

    def test_the_product_is_validated_and_the_next_steps_printed(self, runner, world):
        _write(world.ws)

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        # The candidate is validated once, before the product changes.
        assert len(world.validated) == 1
        assert "splent_feature_auth@v1.18.0" in world.validated[0]
        assert "the whole plan validates" in result.output
        assert "splent product:derive" in result.output
        assert "splent db:upgrade" in result.output

    def test_a_plan_that_does_not_validate_changes_nothing(self, runner, world):
        before = _write(world.ws, theme="v0.10.0")
        world.validation_result = False

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "neither does the product as it is" in result.output
        assert _pyproject(world.ws) == before

    def test_only_the_upgrade_that_breaks_validation_is_left_out(self, runner, world):
        """Whole plan first; then one at a time, keeping what validates."""
        _write(world.ws, theme="v0.10.0")

        def validate(text):
            if "splent_feature_auth@v1.18.0" in text:
                return False, ["❌ [compat] auth 1.18.0 collides"]
            return True, []

        world.validation_result = validate

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert "❌ [compat] auth 1.18.0 collides" in result.output
        features = _splent(world.ws)["features"]
        assert features[0].endswith("@v1.6.2")
        assert features[1].endswith("@v0.12.1")
        # whole plan, the product as it is, then each upgrade on its own
        assert len(world.validated) == 4

    def test_one_feature_keeps_the_others_where_they_are(self, runner, world):
        _write(world.ws, theme="v0.10.0")

        result = runner.invoke(feature_upgrade, [AUTH, "--yes"])

        assert result.exit_code == 0, result.output
        assert world.index.asked[0][:2] == [
            "splent_feature_auth>=1.6.2",
            "splent_feature_theme==0.10.0",
        ]
        assert _splent(world.ws)["features"] == [
            "splent_io/splent_feature_auth@v1.18.0",
            "splent_io/splent_feature_theme@v0.10.0",
        ]

    def test_the_version_moves_and_the_old_link_goes(self, runner, world):
        _write(world.ws)
        links = world.ws / "test_app" / "features" / "splent_io"
        links.mkdir(parents=True)
        os.symlink("nowhere", links / f"{AUTH}@v1.6.2")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert _links(world.ws) == [f"{AUTH}@v1.18.0"]

    def test_a_migrated_feature_whose_history_continues_is_upgraded(
        self, runner, world
    ):
        """The new migrations are listed; db:upgrade applies them next. The
        new pin is declared until the product installs and migrates it."""
        _write(world.ws)
        product_path = str(world.ws / "test_app")
        set_feature_state(
            product_path,
            "test_app",
            f"splent_io/{AUTH}@v1.6.2",
            "migrated",
            namespace="splent_io",
            name=AUTH,
            version="v1.6.2",
            mode="pinned",
        )

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert "auth0002_role" in result.output
        features = read_manifest(product_path)["features"]
        assert f"splent_io/{AUTH}@v1.6.2" not in features
        record = features[f"splent_io/{AUTH}@v1.18.0"]
        assert record["state"] == "declared"
        assert record["mode"] == "pinned"

    def test_a_version_that_cannot_be_fetched_changes_nothing(
        self, runner, world, monkeypatch
    ):
        before = _write(world.ws)
        # Not in the cache: the plan reads its migrations from the wheel pip
        # named, and applying it has to clone the tag.
        new = world.ws / ".splent_cache" / "features" / "splent_io" / f"{AUTH}@v1.18.0"
        migrations = upgrade_plan.migrations_in_dir(new, AUTH)
        shutil.rmtree(new)
        monkeypatch.setattr(
            upgrade_plan,
            "feature_migrations",
            lambda feature, tag, **kw: (
                migrations
                if tag == "v1.18.0"
                else {"990210b54b52": migrations["990210b54b52"]}
            ),
        )

        def no_clone(ns_fs, name, version, cache_root):
            raise module.click.ClickException(f"Could not clone {name}@{version}")

        monkeypatch.setattr(module, "_clone_if_missing", no_clone)

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert f"Could not clone {AUTH}@v1.18.0" in result.output
        assert "Nothing in the product was changed." in result.output
        assert _pyproject(world.ws) == before


class TestEditableEntry:
    """An editable entry is pinned to a release only when it is named, and
    only when its copy holds nothing the release does not have."""

    @pytest.fixture
    def notes(self, world):
        world.index.versions[NOTES] = ["1.1.0"]
        version_dir(world.ws, NOTES, "v1.1.0")
        git_checkout(editable_dir(world.ws, NOTES), "v1.1.0")
        return world

    def _declare(self, ws, entry):
        (ws / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
            f'[tool.splent]\nfeatures = ["{entry}"]\n'
        )

    def test_a_whole_product_upgrade_leaves_editables_alone(self, runner, notes):
        """Pinning an editable feature drops whatever its copy has that the
        release does not, so it never happens without naming it."""
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}"]
        assert "Editable, left as they are" in result.output
        assert (
            "pip resolved the set without it. Name it to pin it to a release, "
            "as in splent feature:upgrade notes."
            in " ".join(line.strip() for line in result.output.splitlines())
        )
        assert "pin to release" not in result.output
        assert "No pinned feature to upgrade." in result.output
        assert notes.index.asked == []

    def test_editables_are_left_out_next_to_pinned_upgrades(self, runner, notes):
        _write(notes.ws)
        text = _pyproject(notes.ws).replace(
            "features_dev = []", f'features_dev = ["splent_io/{NOTES}"]'
        )
        (notes.ws / "test_app" / "pyproject.toml").write_text(text)

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 0, result.output
        splent = _splent(notes.ws)
        assert splent["features"][0].endswith("@v1.18.0")
        assert splent["features_dev"] == [f"splent_io/{NOTES}"]
        assert "Every pinned feature" not in result.output
        assert "Editable, left as they are\n    notes\n" in result.output

    def test_the_entry_is_pinned_however_the_namespace_is_spelled(self, runner, notes):
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert result.exit_code == 0, result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}@v1.1.0"]

    def test_a_pinned_editable_is_not_called_an_upgrade(self, runner, notes):
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--dry-run"])

        row = next(
            line for line in result.output.splitlines() if line.split()[:1] == ["notes"]
        )
        assert "pin to release" in row
        assert "upgrade" not in row

    def test_the_forge_spelling_is_kept_too(self, runner, notes):
        self._declare(notes.ws, f"splent-io/{NOTES}")

        runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert _splent(notes.ws)["features"] == [f"splent-io/{NOTES}@v1.1.0"]

    def test_the_editable_link_is_replaced_by_the_versioned_one(self, runner, notes):
        self._declare(notes.ws, f"splent_io/{NOTES}")
        links = notes.ws / "test_app" / "features" / "splent_io"
        links.mkdir(parents=True)
        os.symlink(f"../../../{NOTES}", links / NOTES)

        runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert _links(notes.ws) == [f"{NOTES}@v1.1.0"]

    def test_the_manifest_record_follows(self, runner, notes):
        self._declare(notes.ws, f"splent_io/{NOTES}")
        product_path = str(notes.ws / "test_app")
        set_feature_state(
            product_path,
            "test_app",
            f"splent_io/{NOTES}",
            "installed",
            namespace="splent_io",
            name=NOTES,
            mode="editable",
        )

        runner.invoke(feature_upgrade, [NOTES, "--yes"])

        features = read_manifest(product_path)["features"]
        assert f"splent_io/{NOTES}" not in features
        pinned = features[f"splent_io/{NOTES}@v1.1.0"]
        assert pinned["mode"] == "pinned"
        assert pinned["version"] == "v1.1.0"
        assert pinned["state"] == "declared"

    def test_commits_after_the_release_are_refused(self, runner, notes):
        """a product's events had 2 commits after v0.3.0, the slots editions
        renders into. Pinning it to v0.3.0 dropped them silently."""
        shutil.rmtree(notes.ws / NOTES)
        git_checkout(editable_dir(notes.ws, NOTES), "v1.1.0", ahead=2)
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert result.exit_code == 1
        assert (
            "the editable copy has 2 commits after v1.1.0 that no release has"
            in result.output
        )
        assert "stays editable" in result.output
        assert "pin to release" not in result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}"]

    def test_uncommitted_changes_are_refused(self, runner, notes):
        shutil.rmtree(notes.ws / NOTES)
        git_checkout(editable_dir(notes.ws, NOTES), "v1.1.0", dirty=True)
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert result.exit_code == 1
        assert "the editable copy has uncommitted changes" in result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}"]

    def test_a_tag_the_copy_does_not_know_is_refused(self, runner, notes):
        """Without the tag nobody can say what pinning would drop."""
        shutil.rmtree(notes.ws / NOTES)
        git_checkout(editable_dir(notes.ws, NOTES), None)
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert result.exit_code == 1
        assert "v1.1.0 is not in the git history of the editable copy" in (
            result.output
        )
        assert "git fetch --tags" in result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}"]

    def test_a_copy_outside_git_is_refused(self, runner, notes):
        shutil.rmtree(notes.ws / NOTES)
        editable_dir(notes.ws, NOTES)
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert result.exit_code == 1
        assert "the editable copy is not a git checkout" in result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}"]

    def test_unreleased_migrations_of_the_editable_copy_are_refused(
        self, runner, notes
    ):
        """The development database already ran them; the release has none."""
        editable_dir(notes.ws, NOTES, {"notes0001.py": script("notes0001")})
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--yes"])

        assert result.exit_code == 1
        assert "notes0001" in result.output
        assert _splent(notes.ws)["features"] == [f"splent_io/{NOTES}"]

    def test_a_feature_pypi_does_not_serve_is_left_as_it_is(self, runner, notes):
        del notes.index.versions[NOTES]
        self._declare(notes.ws, f"splent_io/{NOTES}")

        result = runner.invoke(feature_upgrade, [NOTES, "--dry-run"])

        assert result.exit_code == 0, result.output
        assert "is not on PyPI" in result.output

    def test_an_unnamed_editable_reads_once_in_the_pip_section(self, runner, notes):
        """Upgrading one feature, an editable one is left out of pip's set."""
        _write(notes.ws)
        text = _pyproject(notes.ws).replace(
            "features_dev = []", f'features_dev = ["splent_io/{NOTES}"]'
        )
        (notes.ws / "test_app" / "pyproject.toml").write_text(text)

        result = runner.invoke(feature_upgrade, [AUTH, "--dry-run"])

        assert result.output.count("pip resolved the set without it.") == 1
        assert "Not checked by pip" not in result.output

    def test_many_editables_read_as_one_list(self, runner, notes):
        names = [f"splent_feature_e{n}" for n in range(12)]
        (notes.ws / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n\n[tool.splent]\n'
            "features = [" + ", ".join(f'"splent_io/{name}"' for name in names) + "]\n"
        )

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 0, result.output
        listed = result.output.split("Editable, left as they are\n")[1]
        assert "e0, e1, e2" in listed
        assert all(len(line) <= 80 for line in listed.splitlines())
        assert "pip resolved the set without them. Name one to pin it" in " ".join(
            line.strip() for line in listed.splitlines()
        )


class TestValidation:
    """The candidate pyproject goes to product:validate --pyproject."""

    def test_the_candidate_is_validated_in_every_phase_without_writing_it(
        self, monkeypatch, tmp_path
    ):
        import subprocess

        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs["env"]
            seen["text"] = open(cmd[-1]).read()
            return subprocess.CompletedProcess(cmd, 0, "  ✅ all phases\n", "")

        monkeypatch.setattr(subprocess, "run", fake_run)

        ok, problems = module._validate_candidate("test_app", "[project]\n")

        assert ok is True
        assert seen["cmd"][3:5] == ["product:validate", "--pyproject"]
        assert "--only" not in seen["cmd"]
        assert seen["env"]["SPLENT_APP"] == "test_app"
        assert seen["text"] == "[project]\n"

    def test_a_failing_validation_gives_its_problems(self, monkeypatch):
        import subprocess

        def fake_run(cmd, **kwargs):
            out = "  Validating...\n     ❌ [deps] notes imports tags\n"
            return subprocess.CompletedProcess(cmd, 2, out, "")

        monkeypatch.setattr(subprocess, "run", fake_run)

        ok, problems = module._validate_candidate("test_app", "[project]\n")

        assert ok is False
        assert problems == ["❌ [deps] notes imports tags"]


class TestGuards:
    def test_a_product_that_does_not_exist_is_reported_as_such(
        self, runner, world, monkeypatch
    ):
        monkeypatch.setenv("SPLENT_APP", "splent_marketplace")

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 1
        assert "There is no product splent_marketplace in" in result.output
        assert "No features declared" not in result.output

    def test_a_cli_without_pip_says_so_before_asking_anything(
        self, runner, world, monkeypatch
    ):
        """A CLI installed with uv has no pip in its environment."""
        _write(world.ws)
        monkeypatch.setattr(upgrade_plan, "pip_available", lambda: False)

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 1
        assert "pip is not installed in the Python the CLI runs on" in result.output
        assert "pip could not resolve" not in result.output
        assert world.index.asked == []

    def test_a_pypi_failure_says_why(self, runner, world, monkeypatch):
        _write(world.ws)
        real = upgrade_plan.pypi_releases

        def flaky(dist):
            if dist == THEME:
                raise upgrade_plan.LookupFailed("PyPI said no", reason="HTTP 429")
            return real(dist)

        monkeypatch.setattr(upgrade_plan, "pypi_releases", flaky)

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert "Could not check 1 feature on PyPI (theme, HTTP 429)." in (result.output)

    def test_a_feature_pinned_differently_in_two_lists_is_refused(self, runner, world):
        before = _write(world.ws)
        text = before.replace(
            "features_prod = []",
            'features_prod = ["splent_io/splent_feature_auth@v1.18.0"]',
        )
        (world.ws / "test_app" / "pyproject.toml").write_text(text)

        result = runner.invoke(feature_upgrade, ["--yes"])

        assert result.exit_code == 1
        assert (
            "is pinned at v1.6.2 in features and v1.18.0 in features_prod. "
            "Make the pins agree, then upgrade it." in result.output
        )
        assert _pyproject(world.ws) == text


def _cached_pyproject(ws, name, tag, extra=""):
    """Give a cached version a pyproject with dependencies or a contract."""
    root = ws / ".splent_cache" / "features" / "splent_io" / f"{name}@{tag}"
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{tag.lstrip("v")}"\n{extra}'
    )


class TestForgeAndContracts:
    """Tags PyPI does not serve, and the versions contracts require."""

    def test_a_forge_tag_that_does_not_install_falls_back_to_one_that_does(
        self, runner, world
    ):
        _write(world.ws)
        world.forge[AUTH] = "v1.20.0"
        for tag in ("v1.19.0", "v1.20.0"):
            version_dir(
                world.ws,
                AUTH,
                tag,
                {"990210b54b52_auth.py": INITIAL, "auth0002_role.py": ROLE},
            )
        world.index.versions["qrcode"] = ["7.4.2"]
        _cached_pyproject(world.ws, AUTH, "v1.20.0", 'dependencies = ["qrcode==9.9"]\n')

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 0, result.output
        # v1.20.0 needs a qrcode nobody serves; v1.18.0 is the newest on PyPI.
        assert "its newer tags do not install with the rest" not in result.output
        assert "v1.6.2   v1.18.0" in result.output

    def test_a_forge_tag_alone_that_conflicts_is_held_with_pip_s_words(
        self, runner, world
    ):
        _write(world.ws)
        del world.index.versions[AUTH]
        world.forge[AUTH] = "v1.20.0"
        version_dir(world.ws, AUTH, "v1.20.0")
        _cached_pyproject(world.ws, AUTH, "v1.20.0", 'dependencies = ["qrcode==9.9"]\n')

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert "its newer tags do not install with the rest" in result.output
        assert "No matching distribution found for qrcode==9.9" in result.output

    def test_a_pin_pypi_does_not_serve_is_checked_through_its_tag(self, runner, world):
        _write(world.ws)
        del world.index.versions[THEME]
        world.index.versions["nh3"] = ["0.3.0"]
        _cached_pyproject(world.ws, THEME, "v0.12.1", 'dependencies = ["nh3>=0.3"]\n')

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert result.exit_code == 0, result.output
        assert "nh3>=0.3" in world.index.asked[0]
        assert "is not on PyPI" not in result.output

    def test_an_upgrade_a_contract_does_not_accept_is_held(self, runner, world):
        """theme stays at 0.12.1 and asks for auth<1.10, so auth stays."""
        _write(world.ws)
        _cached_pyproject(
            world.ws,
            THEME,
            "v0.12.1",
            '[tool.splent.contract.requires]\nfeatures = ["auth<1.10"]\n',
        )

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert "theme v0.12.1 needs auth<1.10" in result.output
        assert "v1.6.2   v1.6.2" in result.output

    def test_an_upgrade_whose_contract_needs_more_than_the_plan_is_held(
        self, runner, world
    ):
        """auth 1.18.0 needs theme>=0.20, which no source has."""
        _write(world.ws)
        _cached_pyproject(
            world.ws,
            AUTH,
            "v1.18.0",
            '[tool.splent.contract.requires]\nfeatures = ["theme>=0.20"]\n',
        )

        result = runner.invoke(feature_upgrade, ["--dry-run"])

        assert "v1.18.0 needs theme>=0.20" in result.output
