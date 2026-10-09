"""requires.features comes from real imports, not from text that looks like one.

feature-contract.md promises that comments and docstrings are ignored. A usage
example in a docstring used to become a hard dependency that product:validate
and feature:install then demanded.
"""

from splent_cli.commands.feature.feature_release import _scan_dependencies

OWN = "splent_feature_notes"


def _write(tmp_path, name, text):
    (tmp_path / name).write_text(text)
    return tmp_path


class TestImports:
    def test_imports_in_docstrings_are_not_dependencies(self, tmp_path):
        _write(
            tmp_path,
            "services.py",
            '"""Notes service.\n\n'
            "Example::\n\n"
            "    from splent_feature_mail.services import MailService\n"
            "    import splent_feature_audit\n"
            '"""\n\n'
            "def f():\n"
            "    '''\n"
            "    from splent_feature_search import x\n"
            "    '''\n",
        )
        assert _scan_dependencies(tmp_path, OWN) == ([], [])

    def test_real_imports_are_dependencies(self, tmp_path):
        _write(
            tmp_path,
            "services.py",
            "import splent_feature_audit\n"
            "from splent_feature_mail.services import MailService\n"
            "from splent_io.splent_feature_auth.models import User\n"
            "def f():\n"
            "    from splent_feature_search import search\n",
        )
        features, _ = _scan_dependencies(tmp_path, OWN)
        assert features == ["audit", "auth", "mail", "search"]

    def test_a_multiline_import_counts(self, tmp_path):
        _write(
            tmp_path,
            "routes.py",
            "from splent_io import (\n    splent_feature_media,\n)\n",
        )
        assert _scan_dependencies(tmp_path, OWN)[0] == ["media"]

    def test_own_package_is_not_a_dependency(self, tmp_path):
        _write(tmp_path, "routes.py", f"from {OWN}.models import Note\n")
        assert _scan_dependencies(tmp_path, OWN)[0] == []

    def test_comments_are_not_dependencies(self, tmp_path):
        _write(tmp_path, "routes.py", "# from splent_feature_mail import x\n")
        assert _scan_dependencies(tmp_path, OWN)[0] == []

    def test_unparseable_file_falls_back_without_docstring_examples(self, tmp_path):
        _write(
            tmp_path,
            "broken.py",
            '"""\nfrom splent_feature_mail import MailService\n"""\n'
            "from splent_feature_audit import log\n"
            "def broken(:\n",
        )
        assert _scan_dependencies(tmp_path, OWN)[0] == ["audit"]


class TestEnvVars:
    def test_env_vars_in_docstrings_are_ignored(self, tmp_path):
        _write(
            tmp_path,
            "config.py",
            '"""Configuration.\n\n'
            '    secret = os.getenv("EXAMPLE_ONLY")\n'
            '"""\n'
            "import os\n"
            'A = os.getenv("REAL_VAR")\n'
            'B = os.environ["OTHER_VAR"]\n'
            'C = os.environ.get("THIRD_VAR")\n'
            '# D = os.getenv("COMMENTED")\n',
        )
        assert _scan_dependencies(tmp_path, OWN)[1] == [
            "OTHER_VAR",
            "REAL_VAR",
            "THIRD_VAR",
        ]


class TestTestsAreNotTheFeature:
    """A test that imports another feature to set up a scenario (deleting an
    account that owns an SPL) made the feature require it, so the released
    contract claimed auth depends on spl_registry, which depends on auth."""

    def test_an_import_in_a_test_is_not_a_requirement(self, tmp_path):
        (tmp_path / "routes.py").write_text("import os\n")
        tests = tmp_path / "tests" / "functional"
        tests.mkdir(parents=True)
        (tests / "test_x.py").write_text(
            "from splent_io.splent_feature_spl_registry.models import Spl\n"
            "import os\nos.getenv('ONLY_A_TEST_READS_THIS')\n"
        )

        assert _scan_dependencies(tmp_path, OWN) == ([], [])

    def test_a_service_proxy_in_a_test_is_not_a_requirement(self, tmp_path):
        from splent_cli.commands.feature.feature_release import (
            _extract_service_proxies,
        )

        tests = tmp_path / "tests"
        tests.mkdir()
        (tests / "conftest.py").write_text(
            "from splent_framework.services.service_locator import service_proxy\n"
            "svc = service_proxy('SplService')\nsvc.list()\n"
        )

        assert _extract_service_proxies(tmp_path) == (set(), set())
