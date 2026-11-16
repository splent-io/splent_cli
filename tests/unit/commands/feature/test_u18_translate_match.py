"""feature:translate <feature> targets exactly one feature and reports failure.

The feature argument used to be a substring test, so 'search' also processed
splent_feature_elasticsearch. An unknown feature and a failed pybabel step
exited 0. pybabel is mocked at the subprocess boundary.
"""

import subprocess
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_translate import feature_translate

MOD = "splent_cli.commands.feature.feature_translate"


def _completed(returncode=0, stdout="ok", stderr=""):
    cp = MagicMock(spec=subprocess.CompletedProcess)
    cp.returncode = returncode
    cp.stdout = stdout
    cp.stderr = stderr
    return cp


@pytest.fixture
def translate_workspace(tmp_path, monkeypatch):
    """Product with two editable features whose names overlap."""
    names = [
        "splent_feature_search",
        "splent_feature_elasticsearch",
        "splent_feature_projects",
        "splent_feature_research_projects",
    ]
    for name in names:
        src = tmp_path / name / "src" / "splent_io" / name
        (src / "templates").mkdir(parents=True)
        (src / "__init__.py").write_text("")
    product = tmp_path / "test_app"
    product.mkdir()
    entries = ", ".join(f'"splent-io/{n}"' for n in names)
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        f"[tool.splent]\nfeatures = [{entries}]\n"
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return tmp_path


def _invoke(args, run_result=None, side_effect=None):
    with (
        patch(f"{MOD}.importlib.util.find_spec", return_value=object()),
        patch(
            "splent_cli.utils.proc.subprocess.run",
            return_value=run_result or _completed(),
            side_effect=side_effect,
        ) as run,
    ):
        result = CliRunner(mix_stderr=False).invoke(feature_translate, args)
    return result, run


def _extracted(result):
    return [
        line.split(":")[0].strip()
        for line in result.output.splitlines()
        if "extracted to" in line
    ]


@pytest.mark.parametrize(
    "ref",
    [
        "search",
        "splent_feature_search",
        "splent-io/splent_feature_search",
        "splent_io/search",
        "search@v1.0.0",
    ],
)
def test_translate_exact_feature_match(translate_workspace, ref):
    result, _ = _invoke([ref, "--extract"])
    assert result.exit_code == 0, result.output + result.stderr
    assert _extracted(result) == ["splent_feature_search"]


def test_translate_projects_does_not_hit_research_projects(translate_workspace):
    result, _ = _invoke(["projects", "--extract"])
    assert result.exit_code == 0, result.output + result.stderr
    assert _extracted(result) == ["splent_feature_projects"]


def test_translate_without_ref_processes_all(translate_workspace):
    result, _ = _invoke(["--extract"])
    assert result.exit_code == 0, result.output + result.stderr
    assert len(_extracted(result)) == 4


def test_translate_unknown_feature_exits_1(translate_workspace):
    result, run = _invoke(["nosuch", "--extract"])
    assert result.exit_code == 1
    assert "nosuch" in result.output + result.stderr
    assert "not declared" in result.output + result.stderr
    run.assert_not_called()


def test_translate_exit_nonzero_on_extract_failure(translate_workspace):
    result, _ = _invoke(
        ["search", "--extract"], run_result=_completed(returncode=1, stderr="boom")
    )
    assert result.exit_code == 1
    assert "extract failed" in result.output


def test_translate_exit_nonzero_on_compile_failure(translate_workspace):
    po_dir = (
        translate_workspace
        / "splent_feature_search"
        / "src"
        / "splent_io"
        / "splent_feature_search"
        / "translations"
        / "es"
        / "LC_MESSAGES"
    )
    po_dir.mkdir(parents=True)
    (po_dir / "messages.po").write_text("")
    result, _ = _invoke(["--compile"], run_result=_completed(returncode=1))
    assert result.exit_code == 1
    assert "compile failed" in result.output


def test_translate_ref_without_editable_source_exits_1(tmp_path, monkeypatch):
    product = tmp_path / "test_app"
    product.mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "test_app"\nversion = "1.0.0"\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_auth@v1.0.0"]\n'
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    result, run = _invoke(["auth", "--extract"])
    assert result.exit_code == 1
    assert "no editable source" in result.output
    run.assert_not_called()


def test_translate_ref_with_no_features_declared_exits_1(product_workspace):
    # product_workspace (shared fixture) declares no features at all.
    result, run = _invoke(["auth", "--extract"])
    assert result.exit_code == 1
    assert "not declared" in result.output + result.stderr
    run.assert_not_called()


# A feature the product does not declare is translated in its working copy:
# its translations are its own files, and agents ran pybabel by hand.


def _working_copy(workspace, name, namespace="splent_io"):
    root = workspace / name
    (root / "src" / namespace / name / "templates").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    return root


def test_an_undeclared_working_copy_is_translated(translate_workspace):
    _working_copy(translate_workspace, "splent_feature_notes")

    result, run = _invoke(["notes", "--extract"])

    assert result.exit_code == 0, result.output + result.stderr
    assert _extracted(result) == ["splent_feature_notes"]
    assert run.call_args.kwargs["cwd"] == str(
        translate_workspace / "splent_feature_notes"
    )


def test_no_product_is_needed_to_name_a_working_copy(tmp_path, monkeypatch):
    _working_copy(tmp_path, "splent_feature_notes")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.delenv("SPLENT_APP", raising=False)
    monkeypatch.setattr(
        "splent_cli.services.context.is_detached", lambda: True, raising=True
    )

    result, _ = _invoke(["splent-io/notes", "--extract"])

    assert result.exit_code == 0, result.output + result.stderr
    assert _extracted(result) == ["splent_feature_notes"]


def test_without_a_feature_a_product_is_still_needed(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setattr("splent_cli.services.context.is_detached", lambda: True)

    result, run = _invoke(["--extract"])

    assert result.exit_code == 1
    assert "No product selected" in result.output
    run.assert_not_called()


def test_a_namespace_must_be_the_working_copys(translate_workspace):
    _working_copy(translate_workspace, "splent_feature_notes")

    result, run = _invoke(["other-org/notes", "--extract"])

    assert result.exit_code == 1
    assert "no working copy at the workspace root" in result.output
    run.assert_not_called()
