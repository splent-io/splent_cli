"""product:validate checks a candidate pyproject and a candidate model, and
names why a selection is not satisfiable.

- --pyproject read the candidate in phases 1 and 4 to 6, and the product's
  own features (and features/ links) in phases 2 and 3, so checking a
  candidate needed a scratch product.
- --model checks against another version of the line without editing the
  model's working copy, which the pilot product had to copy the whole
  workspace to do.
- Phase 1 said "NOT satisfiable" and nothing else.
"""

import textwrap

import pytest
from click.testing import CliRunner

from splent_cli.commands.product.product_validate import product_validate

APP = "test_app"

MODEL = """
features
	app
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
		optional
			signup {org 'splent-io', package 'splent_feature_signup'}
			rating {org 'splent-io', package 'splent_feature_rating'}
			artefacts
				or
					files {org 'splent-io', package 'splent_feature_files'}
					models {org 'splent-io', package 'splent_feature_models'}
constraints
	rating => signup
"""


MANDATORY_GROUP = """features
	app
		mandatory
			auth {org 'splent-io', package 'splent_feature_auth'}
			artefacts
				or
					files {org 'splent-io', package 'splent_feature_files'}
					models {org 'splent-io', package 'splent_feature_models'}
		optional
			signup {org 'splent-io', package 'splent_feature_signup'}
			rating {org 'splent-io', package 'splent_feature_rating'}
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    pytest.importorskip("flamapy")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", APP)
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / ".env").write_text(f"SPLENT_APP={APP}\n")
    for name in ("auth", "signup", "rating", "files", "models"):
        root = tmp_path / f"splent_feature_{name}"
        (root / "src" / "splent_io" / f"splent_feature_{name}").mkdir(parents=True)
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "splent_feature_{name}"\n'
        )
    root = tmp_path / APP
    (root / "uvl").mkdir(parents=True)
    (root / "uvl" / "app.uvl").write_text(textwrap.dedent(MODEL).lstrip())
    return tmp_path


def _pyproject(features):
    listed = ", ".join(f'"splent-io/splent_feature_{f}"' for f in ["auth", *features])
    return (
        f'[project]\nname = "{APP}"\n\n'
        f"[tool.splent]\nfeatures = [{listed}]\n\n"
        '[tool.splent.uvl]\nfile = "app.uvl"\n'
    )


def validate(*args):
    result = CliRunner(mix_stderr=False).invoke(product_validate, list(args))
    return result, result.output + (result.stderr or "")


class TestWhyNotSatisfiable:
    def test_a_violated_constraint_is_named(self, ws):
        (ws / APP / "pyproject.toml").write_text(_pyproject(["rating"]))

        result, out = validate("--only", "config")

        assert result.exit_code == 2, out
        assert "NOT satisfiable" in out
        assert (
            "the constraint rating => signup does not hold: rating is selected, "
            "signup is not"
        ) in out

    def test_an_or_group_without_a_child_is_named(self, ws):
        """filehub's tipo_artefacto: a mandatory or-group of the line none of
        whose children the product declares."""
        (ws / APP / "pyproject.toml").write_text(_pyproject([]))
        candidate = ws / "candidate.uvl"
        candidate.write_text(MANDATORY_GROUP)

        result, out = validate("--only", "config", "--model", str(candidate))

        assert result.exit_code == 2, out
        assert (
            "artefacts (or-group: files, models) has no selected child "
            "(it is mandatory under app)"
        ) in out


class TestACandidateModel:
    def test_it_is_checked_and_the_working_model_is_left_alone(self, ws):
        (ws / APP / "pyproject.toml").write_text(_pyproject(["signup", "rating"]))
        before = (ws / APP / "uvl" / "app.uvl").read_text()
        candidate = ws / "next.uvl"
        candidate.write_text(before.replace("rating => signup", "rating => !signup"))

        ok, ok_out = validate("--only", "config")
        refused, refused_out = validate("--only", "config", "--model", str(candidate))

        assert ok.exit_code == 0, ok_out
        assert refused.exit_code == 2, refused_out
        assert f"Model: {candidate}" in refused_out
        assert "!signup" in refused_out or "signup" in refused_out
        assert (ws / APP / "uvl" / "app.uvl").read_text() == before

    def test_a_model_that_does_not_exist_is_refused(self, ws):
        (ws / APP / "pyproject.toml").write_text(_pyproject([]))
        result, out = validate("--model", str(ws / "missing.uvl"))
        assert result.exit_code == 2
        assert "does not exist" in out


class TestACandidatePyproject:
    def _imports(self, ws, importer, imported):
        src = ws / f"splent_feature_{importer}" / "src" / "splent_io"
        (src / f"splent_feature_{importer}" / "services.py").write_text(
            f"from splent_io.splent_feature_{imported}.services import X\n"
        )

    def test_phase_3_reads_the_features_it_declares(self, ws):
        """The product declares auth alone and has no features/ links; the
        candidate adds files, which imports rating with no constraint."""
        (ws / APP / "pyproject.toml").write_text(_pyproject([]))
        self._imports(ws, "files", "rating")
        candidate = ws / "candidate.toml"
        candidate.write_text(_pyproject(["files", "rating", "signup"]))

        own, own_out = validate("--only", "deps")
        result, out = validate("--only", "deps", "--pyproject", str(candidate))

        assert own.exit_code == 0, own_out
        assert result.exit_code == 2, out
        assert "files imports rating (UNDECLARED" in out

    def test_phase_2_reads_the_features_it_declares(self, ws, monkeypatch):
        (ws / APP / "pyproject.toml").write_text(_pyproject([]))
        for name in ("files", "models"):
            pyproject = ws / f"splent_feature_{name}" / "pyproject.toml"
            pyproject.write_text(
                pyproject.read_text()
                + '\n[tool.splent.contract.provides]\nroutes = ["/records/<pid>"]\n'
            )
        candidate = ws / "candidate.toml"
        candidate.write_text(_pyproject(["files", "models"]))

        own, own_out = validate("--only", "compat")
        result, out = validate("--only", "compat", "--pyproject", str(candidate))

        assert own.exit_code == 0, own_out
        assert result.exit_code == 2, out
        assert "/records/<pid>" in out

    def test_what_the_contract_requires_needs_no_rule(self, ws):
        self._imports(ws, "files", "rating")
        contract = ws / "splent_feature_files" / "pyproject.toml"
        contract.write_text(
            contract.read_text()
            + '\n[tool.splent.contract.requires]\nfeatures = ["rating>=0.1"]\n'
        )
        (ws / APP / "pyproject.toml").write_text(_pyproject([]))
        candidate = ws / "candidate.toml"
        candidate.write_text(_pyproject(["files", "rating", "signup"]))

        result, out = validate("--only", "deps", "--pyproject", str(candidate))

        assert result.exit_code == 0, out
        assert "Every import is declared" in out
