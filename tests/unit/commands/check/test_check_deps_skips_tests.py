"""A feature's tests are not the feature.

auth's and admin's tests import spl_registry to build a scenario (an account
that owns a product line), and check:deps and product:validate phase 3 read
those imports as dependencies, so the marketplace failed validation with
'auth imports spl_registry (INVERTED)'.
"""

from splent_cli.commands.check.check_deps import _scan_feature_imports

PACKAGES = {"splent_feature_auth", "splent_feature_spl_registry"}


def _feature(tmp_path):
    src = tmp_path / "splent_feature_auth" / "src" / "splent_io" / "splent_feature_auth"
    (src / "tests" / "functional").mkdir(parents=True)
    (src / "templates" / "auth").mkdir(parents=True)
    return tmp_path / "splent_feature_auth", src


def test_an_import_in_a_test_is_not_a_dependency(tmp_path):
    root, src = _feature(tmp_path)
    (src / "routes.py").write_text("import os\n")
    (src / "tests" / "functional" / "test_x.py").write_text(
        "from splent_io.splent_feature_spl_registry.models import Spl\n"
    )

    py, tpl = _scan_feature_imports(str(root), "splent_feature_auth", PACKAGES)

    assert py == set() and tpl == set()


def test_a_template_under_tests_is_not_a_dependency(tmp_path):
    root, src = _feature(tmp_path)
    (src / "tests" / "functional" / "page.html").write_text(
        "{{ url_for('spl_registry.detail', name='x') }}"
    )

    assert _scan_feature_imports(str(root), "splent_feature_auth", PACKAGES) == (
        set(),
        set(),
    )


def test_the_feature_code_still_counts(tmp_path):
    root, src = _feature(tmp_path)
    (src / "services.py").write_text(
        "from splent_io.splent_feature_spl_registry.models import Spl\n"
    )

    py, _ = _scan_feature_imports(str(root), "splent_feature_auth", PACKAGES)

    assert py == {"splent_feature_spl_registry"}
