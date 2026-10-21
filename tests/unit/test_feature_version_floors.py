"""Version floors between features: ``requires.features = ["auth>=1.20.0"]``.

requires.features listed names only, so a feature that calls an API another
feature added in a given release could not say which release it needs, and
a product pinning an older one passed product:validate and failed at run
time. An entry may now carry a PEP 440 specifier after the name:

- product:validate's compat phase checks it against the version the product
  pins (an error when it is not met) or against an editable working copy's
  [project].version (a warning),
- feature:contract and feature:release keep it when they rewrite the
  contract, and refuse one that is not PEP 440,
- every reader of the lists compares the name alone, the marketplace index
  included, which keeps the specifiers apart under feature_versions.
"""

import tomllib

import pytest
import tomli_w
from click.testing import CliRunner

from splent_cli.commands.check.check_contracts import _local_contract_requires
from splent_cli.commands.feature.feature_compat import (
    _read_contract,
    run_all_product_check,
)
from splent_cli.commands.feature.feature_contract import feature_contract
from splent_cli.commands.feature.feature_install import _get_required_features
from splent_cli.commands.feature.feature_release import (
    infer_contract,
    write_contract,
)
from splent_cli.services import marketplace
from splent_cli.utils.feature_requirements import (
    parse_requirement,
    requirement_name,
    satisfies,
    with_specifiers,
)
from splent_cli.utils.manifest import get_dependents, set_feature_state

AUTH = "splent_feature_auth"
PROFILE = "splent_feature_profile"


class TestTheEntry:
    @pytest.mark.parametrize(
        "entry, name, spec",
        [
            ("auth", "auth", ""),
            ("auth>=1.20.0", "auth", ">=1.20.0"),
            ("auth >= 1.20, <2", "auth", ">=1.20,<2"),
            ("auth~=1.20", "auth", "~=1.20"),
            ("auth==1.20.*", "auth", "==1.20.*"),
        ],
    )
    def test_name_and_specifier(self, entry, name, spec):
        assert requirement_name(entry) == name
        assert parse_requirement(entry).specifier == spec

    @pytest.mark.parametrize("entry", ["auth>=one", "auth 1.20", ">=1.0", ""])
    def test_a_specifier_that_is_not_pep_440_is_refused(self, entry):
        with pytest.raises(ValueError):
            parse_requirement(entry)

    @pytest.mark.parametrize(
        "spec, version, met",
        [
            (">=1.20.0", "v1.20.0", True),
            (">=1.20.0", "1.19.3", False),
            (">=1.20,<2", "v2.0.0", False),
            (">=1.20.0", "1.21.0rc1", True),
            (">=1.20.0", "main", None),
        ],
    )
    def test_satisfies(self, spec, version, met):
        assert satisfies(spec, version) is met

    def test_the_first_source_with_a_specifier_wins(self):
        assert with_specifiers(
            {"auth", "media"}, ["auth>=1.21"], ["auth>=1.20", "media<3"]
        ) == ["auth>=1.21", "media<3"]


def _feature(root, name, *, code="", requires=None, version="1.0.0"):
    src = root / name / "src" / "splent_io" / name
    src.mkdir(parents=True)
    (src / "services.py").write_text(code)
    data = {"project": {"name": name, "version": version}}
    if requires is not None:
        data["tool"] = {
            "splent": {"contract": {"description": name, "requires": requires}}
        }
    with open(root / name / "pyproject.toml", "wb") as f:
        tomli_w.dump(data, f)
    return root / name


def _rewrite(root, name):
    contract = infer_contract(
        str(root / name),
        "splent_io",
        name,
        service_map={},
        table_map={},
        signal_map={},
        slot_map={},
    )
    write_contract(str(root / name / "pyproject.toml"), contract, name)
    with open(root / name / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["tool"]["splent"]["contract"]["requires"]


IMPORTS_AUTH = "from splent_io.splent_feature_auth.models import User\n"


class TestARewriteKeepsTheSpecifier:
    def test_on_an_inferred_dependency(self, tmp_path):
        _feature(
            tmp_path,
            PROFILE,
            code=IMPORTS_AUTH,
            requires={"features": ["auth>=1.20.0"]},
        )
        assert _rewrite(tmp_path, PROFILE)["features"] == ["auth>=1.20.0"]

    def test_it_goes_with_the_dependency(self, tmp_path):
        _feature(tmp_path, PROFILE, requires={"features": ["auth>=1.20.0"]})
        assert _rewrite(tmp_path, PROFILE)["features"] == []

    def test_from_features_manual(self, tmp_path):
        _feature(
            tmp_path,
            PROFILE,
            code=IMPORTS_AUTH,
            requires={"features": ["auth>=1.0"], "features_manual": ["auth>=1.20"]},
        )
        requires = _rewrite(tmp_path, PROFILE)
        assert requires["features"] == ["auth>=1.20"]
        assert requires["features_manual"] == ["auth>=1.20"]

    def test_on_an_optional_dependency(self, tmp_path):
        _feature(tmp_path, PROFILE, requires={"features_optional": ["signup>=1.3"]})
        assert _rewrite(tmp_path, PROFILE)["features_optional"] == ["signup>=1.3"]

    def test_one_that_is_not_pep_440_is_refused(self, tmp_path):
        import click

        _feature(
            tmp_path, PROFILE, code=IMPORTS_AUTH, requires={"features": ["auth>=new"]}
        )
        before = (tmp_path / PROFILE / "pyproject.toml").read_text()
        with pytest.raises(click.ClickException) as exc:
            _rewrite(tmp_path, PROFILE)
        assert "auth>=new" in exc.value.message
        assert (tmp_path / PROFILE / "pyproject.toml").read_text() == before

    def test_one_written_in_features_manual_is_reported_once(self, tmp_path):
        """merge_preserved copies features_manual into requires.features, and
        the entry was reported under both."""
        from splent_cli.commands.feature.feature_release import (
            merge_preserved,
            requirement_problems,
        )

        contract = infer_contract(
            str(_feature(tmp_path, PROFILE, code=IMPORTS_AUTH)),
            "splent_io",
            PROFILE,
            service_map={},
            table_map={},
            signal_map={},
            slot_map={},
        )
        merged = merge_preserved(
            contract, {"requires": {"features_manual": ["media>=new"]}}
        )

        problems = requirement_problems(merged)

        assert len(problems) == 1, problems
        assert problems[0].startswith("requires.features_manual: 'media>=new'")

    def test_feature_contract_reports_it_and_exits_1(self, tmp_path, monkeypatch):
        monkeypatch.setenv("WORKING_DIR", str(tmp_path))
        monkeypatch.setenv("SPLENT_APP", "test_app")
        (tmp_path / "test_app").mkdir()
        _feature(
            tmp_path, PROFILE, code=IMPORTS_AUTH, requires={"features": ["auth>=new"]}
        )

        result = CliRunner().invoke(feature_contract, [PROFILE])

        assert result.exit_code == 1
        assert "not a PEP 440 version specifier" in result.output
        assert "Traceback" not in result.output


# ── product:validate, compat phase ───────────────────────────────────


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    monkeypatch.delenv("SPLENT_ENV", raising=False)
    (tmp_path / "test_app").mkdir()
    return tmp_path


def _snapshot(ws, name, version, requires=None):
    root = ws / ".splent_cache" / "features" / "splent_io" / f"{name}@{version}"
    root.mkdir(parents=True)
    splent = {"contract": {"requires": requires or {}}}
    with open(root / "pyproject.toml", "wb") as f:
        tomli_w.dump(
            {
                "project": {"name": name, "version": version.lstrip("v")},
                "tool": {"splent": splent},
            },
            f,
        )
    return root


def _declare(ws, entries):
    with open(ws / "test_app" / "pyproject.toml", "wb") as f:
        tomli_w.dump(
            {
                "project": {"name": "test_app"},
                "tool": {"splent": {"features": entries}},
            },
            f,
        )


def _floor_findings(ws):
    findings = run_all_product_check(str(ws), str(ws / "test_app"))
    return [f for f in findings if f["field"] == "requires" and f["severity"] != "info"]


class TestTheProductsVersionIsChecked:
    def test_a_pinned_version_below_the_floor_is_an_error(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "v1.19.0")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}@v1.19.0"])

        findings = _floor_findings(ws)

        assert [f["severity"] for f in findings] == ["error"]
        assert findings[0]["message"] == (
            "profile requires auth>=1.20.0, but the product pins auth at v1.19.0. "
            "Pin a release of auth that satisfies it."
        )

    def test_a_pinned_version_that_meets_it_passes(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "v1.20.1")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}@v1.20.1"])

        assert _floor_findings(ws) == []

    def test_a_pin_that_is_not_a_version_is_a_warning(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "main")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}@main"])

        findings = _floor_findings(ws)

        assert [f["severity"] for f in findings] == ["warning"]
        assert findings[0]["message"] == (
            "profile requires auth>=1.20.0, and the product pins auth at main, "
            "which is not a version that can be compared."
        )

    def test_an_optional_dependency_is_checked_when_present(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features_optional": ["auth>=2"]})
        _snapshot(ws, AUTH, "v1.20.1")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}@v1.20.1"])

        assert [f["severity"] for f in _floor_findings(ws)] == ["error"]

    def test_an_editable_working_copy_below_it_is_a_warning(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _feature(ws, AUTH, version="1.19.5")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}"])

        findings = _floor_findings(ws)

        assert [f["severity"] for f in findings] == ["warning"]
        assert "the working copy of auth is 1.19.5" in findings[0]["message"]

    def test_an_editable_working_copy_that_meets_it_passes(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _feature(ws, AUTH, version="1.21.0")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}"])

        assert _floor_findings(ws) == []

    def test_a_specifier_that_is_not_pep_440_is_an_error(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=soon"]})
        _snapshot(ws, AUTH, "v1.20.1")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}@v1.20.1"])

        findings = _floor_findings(ws)

        assert [f["severity"] for f in findings] == ["error"]
        assert "not a PEP 440 version specifier" in findings[0]["message"]

    def _declare_with_dev(self, ws, base, dev):
        with open(ws / "test_app" / "pyproject.toml", "wb") as f:
            tomli_w.dump(
                {
                    "project": {"name": "test_app"},
                    "tool": {"splent": {"features": base, "features_dev": dev}},
                },
                f,
            )

    def test_a_feature_of_the_environment_is_checked(self, ws):
        """Only the base list was read, so a floor a features_dev entry set,
        or one set on it, went unchecked although the product loads it."""
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "v1.19.0")
        self._declare_with_dev(
            ws, [f"splent-io/{AUTH}@v1.19.0"], [f"splent-io/{PROFILE}@v1.0.0"]
        )

        findings = _floor_findings(ws)

        assert [f["severity"] for f in findings] == ["error"]
        assert "profile requires auth>=1.20.0" in findings[0]["message"]

    def test_a_floor_on_a_feature_of_the_environment_is_checked(self, ws):
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "v1.19.0")
        self._declare_with_dev(
            ws, [f"splent-io/{PROFILE}@v1.0.0"], [f"splent-io/{AUTH}@v1.19.0"]
        )

        errors = [f["message"] for f in _floor_findings(ws) if f["severity"] == "error"]
        assert errors == [
            "profile requires auth>=1.20.0, but the product pins auth at v1.19.0. "
            "Pin a release of auth that satisfies it."
        ]

    def test_another_environments_features_are_not(self, ws, monkeypatch):
        monkeypatch.setenv("SPLENT_ENV", "prod")
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "v1.19.0")
        self._declare_with_dev(
            ws, [f"splent-io/{AUTH}@v1.19.0"], [f"splent-io/{PROFILE}@v1.0.0"]
        )

        assert _floor_findings(ws) == []

    def test_the_name_still_matches_the_feature_in_the_product(self, ws):
        """No "requires auth>=1.20.0 but it is not in the product"."""
        _snapshot(ws, PROFILE, "v1.0.0", {"features": ["auth>=1.20.0"]})
        _snapshot(ws, AUTH, "v1.20.0")
        _declare(ws, [f"splent-io/{PROFILE}@v1.0.0", f"splent-io/{AUTH}@v1.20.0"])

        findings = run_all_product_check(str(ws), str(ws / "test_app"))

        assert not [f for f in findings if "not in the product" in f["message"]]


# ── Every reader compares the name ───────────────────────────────────


class TestReaders:
    def test_feature_compat_reads_names(self, tmp_path):
        root = _snapshot(tmp_path, PROFILE, "v1.0.0", {"features": ["auth>=1.20"]})
        assert _read_contract(root)["requires"]["features"] == ["auth"]

    def test_feature_install_reads_names(self, tmp_path):
        root = _snapshot(tmp_path, PROFILE, "v1.0.0", {"features": ["auth>=1.20"]})
        assert _get_required_features(str(root / "pyproject.toml")) == ["auth"]

    def test_check_contracts_reads_names(self, tmp_path):
        _snapshot(
            tmp_path,
            PROFILE,
            "v1.0.0",
            {"features": ["auth>=1.20"], "features_optional": ["signup~=1.3"]},
        )
        assert _local_contract_requires(str(tmp_path), PROFILE) == {
            "features": ["auth"],
            "optional": ["signup"],
        }

    def test_get_dependents_matches_the_name(self, tmp_path):
        product = tmp_path / "myapp"
        product.mkdir()
        set_feature_state(
            str(product),
            "myapp",
            f"splent_io/{PROFILE}@v1.0.0",
            "active",
            namespace="splent_io",
            name=PROFILE,
            version="v1.0.0",
            mode="pinned",
        )
        link = product / "features" / "splent_io" / f"{PROFILE}@v1.0.0"
        link.mkdir(parents=True)
        (link / "pyproject.toml").write_text(
            '[tool.splent.contract.requires]\nfeatures = ["auth>=1.20.0"]\n'
        )

        assert get_dependents(str(product), AUTH) == [PROFILE]

    def test_the_index_lists_names_and_keeps_the_specifiers(self):
        text = tomli_w.dumps(
            {
                "project": {"name": PROFILE, "version": "1.0.0"},
                "tool": {
                    "splent": {
                        "contract": {
                            "requires": {
                                "features": ["auth>=1.20.0", "media"],
                                "features_optional": ["signup~=1.3"],
                                "env_vars": ["X"],
                            }
                        }
                    }
                },
            }
        )
        entry = marketplace.feature_entry_from_pyproject(
            text, org="splent-io", repo=PROFILE, source="workspace", version=None
        )

        assert entry["requires"] == {
            "features": ["auth", "media"],
            "features_optional": ["signup"],
            "env_vars": ["X"],
            "feature_versions": {"auth": ">=1.20.0", "signup": "~=1.3"},
        }

    def test_index_queries_read_names_even_from_a_raw_entry(self):
        index = {
            "features": [
                {"short": "profile", "requires": {"features": ["auth>=1.20.0"]}},
                {"short": "auth", "requires": {"features": []}},
            ]
        }
        assert marketplace.dependency_closure(index, "profile") == ["auth"]
        assert [
            e["short"] for e in marketplace.search_features(index, requires="auth")
        ] == ["profile"]
        marketplace.compute_used_by(index["features"])
        assert index["features"][1]["used_by"] == ["profile"]
