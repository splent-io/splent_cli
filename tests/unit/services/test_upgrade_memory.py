"""What product:upgrade keeps between runs, and when it is the same product."""

from types import SimpleNamespace

import pytest

from splent_cli.services import upgrade_memory
from splent_cli.services.product_trial import Failures


def _product(root):
    product = root / "shop"
    (product / "src" / "shop").mkdir(parents=True)
    (product / "src" / "shop" / "__init__.py").write_text("")
    (product / "tests").mkdir()
    (product / "pyproject.toml").write_text(
        '[project]\nname = "shop"\n\n[tool.splent]\nfeatures = [\n'
        '    "splent-io/splent_feature_auth@v1.0.0",\n'
        '    "splent-io/splent_feature_notes",\n]\n'
    )
    notes = root / "NOTES"
    (notes / "src" / "splent_io" / "splent_feature_notes").mkdir(parents=True)
    (notes / "pyproject.toml").write_text(
        '[project]\nname = "splent_feature_notes"\n\n[tool.splent.contract]\n'
    )
    return product


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    for var in ("SPLENT_APP", "SPLENT_APP_DIR"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def _item(name, target):
    return SimpleNamespace(
        feature=SimpleNamespace(name=name, ns_fs="splent_io"), target=target
    )


class TestFingerprint:
    def test_the_same_product_has_the_same_one(self, ws):
        product = _product(ws)
        assert upgrade_memory.fingerprint(product, ws) == upgrade_memory.fingerprint(
            product, ws
        )

    @pytest.mark.parametrize(
        "change",
        [
            lambda p, ws: (p / "src" / "shop" / "views.py").write_text("x = 1\n"),
            lambda p, ws: (p / "tests" / "test_x.py").write_text("def test(): ...\n"),
            lambda p, ws: (p / "pyproject.toml").write_text(
                (p / "pyproject.toml").read_text().replace("v1.0.0", "v1.1.0")
            ),
            # a feature it declares without a version loads from its working copy
            lambda p, ws: (
                ws / "NOTES" / "src" / "splent_io" / "splent_feature_notes" / "a.py"
            ).write_text("y = 2\n"),
        ],
        ids=["src", "tests", "a pin", "an editable feature"],
    )
    def test_any_change_the_tests_could_see_makes_another(self, ws, change):
        product = _product(ws)
        before = upgrade_memory.fingerprint(product, ws)
        change(product, ws)
        assert upgrade_memory.fingerprint(product, ws) != before

    def test_bytecode_and_caches_are_not_the_product(self, ws):
        product = _product(ws)
        before = upgrade_memory.fingerprint(product, ws)
        cache = product / "src" / "shop" / "__pycache__"
        cache.mkdir()
        (cache / "x.cpython-313.pyc").write_bytes(b"\0")
        assert upgrade_memory.fingerprint(product, ws) == before


class TestMemory:
    def test_a_failure_is_kept_for_that_product_and_release(self, tmp_path):
        memory = upgrade_memory.Memory.for_product(tmp_path, "shop")
        memory.remember_failure(
            "fp", _item("splent_feature_auth", "v1.1.0"), "tests", "/l"
        )
        memory.save()

        again = upgrade_memory.Memory.for_product(tmp_path, "shop")
        found = again.failure("fp", _item("splent_feature_auth", "v1.1.0"))
        assert found["what"] == "tests" and found["log"] == "/l"
        assert again.failure("fp", _item("splent_feature_auth", "v1.2.0")) is None
        assert again.failure("other", _item("splent_feature_auth", "v1.1.0")) is None

    def test_an_audit_is_kept_with_its_findings(self, tmp_path):
        memory = upgrade_memory.Memory.for_product(tmp_path, "shop")
        memory.remember_audit("fp", Failures(audit=frozenset({("/a", "k", "e")})), "/l")
        memory.save()

        found, seen = upgrade_memory.Memory.for_product(tmp_path, "shop").audit("fp")
        assert found.audit == {("/a", "k", "e")} and seen["log"] == "/l"

    def test_an_audit_that_named_nothing_is_not_kept(self, tmp_path):
        memory = upgrade_memory.Memory.for_product(tmp_path, "shop")
        memory.remember_audit("fp", Failures(unexplained=True), "/l")
        assert memory.audit("fp") is None

    def test_an_audit_with_pages_it_could_not_measure_is_not_kept(self, tmp_path):
        memory = upgrade_memory.Memory.for_product(tmp_path, "shop")
        memory.remember_audit("fp", Failures(unmeasured=frozenset({"/g"})), "/l")
        assert memory.audit("fp") is None

    def test_only_the_newest_products_are_kept(self, tmp_path, monkeypatch):
        memory = upgrade_memory.Memory.for_product(tmp_path, "shop")
        for n in range(upgrade_memory.KEEP + 3):
            monkeypatch.setattr(upgrade_memory, "_now", lambda n=n: f"{n:04d}")
            memory.remember_failure(f"fp{n}", _item("x", "v1"), "tests", None)
        memory.save()

        kept = upgrade_memory.Memory.for_product(tmp_path, "shop").data["products"]
        assert len(kept) == upgrade_memory.KEEP
        assert "fp0" not in kept and f"fp{upgrade_memory.KEEP + 2}" in kept

    def test_a_broken_file_is_an_empty_memory(self, tmp_path):
        path = tmp_path / ".splent_cache" / "upgrade" / "shop" / "memory.json"
        path.parent.mkdir(parents=True)
        path.write_text("{not json")
        assert upgrade_memory.Memory(path).failure("fp", _item("x", "v1")) is None
