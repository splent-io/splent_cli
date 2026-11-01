"""An import a feature makes only under a guard is no dependency.

dataset_api imports dataset_transfer in the module of its transfers inside a
try that tolerates ImportError, and loads that module only in a product with
dataset_transfer, which the model leaves optional. check:deps and
product:validate phase 3 read the import as text and took it for an
undeclared dependency, while feature:release already read it as optional.
"""

from splent_cli.commands.check.check_deps import _scan_feature_imports

PACKAGES = {"splent_feature_api", "splent_feature_transfer"}


def _feature(tmp_path, source):
    src = tmp_path / "splent_feature_api" / "src" / "splent_io" / "splent_feature_api"
    src.mkdir(parents=True)
    (src / "transfers.py").write_text(source)
    return str(tmp_path / "splent_feature_api")


def _imports(tmp_path, source):
    py, _ = _scan_feature_imports(
        _feature(tmp_path, source), "splent_feature_api", PACKAGES
    )
    return py


def test_an_import_under_a_tolerant_try_is_no_dependency(tmp_path):
    source = (
        "try:\n"
        "    from splent_io.splent_feature_transfer.models import Offer\n"
        "except ImportError:\n"
        "    pass\n"
    )

    assert _imports(tmp_path, source) == set()


def test_a_bare_import_still_is(tmp_path):
    source = "from splent_io.splent_feature_transfer.models import Offer\n"

    assert _imports(tmp_path, source) == {"splent_feature_transfer"}


def test_a_bare_import_next_to_a_guarded_one_still_counts(tmp_path):
    source = (
        "try:\n"
        "    from splent_io.splent_feature_transfer.models import Offer\n"
        "except ImportError:\n"
        "    pass\n"
        "from splent_io.splent_feature_transfer.errors import Refused\n"
    )

    assert _imports(tmp_path, source) == {"splent_feature_transfer"}


def test_a_try_that_does_not_tolerate_the_missing_feature_counts(tmp_path):
    source = (
        "try:\n"
        "    from splent_io.splent_feature_transfer.models import Offer\n"
        "except ValueError:\n"
        "    pass\n"
    )

    assert _imports(tmp_path, source) == {"splent_feature_transfer"}


def test_a_name_in_a_docstring_is_no_import(tmp_path):
    source = '"""Once: from splent_io.splent_feature_transfer import x."""\n'

    assert _imports(tmp_path, source) == set()
