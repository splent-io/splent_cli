"""product:configure: propagation, constraint parsing and the apply stage.

The pure functions (``propagate`` and ``_parse_constraints_from_uvl``) are
tested directly. The apply stage runs the real command with the interactive
walk, the model loader and flamapy stubbed at the module boundary, and checks
what lands in pyproject.toml: the split of the selection into features,
features_dev and features_prod by each feature's contract env, the refusal of
an unsatisfiable configuration and the removal of the old symlinks.
"""

import os
import tempfile
import tomllib
from unittest.mock import MagicMock

import pytest
import tomli_w
from click.testing import CliRunner

import splent_cli.commands.product.product_configure as pc
from splent_cli.commands.product.product_configure import (
    SPLConstraint,
    SPLFeature,
    SPLGroup,
    SPLModel,
    _parse_constraints_from_uvl,
    product_configure,
    propagate,
)
from tests.conftest import make_spl_working_copy


@pytest.fixture
def runner():
    return CliRunner(mix_stderr=False)


# ---------------------------------------------------------------------------
# propagate
# ---------------------------------------------------------------------------


def _model(constraints=()):
    """Root with an optional Group parent holding a, b and c, plus a mandatory m."""
    root = SPLFeature(
        name="Root",
        package="",
        groups=[
            SPLGroup("mandatory", ["m"], 1, 1),
            SPLGroup("optional", ["Group"], 0, 1),
        ],
    )
    group = SPLFeature(
        name="Group",
        package="",
        parent="Root",
        groups=[SPLGroup("optional", ["a", "b", "c"], 0, 1)],
    )
    model = SPLModel(root_name="Root", uvl_path="/fake.uvl")
    model.features = {"Root": root, "Group": group}
    for n in ("a", "b", "c", "m"):
        parent = "Root" if n == "m" else "Group"
        model.features[n] = SPLFeature(
            name=n, package=f"splent_feature_{n}", parent=parent
        )
    model.constraints = list(constraints)
    return model


class TestPropagate:
    def test_forward_implication_and_parent_chain(self):
        model = _model([SPLConstraint("implies", "a", "b")])

        selected, excluded = propagate({"a"}, model, model.all_mandatory_recursive())

        assert {"a", "b", "Group", "m", "Root"} <= selected
        assert excluded == set()

    def test_excludes_blocks_the_other_side(self):
        model = _model([SPLConstraint("excludes", "a", "c")])

        selected, excluded = propagate({"a"}, model, {"Root"})

        assert "c" in excluded
        assert "c" not in selected

    def test_propagate_contrapositive_blocks_dependent(self):
        # c excludes b, and a => b: once c is chosen, a cannot be.
        model = _model(
            [
                SPLConstraint("implies", "a", "b"),
                SPLConstraint("excludes", "c", "b"),
            ]
        )

        selected, excluded = propagate({"c"}, model, {"Root"})

        assert {"b", "a"} <= excluded
        assert "a" not in selected

    def test_excluded_target_is_not_forced_in(self):
        model = _model([SPLConstraint("implies", "a", "b")])

        selected, _ = propagate({"a"}, model, {"Root"}, excluded={"b"})

        assert "b" not in selected


# ---------------------------------------------------------------------------
# _parse_constraints_from_uvl
# ---------------------------------------------------------------------------


class TestParseConstraints:
    def test_parse_constraints_handles_equivalence_and_de_morgan(self, tmp_path):
        uvl = tmp_path / "m.uvl"
        uvl.write_text(
            "features\n"
            "    Root\n"
            "        optional\n"
            "            a\n"
            "            b\n"
            "            c\n"
            '            "d e"\n'
            "\n"
            "constraints\n"
            "    a => b\n"
            "    b <=> c\n"
            "    !(a & c)\n"
            '    !a | !"d e"\n'
            "    // a comment\n"
            "    a & b\n"
        )

        found = _parse_constraints_from_uvl(str(uvl), SPLModel(root_name="Root"))

        assert [(c.kind, c.source, c.target) for c in found] == [
            ("implies", "a", "b"),
            ("implies", "b", "c"),
            ("implies", "c", "b"),
            ("excludes", "a", "c"),
            ("excludes", "a", "d e"),
        ]

    def test_no_constraints_section(self, tmp_path):
        uvl = tmp_path / "m.uvl"
        uvl.write_text("features\n    Root\n")

        assert _parse_constraints_from_uvl(str(uvl), SPLModel(root_name="Root")) == []


# ---------------------------------------------------------------------------
# Apply stage
# ---------------------------------------------------------------------------


def _apply_model():
    root = SPLFeature(name="MyProduct", package="")
    model = SPLModel(root_name="MyProduct", uvl_path="/fake/MySpl.uvl")
    model.features = {
        "MyProduct": root,
        "Auth": SPLFeature(
            name="Auth", package="splent_feature_auth", parent="MyProduct"
        ),
        "Mail": SPLFeature(
            name="Mail", package="splent_feature_mail", parent="MyProduct"
        ),
        "Cdn": SPLFeature(name="Cdn", package="splent_feature_cdn", parent="MyProduct"),
    }
    return model


def _setup_product(tmp_path, monkeypatch):
    product_path = tmp_path / "test_app"
    product_path.mkdir()
    pyproject = product_path / "pyproject.toml"
    pyproject.write_bytes(
        tomli_w.dumps(
            {
                "project": {"name": "test_app", "version": "0.1.0"},
                "tool": {"splent": {"spl": "MySpl", "features": ["stale/old@v0.0.1"]}},
            }
        ).encode()
    )
    make_spl_working_copy(tmp_path, "MySpl", "features\n\tMyProduct\n")
    # Every feature resolves its version from the cache, so pip is never asked.
    cache = tmp_path / ".splent_cache" / "features" / "splent_io"
    for pkg in ("auth", "mail", "cdn"):
        (cache / f"splent_feature_{pkg}@v1.0.0").mkdir(parents=True)
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    return product_path, pyproject


def _contract_env(tmp_path, package, env):
    """An editable feature at the workspace root whose contract names an env."""
    root = tmp_path / package
    root.mkdir()
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{package}"\n[tool.splent.contract]\nenv = "{env}"\n'
    )


def _patch_flow(monkeypatch, model, *, selected, satisfiable=True):
    monkeypatch.setattr(pc, "_load_spl_model", lambda uvl_path, spl: model)
    monkeypatch.setattr(pc, "_configure_subtree", lambda *a, **k: None)
    monkeypatch.setattr(
        pc, "propagate", lambda sel, m, mand, excl=None: (set(selected), set())
    )
    monkeypatch.setattr(pc, "check_excludes", lambda sel, m: [])

    import splent_cli.commands.uvl.uvl_utils as uvl_utils

    monkeypatch.setattr(uvl_utils, "_require_flamapy", lambda: None)
    monkeypatch.setattr(
        uvl_utils,
        "list_all_features_from_uvl",
        lambda path: (sorted(model.features), model.root_name),
    )

    def _fake_csvconf(universe, sel):
        fd, p = tempfile.mkstemp(suffix=".csvconf")
        os.close(fd)
        return p

    monkeypatch.setattr(uvl_utils, "write_csvconf_full", _fake_csvconf)
    import flamapy.interfaces.python.flamapy_feature_model as ffm

    fake_fma = MagicMock()
    fake_fma.satisfiable_configuration.return_value = satisfiable
    monkeypatch.setattr(ffm, "FLAMAFeatureModel", lambda path: fake_fma)
    pip_run = MagicMock()
    monkeypatch.setattr("splent_cli.utils.proc.run", pip_run)
    return pip_run


class TestApply:
    def test_dev_contract_feature_lands_in_features_dev(
        self, tmp_path, monkeypatch, runner
    ):
        _, pyproject = _setup_product(tmp_path, monkeypatch)
        _contract_env(tmp_path, "splent_feature_mail", "dev")
        _contract_env(tmp_path, "splent_feature_cdn", "prod")
        pip_run = _patch_flow(
            monkeypatch, _apply_model(), selected={"MyProduct", "Auth", "Mail", "Cdn"}
        )

        result = runner.invoke(product_configure, input="y\n")

        assert result.exit_code == 0, result.output + result.stderr
        pip_run.assert_not_called()
        with open(pyproject, "rb") as f:
            splent = tomllib.load(f)["tool"]["splent"]
        # The abstract root is never written, and each feature lands in the
        # list of its contract env.
        assert splent["features"] == ["splent-io/splent_feature_auth@v1.0.0"]
        assert splent["features_dev"] == ["splent-io/splent_feature_mail@v1.0.0"]
        assert splent["features_prod"] == ["splent-io/splent_feature_cdn@v1.0.0"]

    def test_unsatisfiable_exits_1_and_leaves_pyproject_untouched(
        self, tmp_path, monkeypatch, runner
    ):
        product_path, pyproject = _setup_product(tmp_path, monkeypatch)
        before = pyproject.read_bytes()
        _patch_flow(
            monkeypatch,
            _apply_model(),
            selected={"MyProduct", "Auth"},
            satisfiable=False,
        )

        result = runner.invoke(product_configure, input="y\n")

        assert result.exit_code == 1
        assert "UNSATISFIABLE" in result.output
        assert pyproject.read_bytes() == before
        assert not (product_path / "pyproject.toml.bak").exists()

    def test_apply_removes_old_symlinks(self, tmp_path, monkeypatch, runner):
        product_path, _ = _setup_product(tmp_path, monkeypatch)
        org_dir = product_path / "features" / "splent_io"
        org_dir.mkdir(parents=True)
        target = tmp_path / "somewhere"
        target.mkdir()
        os.symlink(target, org_dir / "splent_feature_old@v0.0.1")
        # Not a symlink: configure only removes the links it can recreate.
        (org_dir / "not_a_link").mkdir()
        _patch_flow(monkeypatch, _apply_model(), selected={"MyProduct", "Auth"})

        result = runner.invoke(product_configure, input="y\n")

        assert result.exit_code == 0, result.output + result.stderr
        assert not os.path.lexists(org_dir / "splent_feature_old@v0.0.1")
        assert (org_dir / "not_a_link").is_dir()
        # The link target itself is untouched.
        assert target.is_dir()
        assert "splent product:resolve" in result.output
