"""Tests for the pre-flight guard service.

Hardened behavior under test: a crash inside the SAT checker or the contract
(compat) checker must NOT be swallowed and reported as a clean PASS.
``run_preflight`` must return False when an underlying check raises, while a
genuinely clean / satisfiable config returns True.

All real work (SAT solving, contract parsing, network) is mocked at the
boundary so the suite needs no docker / git / network / solver. The internal
check functions are imported inside ``run_preflight`` from their defining
modules, so we patch them at those source modules.
"""

from unittest.mock import patch

import pytest


# Patch targets — run_preflight does a late `from ... import` inside the body,
# which binds to the attributes on these source modules.
SAT = "splent_cli.commands.product.product_validate._run_sat_check"
COMPAT = "splent_cli.commands.product.product_validate._run_compat_check"
READ_APP = "splent_cli.commands.uvl.uvl_utils.read_splent_app"
LOAD_PYPROJECT = "splent_cli.commands.uvl.uvl_utils.load_pyproject"


def _make_product(tmp_path, *, app="test_app", features=None):
    """Create a minimal product dir with a pyproject.toml and return WORKING_DIR.

    `features` is a list placed under [tool.splent].features.
    """
    product_dir = tmp_path / app
    product_dir.mkdir(parents=True, exist_ok=True)
    pyproject = product_dir / "pyproject.toml"
    feats = features or []
    feats_toml = ", ".join(f'"{f}"' for f in feats)
    pyproject.write_text(f"[tool.splent]\nfeatures = [{feats_toml}]\n")
    return product_dir


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Set up WORKING_DIR + SPLENT_APP pointing at a real product dir."""
    _make_product(tmp_path, app="test_app")
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    # Avoid the .env fallback in read_splent_app reading the real workspace.
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    return tmp_path


def _import_preflight():
    from splent_cli.services.preflight import run_preflight

    return run_preflight


# ---------------------------------------------------------------------------
# Hardened behavior: a checker crash must never read as a clean PASS.
# ---------------------------------------------------------------------------


def test_sat_checker_crash_is_not_reported_as_pass(env):
    """If the SAT checker raises, run_preflight must return False (not True)."""
    run_preflight = _import_preflight()

    with (
        patch(SAT, side_effect=RuntimeError("solver exploded")),
        patch(COMPAT, return_value=([], [], [])),
    ):
        result = run_preflight(interactive=False)

    assert result is False


def test_sat_checker_crash_surfaces_message_not_traceback(env):
    """The crash is reported cleanly in interactive output (no raw traceback)."""
    run_preflight = _import_preflight()

    import click

    @click.command()
    def cmd():
        ok = run_preflight(interactive=True)
        # Bubble the boolean out as exit code so we can assert on it too.
        raise SystemExit(0 if ok else 2)

    from click.testing import CliRunner

    with (
        patch(SAT, side_effect=RuntimeError("solver exploded")),
        patch(COMPAT, return_value=([], [], [])),
    ):
        res = CliRunner(mix_stderr=False).invoke(cmd, standalone_mode=False)

    # run_preflight returned False -> our cmd exits 2.
    assert res.exit_code == 2
    out = res.output + (res.stderr or "")
    assert "Traceback" not in out
    assert "crash" in out.lower()


def test_contract_checker_crash_is_not_reported_as_pass(env):
    """If the contract checker raises, run_preflight must return False.

    An empty ``errors`` list reads as a clean PASS; a crash must not be
    swallowed into that.
    """
    run_preflight = _import_preflight()

    with (
        patch(SAT, return_value=(True, [], None, None)),
        patch(COMPAT, side_effect=ValueError("contract parser exploded")),
    ):
        result = run_preflight(interactive=False)

    assert result is False


def test_contract_checker_crash_surfaces_clean_message(env):
    run_preflight = _import_preflight()

    import click
    from click.testing import CliRunner

    @click.command()
    def cmd():
        ok = run_preflight(interactive=True)
        raise SystemExit(0 if ok else 2)

    with (
        patch(SAT, return_value=(True, [], None, None)),
        patch(COMPAT, side_effect=ValueError("contract parser exploded")),
    ):
        res = CliRunner(mix_stderr=False).invoke(cmd, standalone_mode=False)

    assert res.exit_code == 2
    out = res.output + (res.stderr or "")
    assert "Traceback" not in out
    assert "contract" in out.lower() and "crash" in out.lower()


def test_both_checkers_crash_returns_false(env):
    run_preflight = _import_preflight()

    with (
        patch(SAT, side_effect=RuntimeError("boom")),
        patch(COMPAT, side_effect=RuntimeError("bang")),
    ):
        assert run_preflight(interactive=False) is False


# ---------------------------------------------------------------------------
# Happy path: a genuinely clean / satisfiable config returns True.
# ---------------------------------------------------------------------------


def test_clean_config_returns_true(env):
    """SAT satisfiable + no contract errors -> True."""
    run_preflight = _import_preflight()

    with (
        patch(SAT, return_value=(True, ["feat_a"], None, None)),
        patch(COMPAT, return_value=([], [], [])),
    ):
        assert run_preflight(interactive=False) is True


def test_clean_config_with_warnings_still_returns_true(env):
    """Contract warnings (but no errors) do not fail pre-flight."""
    run_preflight = _import_preflight()

    findings = []
    errors = []
    warnings = [{"field": "x", "message": "heads up"}]

    with (
        patch(SAT, return_value=(True, [], None, None)),
        patch(COMPAT, return_value=(findings, errors, warnings)),
    ):
        assert run_preflight(interactive=False) is True


def test_unsatisfiable_sat_returns_false(env):
    """A real (non-crash) unsatisfiable result is a normal failure -> False."""
    run_preflight = _import_preflight()

    with (
        patch(SAT, return_value=(False, [], None, None)),
        patch(COMPAT, return_value=([], [], [])),
    ):
        assert run_preflight(interactive=False) is False


def test_contract_errors_return_false(env):
    """Genuine contract errors -> False (and not a crash path)."""
    run_preflight = _import_preflight()

    errors = [{"field": "db", "message": "incompatible engines"}]

    with (
        patch(SAT, return_value=(True, [], None, None)),
        patch(COMPAT, return_value=([], errors, [])),
    ):
        assert run_preflight(interactive=False) is False


# ---------------------------------------------------------------------------
# Phase 0 sanity guards short-circuit before the checkers run.
# ---------------------------------------------------------------------------


def test_duplicate_features_fail_before_checkers(env, tmp_path):
    """A duplicate feature entry fails pre-flight without invoking SAT/contract."""
    # Rewrite pyproject with a duplicate bare feature name.
    pyproject = tmp_path / "test_app" / "pyproject.toml"
    pyproject.write_text(
        "[tool.splent]\n"
        'features = ["org/splent_feature_auth", "org/splent_feature_auth@1.0.0"]\n'
    )

    run_preflight = _import_preflight()

    with patch(SAT) as msat, patch(COMPAT) as mcompat:
        result = run_preflight(interactive=False)

    assert result is False
    # Short-circuited: the checkers were never reached.
    msat.assert_not_called()
    mcompat.assert_not_called()


def test_build_mode_with_no_prod_features_passes(env):
    """With a clean SAT/contract and no prod features, build mode passes.

    Phase 3 has nothing to check here; TestFeatureReadiness below covers each
    of its branches.
    """
    run_preflight = _import_preflight()

    with (
        patch(SAT, return_value=(True, [], None, None)),
        patch(COMPAT, return_value=([], [], [])),
    ):
        # No features_prod in pyproject -> _check_features_ready returns True.
        assert run_preflight(interactive=False, build_mode=True) is True


# ---------------------------------------------------------------------------
# Phase 1 checks the selection of the environment being built.
# ---------------------------------------------------------------------------

# base and prodfeat cannot go together, so the prod selection (base plus
# features_prod) is unsatisfiable while the dev one (base plus features_dev)
# is fine. The model is read by the real SAT check, with flamapy.
_ENV_UVL = """features
    Root
        optional
            base
            devfeat
            prodfeat

constraints
    !(base & prodfeat)
"""


@pytest.fixture
def env_lists(tmp_path, monkeypatch):
    product_dir = tmp_path / "test_app"
    (product_dir / "uvl").mkdir(parents=True)
    (product_dir / "uvl" / "model.uvl").write_text(_ENV_UVL)
    (product_dir / "pyproject.toml").write_text(
        "[tool.splent]\n"
        'features = ["splent-io/splent_feature_base@v1.0.0"]\n'
        'features_dev = ["splent-io/splent_feature_devfeat@v1.0.0"]\n'
        'features_prod = ["splent-io/splent_feature_prodfeat@v1.0.0"]\n'
        "[tool.splent.uvl]\n"
        'file = "model.uvl"\n'
    )
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    return tmp_path


READY = "splent_cli.services.preflight._check_features_ready"


class TestSatCheckFollowsTheTargetEnvironment:
    def test_build_mode_checks_the_prod_selection(self, env_lists, monkeypatch):
        # A dev workspace: SPLENT_ENV says dev, the image is built from prod.
        monkeypatch.setenv("SPLENT_ENV", "dev")
        run_preflight = _import_preflight()

        with patch(COMPAT, return_value=([], [], [])), patch(READY, return_value=True):
            assert run_preflight(interactive=False, build_mode=True) is False

    def test_explicit_dev_checks_the_dev_selection(self, env_lists, monkeypatch):
        # A SPLENT_ENV=prod left behind by a deploy, then derive --dev.
        monkeypatch.setenv("SPLENT_ENV", "prod")
        run_preflight = _import_preflight()

        with patch(COMPAT, return_value=([], [], [])):
            assert run_preflight(interactive=False, env="dev") is True

    def test_explicit_prod_checks_the_prod_selection(self, env_lists, monkeypatch):
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        run_preflight = _import_preflight()

        with patch(COMPAT, return_value=([], [], [])):
            assert run_preflight(interactive=False, env="prod") is False

    def test_the_contract_check_sees_the_environment_too(self, env_lists, monkeypatch):
        """Its version floors read features_<env> through SPLENT_ENV."""
        monkeypatch.setenv("SPLENT_ENV", "dev")
        run_preflight = _import_preflight()
        seen = []

        def compat(workspace, product_dir):
            import os

            seen.append(os.environ.get("SPLENT_ENV"))
            return [], [], []

        with patch(SAT, return_value=(True, [], None, None)), patch(COMPAT, compat):
            with patch(READY, return_value=True):
                run_preflight(interactive=False, build_mode=True)

        assert seen == ["prod"]

    def test_splent_env_is_left_as_it_was(self, env_lists, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "dev")
        run_preflight = _import_preflight()

        with patch(COMPAT, return_value=([], [], [])), patch(READY, return_value=True):
            run_preflight(interactive=False, build_mode=True)

        import os

        assert os.environ["SPLENT_ENV"] == "dev"


# ---------------------------------------------------------------------------
# Phase 3: feature readiness, one test per branch.
# ---------------------------------------------------------------------------

PYPI = "splent_cli.services.preflight._check_pypi_exists"
TAG = "splent_cli.services.preflight._check_tag_exists"


def _prod_features(tmp_path, *entries):
    feats = ", ".join(f'"{e}"' for e in entries)
    (tmp_path / "test_app" / "pyproject.toml").write_text(
        f"[tool.splent]\nfeatures = []\nfeatures_prod = [{feats}]\n"
    )


def _run_build_preflight(cli_runner=None):
    import click
    from click.testing import CliRunner

    run_preflight = _import_preflight()

    @click.command()
    def cmd():
        raise SystemExit(0 if run_preflight(interactive=True, build_mode=True) else 2)

    return (cli_runner or CliRunner(mix_stderr=False)).invoke(cmd)


class TestFeatureReadiness:
    def test_build_mode_refuses_unversioned_prod_feature(self, env, tmp_path):
        _prod_features(tmp_path, "splent-io/splent_feature_mail")

        with (
            patch(SAT, return_value=(True, [], None, None)),
            patch(COMPAT, return_value=([], [], [])),
            patch(PYPI) as pypi,
            patch(TAG) as tag,
        ):
            res = _run_build_preflight()

        assert res.exit_code == 2, res.output
        assert "mail: no version" in res.output
        pypi.assert_not_called()
        tag.assert_not_called()

    def test_build_mode_accepts_tag_fallback_with_warning(self, env, tmp_path):
        _prod_features(tmp_path, "splent-io/splent_feature_mail@v1.2.0")

        with (
            patch(SAT, return_value=(True, [], None, None)),
            patch(COMPAT, return_value=([], [], [])),
            patch(PYPI, return_value=False),
            patch(TAG, return_value=True) as tag,
        ):
            res = _run_build_preflight()

        assert res.exit_code == 0, res.output
        tag.assert_called_once_with("splent-io", "splent_feature_mail", "v1.2.0")
        assert "not on PyPI, the image will install its git tag v1.2.0" in res.output
        assert "all 1 feature(s) versioned and on PyPI or tagged" in res.output

    def test_build_mode_refuses_feature_on_neither_channel(self, env, tmp_path):
        _prod_features(tmp_path, "splent-io/splent_feature_mail@v1.2.0")

        with (
            patch(SAT, return_value=(True, [], None, None)),
            patch(COMPAT, return_value=([], [], [])),
            patch(PYPI, return_value=False),
            patch(TAG, return_value=False),
        ):
            res = _run_build_preflight()

        assert res.exit_code == 2, res.output
        assert "@v1.2.0 is on neither channel" in res.output

    def test_build_mode_accepts_feature_on_pypi(self, env, tmp_path):
        _prod_features(tmp_path, "splent-io/splent_feature_mail@v1.2.0")

        with (
            patch(SAT, return_value=(True, [], None, None)),
            patch(COMPAT, return_value=([], [], [])),
            patch(PYPI, return_value=True),
            patch(TAG) as tag,
        ):
            res = _run_build_preflight()

        assert res.exit_code == 0, res.output
        tag.assert_not_called()
        assert "versioned and on PyPI" in res.output

    def test_dev_preflight_skips_readiness(self, env, tmp_path):
        _prod_features(tmp_path, "splent-io/splent_feature_mail")
        run_preflight = _import_preflight()

        with (
            patch(SAT, return_value=(True, [], None, None)),
            patch(COMPAT, return_value=([], [], [])),
            patch(READY) as ready,
        ):
            assert run_preflight(interactive=False) is True

        ready.assert_not_called()


# ---------------------------------------------------------------------------
# The tag probe is bounded and a stalled transport is not the final answer.
# ---------------------------------------------------------------------------


class TestTagProbe:
    def test_tag_probe_is_bounded(self, monkeypatch):
        import subprocess
        from types import SimpleNamespace

        from splent_cli.services.preflight import _check_tag_exists

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("timeout")))
            return SimpleNamespace(returncode=0, stdout="abc\trefs/tags/v1\n")

        monkeypatch.setattr(subprocess, "run", fake_run)

        assert _check_tag_exists("splent-io", "splent_feature_x", "v1") is True
        assert calls
        for _, timeout in calls:
            assert timeout is not None and timeout <= 20

    def test_a_stalled_transport_moves_on_to_the_next(self, monkeypatch):
        import subprocess
        from types import SimpleNamespace

        from splent_cli.services.preflight import _check_tag_exists

        urls = []

        def fake_run(cmd, **kwargs):
            url = cmd[3]
            urls.append(url)
            if url.startswith("https://"):
                return SimpleNamespace(returncode=0, stdout="abc\trefs/tags/v1\n")
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

        monkeypatch.setattr(subprocess, "run", fake_run)

        assert _check_tag_exists("splent-io", "splent_feature_x", "v1") is True
        assert any(u.startswith("https://") for u in urls)

    def test_every_transport_stalled_is_not_tagged(self, monkeypatch):
        import subprocess

        from splent_cli.services.preflight import _check_tag_exists

        tried = []

        def fake_run(cmd, **kwargs):
            tried.append(cmd)
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

        monkeypatch.setattr(subprocess, "run", fake_run)

        assert _check_tag_exists("splent-io", "splent_feature_x", "v1") is False
        assert tried, "the probe never reached the stubbed git"
