"""What feature:release does after publishing, and which runs need a product.

The pipeline itself is replaced by one that calls the two hooks the command
hands it, so these tests pin the command's own behaviour: the contract hook,
the snapshot (or its skip when the forge is off), and the attach offer, which
must never turn a finished release into a failure.
"""

from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands.feature import feature_contract
from splent_cli.commands.feature import feature_release as fr
from splent_cli.services import release, release_dry_run, release_gate


FEATURE = "splent_feature_notes"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    feat = tmp_path / FEATURE
    (feat / "src" / "splent_io" / FEATURE).mkdir(parents=True)
    (feat / "pyproject.toml").write_text(
        f'[project]\nname = "{FEATURE}"\nversion = "0.0.1"\n[tool.splent.contract]\n'
    )
    return tmp_path


@pytest.fixture
def calls(ws, monkeypatch):
    """Stub the pipeline (it calls the hooks), the snapshot and attach."""
    seen = {"contract": [], "snapshot": [], "attach": [], "bundle": []}

    def pipeline(name, path, version, **kw):
        seen["channels"] = kw["channels"]
        kw["build_hook"](path, version.lstrip("v"))
        kw["pre_commit_hook"](path, version.lstrip("v"))
        kw["post_pypi_hook"](path, version.lstrip("v"))

    @click.command()
    @click.argument("feature_identifier")
    @click.argument("version", required=False)
    def fake_attach(feature_identifier, version):
        seen["attach"].append((feature_identifier, version))

    monkeypatch.setattr(release, "run_release_pipeline", pipeline)
    monkeypatch.setattr(release, "confirm_single_channel", lambda *a, **k: None)
    monkeypatch.setattr(fr, "_origin_or", lambda path, org, repo: (org, repo))
    monkeypatch.setattr(
        feature_contract,
        "update_contract",
        lambda path, ns, name: seen["contract"].append((path, ns, name)),
    )
    monkeypatch.setattr(
        fr,
        "_build_bundle",
        lambda path, ns, name, version=None: seen["bundle"].append((ns, name)),
    )
    monkeypatch.setattr(
        fr,
        "create_versioned_snapshot",
        lambda ns, name, tag, workspace, repo=None: seen["snapshot"].append(
            (ns, name, tag)
        ),
    )
    monkeypatch.setattr(release, "get_repo_from_path", lambda path: None)
    monkeypatch.setattr(fr, "feature_attach", fake_attach)
    return seen


def _invoke(args, **kw):
    return CliRunner(mix_stderr=False).invoke(fr.feature_release, args, **kw)


class TestAttachOffer:
    def test_no_terminal_prints_the_attach_command_and_exits_0(self, calls):
        """A CI job running --bump must not be failed by the attach prompt."""
        result = _invoke([FEATURE, "v1.0.0"])

        assert result.exit_code == 0, result.output + result.stderr
        assert "Aborted" not in result.output + result.stderr
        assert calls["attach"] == []
        assert f"splent feature:attach splent_io/{FEATURE} v1.0.0" in result.output

    def test_terminal_prompt_defaults_to_yes_and_attaches_the_v_tag(
        self, calls, monkeypatch
    ):
        monkeypatch.setattr(fr, "_interactive", lambda: True)

        result = _invoke([FEATURE, "1.0.0"], input="\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert f"Attach {FEATURE}@v1.0.0 to test_app?" in result.output
        assert calls["attach"] == [(f"splent_io/{FEATURE}", "v1.0.0")]

    def test_terminal_prompt_declined_attaches_nothing(self, calls, monkeypatch):
        monkeypatch.setattr(fr, "_interactive", lambda: True)

        result = _invoke([FEATURE, "1.0.0"], input="n\n")

        assert result.exit_code == 0
        assert calls["attach"] == []

    def test_attach_flag_pins_the_released_tag_without_asking(self, calls):
        result = _invoke([FEATURE, "1.0.0", "--attach"])

        assert result.exit_code == 0, result.output + result.stderr
        assert "Attach " not in result.output
        assert calls["attach"] == [(f"splent_io/{FEATURE}", "v1.0.0")]

    def test_a_short_name_attaches_the_feature_it_resolved_to(self, calls):
        """Not the name typed: attach clones namespace/name from the forge,
        and there is no repository called notes."""
        result = _invoke(["notes", "1.0.0", "--attach"])

        assert result.exit_code == 0, result.output + result.stderr
        assert calls["attach"] == [(f"splent_io/{FEATURE}", "v1.0.0")]


class TestForgeOff:
    def test_no_forge_skips_the_snapshot(self, calls):
        result = _invoke([FEATURE, "v1.0.0", "--no-forge"])

        assert calls["snapshot"] == []
        assert "snapshot SKIPPED" in result.output

    def test_no_forge_release_skips_attach_and_exits_0(self, calls, monkeypatch):
        """The tag never left the machine, so feature:attach could only fail."""
        monkeypatch.setattr(fr, "_interactive", lambda: True)

        result = _invoke([FEATURE, "v1.0.0", "--no-forge"], input="\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert calls["attach"] == []
        assert "Attach " not in result.output
        assert f"splent release:resume {FEATURE}" in result.output
        assert f"splent feature:attach splent_io/{FEATURE} v1.0.0" in result.output

    def test_no_forge_with_attach_flag_warns_and_does_not_attach(self, calls):
        result = _invoke([FEATURE, "v1.0.0", "--no-forge", "--attach"])

        assert result.exit_code == 0, result.output + result.stderr
        assert calls["attach"] == []
        assert "--attach ignored" in result.output

    def test_package_without_forge_does_not_suggest_release_resume(
        self, calls, ws, monkeypatch
    ):
        """release:resume publishes to the same declared channels, so it never
        pushes the tag of a package that does not publish to the forge."""
        monkeypatch.setattr(fr, "_interactive", lambda: True)
        (ws / FEATURE / "pyproject.toml").write_text(
            f'[project]\nname = "{FEATURE}"\nversion = "0.0.1"\n'
            "[tool.splent.contract]\n"
            '[tool.splent.release]\nchannels = ["pypi"]\n'
        )

        result = _invoke([FEATURE, "v1.0.0", "--attach"], input="\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert calls["attach"] == []
        assert calls["snapshot"] == []
        assert "release:resume" not in result.output
        assert "--no-forge" not in result.output
        assert "this package does not publish to the forge" in result.output
        assert "--attach ignored" in result.output

    def test_forge_on_snapshots_the_v_tag(self, calls):
        _invoke([FEATURE, "1.0.0", "--attach"])

        assert calls["snapshot"] == [("splent_io", FEATURE, "v1.0.0")]


class TestPipelineHooks:
    def test_pre_commit_hook_refreshes_the_contract(self, calls, ws):
        _invoke([FEATURE, "v1.0.0", "--attach"])

        assert calls["contract"] == [(str(ws / FEATURE), "splent_io", FEATURE)]

    def test_a_valid_specifier_lets_the_release_through(self, calls, ws):
        with open(ws / FEATURE / "pyproject.toml", "a") as f:
            f.write(
                '\n[tool.splent.contract.requires]\nfeatures_manual = ["auth>=1.20.0"]\n'
            )

        result = _invoke([FEATURE, "v1.0.0", "--attach"])

        assert result.exit_code == 0, result.output + result.stderr
        assert calls["contract"] == [(str(ws / FEATURE), "splent_io", FEATURE)]

    def test_version_and_bump_together_exit_2(self, calls):
        result = _invoke([FEATURE, "v1.0.0", "--bump", "patch"])

        assert result.exit_code == 2
        assert "Pass either a VERSION or --bump, not both." in result.stderr


class TestProductRequirement:
    def test_dry_run_needs_no_product(self, calls, monkeypatch):
        monkeypatch.delenv("SPLENT_APP", raising=False)
        rehearsed = []
        monkeypatch.setattr(fr, "_dry_run", lambda **kw: rehearsed.append(kw))

        result = _invoke([FEATURE, "v1.0.0", "--dry-run"])

        assert result.exit_code == 0, result.output + result.stderr
        assert "No product selected" not in result.output
        assert len(rehearsed) == 1

    def test_real_release_still_needs_a_product(self, calls, monkeypatch):
        monkeypatch.delenv("SPLENT_APP", raising=False)
        published = []
        monkeypatch.setattr(
            release, "run_release_pipeline", lambda *a, **k: published.append(a)
        )

        result = _invoke([FEATURE, "v1.0.0"])

        assert result.exit_code == 1
        assert "No product selected" in result.output
        assert published == []


class TestDryRunWizard:
    def test_dry_run_wizard_reports_unfinished_instead_of_stopping(
        self, calls, monkeypatch
    ):
        """The rehearsal's gate reports an unfinished release; the wizard's
        early copy of that check must not end the rehearsal first."""
        monkeypatch.setattr(fr, "_interactive", lambda: True)
        monkeypatch.setattr(release, "read_current_version", lambda *a, **k: "v0.1.0")

        def unfinished(*a, **k):
            raise SystemExit(1)

        monkeypatch.setattr(release, "guard_incomplete_release", unfinished)
        monkeypatch.setattr(
            release_dry_run, "read_git_state", lambda *a, **k: SimpleNamespace()
        )
        rehearsed = []

        def rehearse(**kw):
            rehearsed.append(kw)
            return SimpleNamespace(blockers=["the previous release is unfinished"])

        monkeypatch.setattr(release_dry_run, "rehearse_feature_release", rehearse)

        result = _invoke([FEATURE, "--dry-run"], input="1\ny\n")

        assert len(rehearsed) == 1, result.output + result.stderr
        assert rehearsed[0]["version"] == "v0.1.1"
        assert result.exit_code == 1


def test_forge_constant_is_what_the_command_checks():
    assert release_gate.FORGE in release_gate.DEFAULT_CHANNELS
