"""feature:test delegation, level selection, failure exit and feature lookup."""

import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from splent_cli.commands.feature import feature_test


# ---------------------------------------------------------------------------
# P06-05: delegation to the web container
# ---------------------------------------------------------------------------


@pytest.fixture
def delegating(monkeypatch):
    monkeypatch.setattr(feature_test.context, "require_app", lambda: "app")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    # Who the exec runs as has tests of its own (test_feature_test_user.py).
    monkeypatch.setattr(feature_test, "workspace_user", lambda container: [])


def test_not_running_refuses_with_the_documented_message(
    monkeypatch, capsys, delegating
):
    calls = []
    monkeypatch.setattr(feature_test, "_container_running", lambda name: False)
    monkeypatch.setattr(feature_test, "run", lambda cmd, **k: calls.append(cmd))

    with pytest.raises(SystemExit) as exc:
        feature_test._delegate_to_web_container(["auth"])

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "app_web is not running" in out
    assert "splent product:up --dev" in out
    assert calls == []


@pytest.mark.parametrize("rc", [0, 1, 3, 5])
def test_the_container_exit_code_is_propagated(monkeypatch, delegating, rc):
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.setattr(
        feature_test, "run", lambda cmd, **k: SimpleNamespace(returncode=rc)
    )

    with pytest.raises(SystemExit) as exc:
        feature_test._delegate_to_web_container([])

    assert exc.value.code == rc


def test_the_docker_exec_argv(monkeypatch, delegating):
    calls = []
    monkeypatch.setattr(feature_test, "_container_running", lambda name: True)
    monkeypatch.setattr(
        feature_test,
        "run",
        lambda cmd, **k: calls.append((cmd, k)) or SimpleNamespace(returncode=0),
    )
    argv = feature_test._passthrough_args(
        "auth",
        "login and not 'slow'",
        True,
        (("unit", True), ("integration", False), ("load", True)),
    )

    with pytest.raises(SystemExit):
        feature_test._delegate_to_web_container(argv)

    cmd, kwargs = calls[0]
    # The product's name and its folder, which are the same here.
    assert cmd[:9] == [
        "docker",
        "exec",
        "-i",
        "-e",
        "SPLENT_APP=app",
        "-e",
        "SPLENT_APP_DIR=app",
        "app_web",
        "bash",
    ]
    assert cmd[9] == "-lc"
    assert len(cmd) == 11
    assert _the_command_in(cmd[10]) == [
        "splent",
        "feature:test",
        "auth",
        "-k",
        "login and not 'slow'",
        "-v",
        "--unit",
        "--load",
    ]
    assert kwargs.get("check") is False


def _the_command_in(script):
    """The feature:test command line the in-container script runs."""
    line = next(s for s in script.splitlines() if s.endswith(" ) </dev/null &"))
    return shlex.split(line.removeprefix("( ").removesuffix(" ) </dev/null &"))


def test_passthrough_args_without_anything():
    assert feature_test._passthrough_args(None, None, False, (("unit", False),)) == []


def test_inside_the_product_container_nothing_is_delegated(
    runner, workspace, monkeypatch
):
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    monkeypatch.setattr(feature_test, "declaring_product", lambda ref: "app")
    steps = []
    monkeypatch.setattr(
        feature_test,
        "_delegate_to_web_container",
        lambda argv: pytest.fail("must not delegate inside the container"),
    )
    monkeypatch.setattr(
        feature_test, "_validate_testing_environment", lambda: steps.append("guard")
    )
    monkeypatch.setattr(
        feature_test, "_get_feature_roots", lambda ref: steps.append(ref) or []
    )

    result = runner.invoke(feature_test.feature_test, ["auth"])

    assert result.exit_code == 0, result.output
    # The feature is looked up first, so an undeclared one is refused before
    # the guard builds the app.
    assert steps == ["auth", "guard"]
    assert "No test directories found" in result.output


def test_from_the_cli_container_the_command_delegates(runner, workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_CONTAINER", "cli")
    monkeypatch.setattr(feature_test, "declaring_product", lambda ref: "app")
    seen = []

    def fake_delegate(argv):
        seen.append(argv)
        raise SystemExit(4)

    monkeypatch.setattr(feature_test, "_delegate_to_web_container", fake_delegate)
    monkeypatch.setattr(
        feature_test,
        "_validate_testing_environment",
        lambda: pytest.fail("the guard runs in the container, not here"),
    )

    result = runner.invoke(
        feature_test.feature_test, ["auth", "--functional", "-k", "x"]
    )

    assert result.exit_code == 4
    assert seen == [["auth", "-k", "x", "--functional"]]


# ---------------------------------------------------------------------------
# P06-15: level selection, failure exit, rc 5, empty levels
# ---------------------------------------------------------------------------


def test_default_levels():
    assert feature_test._resolve_levels(False, False, False, False, False) == (
        "unit",
        "integration",
        "functional",
    )


def test_explicit_levels_keep_the_execution_order():
    assert feature_test._resolve_levels(False, True, False, True, True) == (
        "integration",
        "e2e",
        "load",
    )
    assert feature_test._resolve_levels(True, False, False, False, False) == ("unit",)


def _tests_tree(root: Path, layout: dict) -> Path:
    tests = root / "src" / "splent_io" / "splent_feature_notes" / "tests"
    for rel, content in layout.items():
        path = tests / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return tests


def _run_levels(workspace, tests, levels, rcs):
    calls = []
    codes = iter(rcs)

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=next(codes))

    from unittest.mock import patch

    with (
        patch.object(feature_test, "feature_src_dirs", return_value=[]),
        patch.object(feature_test, "run", side_effect=fake_run),
    ):
        feature_test._run_pytest(
            [("splent_feature_notes", tests, workspace)], levels, None, False
        )
    return calls


def test_levels_that_cannot_clash_share_one_run(workspace, capsys):
    tests = _tests_tree(workspace, {"unit/test_a.py": "", "integration/test_b.py": ""})

    calls = _run_levels(workspace, tests, ("unit", "integration"), [0])

    assert len(calls) == 1
    cmd = calls[0][0]
    assert cmd[1].endswith("unit") and cmd[2].endswith("integration")
    assert "Test runs: 1 passed." in capsys.readouterr().out


def test_a_failing_level_exits_1(workspace, capsys):
    # Same file name in both levels: pytest cannot collect them together.
    tests = _tests_tree(
        workspace,
        {"unit/test_a.py": "", "integration/test_a.py": ""},
    )

    with pytest.raises(SystemExit) as exc:
        _run_levels(workspace, tests, ("unit", "integration"), [0, 1])

    assert exc.value.code == 1
    assert "Test runs: 1 passed, 1 failed." in capsys.readouterr().out


def test_no_tests_collected_counts_as_skipped(workspace, capsys):
    tests = _tests_tree(workspace, {"unit/test_a.py": "", "functional/test_a.py": ""})

    _run_levels(workspace, tests, ("unit", "functional"), [0, 5])

    assert "Test runs: 1 passed, 1 skipped." in capsys.readouterr().out


def test_only_the_selected_levels_run(workspace):
    tests = _tests_tree(workspace, {"unit/test_a.py": "", "integration/test_b.py": ""})

    calls = _run_levels(workspace, tests, ("integration",), [0])

    assert len(calls) == 1
    assert calls[0][0][1].endswith("integration")


def test_load_level_with_only_locustfile_warns(workspace, capsys):
    tests = _tests_tree(
        workspace, {"load/__init__.py": "", "load/locustfile.py": "# locust\n"}
    )

    calls = _run_levels(workspace, tests, ("load",), [])

    out = capsys.readouterr().out
    assert calls == []
    assert "no test_*.py files" in out
    assert "splent product:locust notes" in out
    # Nothing ran, so nothing may read as a green "0 passed".
    assert "0 passed" not in out
    assert "No tests ran" in out


def test_an_empty_selected_level_is_reported(workspace, capsys):
    tests = _tests_tree(
        workspace, {"unit/test_a.py": "", "integration/__init__.py": ""}
    )

    calls = _run_levels(workspace, tests, ("unit", "integration"), [0])

    out = capsys.readouterr().out
    assert len(calls) == 1
    assert "integration" in out and "no test_*.py files" in out
    assert "splent product:locust" not in out
    assert "Test runs: 1 passed." in out


def test_a_missing_level_directory_stays_quiet(workspace, capsys):
    tests = _tests_tree(workspace, {"unit/test_a.py": ""})

    _run_levels(workspace, tests, ("unit", "e2e"), [0])

    assert "no test_*.py files" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Feature lookup: declared refs, normalisation, FW-12, P06-19
# ---------------------------------------------------------------------------


DECLARED = [
    "splent-io/splent_feature_auth@v1.12.0",
    "splent-io/splent_feature_notes",
]


def _pinned(workspace, name, version):
    """The release the product pins, in the cache, and the product's link to it."""
    snapshot = (
        workspace / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    )
    (snapshot / "src" / "splent_io" / name).mkdir(parents=True)
    links = workspace / "app" / "features" / "splent_io"
    links.mkdir(parents=True, exist_ok=True)
    (links / f"{name}@{version}").symlink_to(snapshot)
    return snapshot


def _editable(workspace, folder, name):
    """A working copy at the root: a feature by its contract, whatever the folder."""
    root = workspace / folder
    (root / "src" / "splent_io" / name).mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n\n[tool.splent.contract]\n'
    )
    return root


@pytest.fixture
def declared(workspace, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "app")
    (workspace / "app").mkdir()
    _pinned(workspace, "splent_feature_auth", "v1.12.0")
    _editable(workspace, "splent_feature_notes", "splent_feature_notes")
    monkeypatch.setattr(
        feature_test, "get_features_from_pyproject", lambda: list(DECLARED)
    )
    return workspace


@pytest.mark.parametrize(
    "ref",
    [
        "auth",
        "splent_feature_auth",
        "splent-io/splent_feature_auth",
        "splent_io/splent_feature_auth",
        "splent_feature_auth@v1.12.0",
        "splent-io/splent_feature_auth@v1.12.0",
    ],
)
def test_namespaced_and_versioned_refs_match(declared, ref):
    roots = feature_test._get_feature_roots(ref)

    assert [pkg for pkg, _ in roots] == ["splent_feature_auth"]


def test_all_declared_features_without_a_ref(declared):
    roots = feature_test._get_feature_roots(None)

    assert [pkg for pkg, _ in roots] == ["splent_feature_auth", "splent_feature_notes"]


def test_a_different_version_is_rejected(declared, capsys):
    with pytest.raises(SystemExit) as exc:
        feature_test._get_feature_roots("auth@v1.0.0")

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "v1.0.0" in out and "v1.12.0" in out


def test_a_version_on_an_unpinned_feature_is_rejected(declared, capsys):
    with pytest.raises(SystemExit) as exc:
        feature_test._get_feature_roots("notes@v2.0.0")

    assert exc.value.code == 1
    assert "v2.0.0" in capsys.readouterr().out


def test_a_different_namespace_is_rejected(declared, capsys):
    with pytest.raises(SystemExit) as exc:
        feature_test._get_feature_roots("other-org/splent_feature_auth")

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "other_org" in out


def test_undeclared_feature_is_refused_clearly(declared, capsys):
    (declared / "splent_feature_careers" / "src").mkdir(parents=True)

    with pytest.raises(SystemExit) as exc:
        feature_test._get_feature_roots("careers")

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "'splent_feature_careers' is not declared in app" in out
    assert "splent feature:add" in out
    # The message names what the user typed, normalised, never a mangled ref.
    assert "splent_feature_splent" not in out


def test_undeclared_namespaced_ref_names_the_feature(declared, capsys):
    with pytest.raises(SystemExit):
        feature_test._get_feature_roots("splent-io/splent_feature_careers")

    out = capsys.readouterr().out
    assert "'splent_feature_careers' is not declared" in out


def test_an_undeclared_feature_nowhere_in_the_workspace_is_refused(
    runner, declared, monkeypatch
):
    # Undeclared, so its tests would run in a neutral app, and there is no
    # copy of it to run them from. The product's app is never built.
    monkeypatch.setenv("SPLENT_CONTAINER", "product")
    monkeypatch.setattr(feature_test.context, "require_app", lambda: "app")
    monkeypatch.setattr(
        feature_test,
        "_validate_testing_environment",
        lambda: pytest.fail("the app must not be built for an undeclared feature"),
    )

    result = runner.invoke(feature_test.feature_test, ["careers"])

    assert result.exit_code == 1
    assert "There is no copy of splent_feature_careers in the workspace" in (
        result.output
    )


def test_a_feature_missing_on_disk_is_skipped_with_a_warning(
    workspace, monkeypatch, capsys
):
    monkeypatch.setenv("SPLENT_APP", "app")
    (workspace / "app").mkdir()
    _editable(workspace, "splent_feature_notes", "splent_feature_notes")
    monkeypatch.setattr(
        feature_test, "get_features_from_pyproject", lambda: list(DECLARED)
    )

    roots = feature_test._get_feature_roots(None)

    assert [pkg for pkg, _ in roots] == ["splent_feature_notes"]
    assert "splent_feature_auth not found on disk" in capsys.readouterr().out


def test_no_declared_features_exits_1(workspace, monkeypatch, capsys):
    monkeypatch.setenv("SPLENT_APP", "app")
    monkeypatch.setattr(feature_test, "get_features_from_pyproject", lambda: [])

    with pytest.raises(SystemExit) as exc:
        feature_test._get_feature_roots(None)

    assert exc.value.code == 1
    assert "No features declared" in capsys.readouterr().out
