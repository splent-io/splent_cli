"""SPLENT is LGPL-3.0-or-later, and what it generates for you is yours.

The repositories said GPL v3 in a truncated LICENSE, the READMEs said CC BY
4.0, the site said LGPL v3, the features said nothing, product:create gave
every new product a GPL v3 LICENSE of its own and stamped CC BY 4.0 on the
scripts it wrote, and the wheel on PyPI shipped none of the templates.
"""

import hashlib
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from splent_cli.commands.feature.feature_create import FEATURE_TYPES, make_feature
from splent_cli.commands.product.product_create import make_product
from splent_cli.utils.path_utils import PathUtils
from tests.conftest import make_spl_working_copy

REPO = Path(__file__).resolve().parents[2]
TEMPLATES = REPO / "src" / "splent_cli" / "templates"

# md5 of the texts the FSF publishes (gpl-3.0.txt and lgpl-3.0.txt).
GPL_3 = "d32239bcb673463ab874e80d47fae504"
LGPL_3 = "e6a600fd5e1d9cbde2d983680233ad02"


def _md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


class TestTheCli:
    def test_it_is_lgpl_with_the_full_texts(self):
        project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]

        assert project["license"] == "LGPL-3.0-or-later"
        assert project["license-files"] == ["COPYING", "COPYING.LESSER"]
        assert _md5(REPO / "COPYING") == GPL_3
        assert _md5(REPO / "COPYING.LESSER") == LGPL_3

    def test_a_license_file_stays_for_older_dev_dockerfiles(self):
        """A product's development Dockerfile from an older CLI copies
        splent_cli/LICENSE by name, and the build fails without it."""
        notice = (REPO / "LICENSE").read_text()

        assert "LGPL-3.0-or-later" in notice
        assert "COPYING.LESSER" in notice

    def test_the_wheel_carries_every_template(self):
        """The templates are data, so the package has to declare them."""
        tool = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]

        assert "templates/**/*" in tool["setuptools"]["package-data"]["splent_cli"]

    def test_the_license_texts_feature_create_copies_are_the_fsf_ones(self):
        assert _md5(TEMPLATES / "licenses" / "COPYING") == GPL_3
        assert _md5(TEMPLATES / "licenses" / "COPYING.LESSER") == LGPL_3

    def test_no_template_stamps_a_license_on_what_it_generates(self):
        stamped = [
            str(path.relative_to(TEMPLATES))
            for path in TEMPLATES.rglob("*")
            if path.is_file()
            and "licenses" not in path.parts
            and b"Creative Commons" in path.read_bytes()
        ]

        assert stamped == []


class TestTheDevImage:
    def test_it_copies_license_files_that_may_not_exist_by_pattern(self):
        """A new product has no LICENSE, and the projects name theirs
        COPYING and COPYING.LESSER. A COPY of a missing file by name fails."""
        dockerfile = (TEMPLATES / "product" / "product_Dockerfile.dev.j2").read_text()
        copies = [line for line in dockerfile.splitlines() if line.startswith("COPY ")]

        licensed = [line for line in copies if "LICENSE" in line or "COPYING" in line]
        assert len(licensed) == 3
        for line in licensed:
            for source in line.split()[1:-1]:
                if "LICENSE" in source or "COPYING" in source:
                    assert source.endswith("*"), source


class TestAProduct:
    def test_product_create_chooses_no_license_for_it(self, workspace):
        make_spl_working_copy(workspace, "demo_spl", "features\n  Root\n")
        result = CliRunner(mix_stderr=False).invoke(
            make_product, ["probe_app", "--spl", "demo_spl"]
        )

        assert result.exit_code == 0, result.stderr
        product = workspace / "probe_app"
        assert not (product / "LICENSE").exists()
        assert not [
            path
            for path in product.rglob("*")
            if path.is_file() and b"Creative Commons" in path.read_bytes()
        ]


class TestAFeature:
    @pytest.mark.parametrize("feature_type", FEATURE_TYPES)
    def test_it_starts_under_the_catalog_license(
        self, workspace, feature_type, monkeypatch
    ):
        monkeypatch.setattr(
            "splent_cli.commands.feature.feature_create.os.chown", lambda *a: None
        )
        result = CliRunner().invoke(
            make_feature, ["splent-io/splent_feature_demo", "--type", feature_type]
        )
        assert result.exit_code == 0, result.output

        feature = workspace / "splent_feature_demo"
        project = tomllib.loads((feature / "pyproject.toml").read_text())["project"]
        assert project["license"] == "LGPL-3.0-or-later"
        for name in project["license-files"]:
            assert (feature / name).is_file()
        assert _md5(feature / "COPYING") == GPL_3
        assert _md5(feature / "COPYING.LESSER") == LGPL_3

    def test_the_copies_come_from_the_installed_templates(self):
        templates = Path(PathUtils.get_splent_cli_templates_dir())

        assert (templates / "licenses" / "COPYING.LESSER").is_file()


# The license files vendored libraries came with in the catalog: next to the
# library, inside an npm package, and with the Pyodide runtime under js.
VENDORED_LICENSES = (
    "assets/vendor/mustache.LICENSE",
    "assets/vendor/chart.js.LICENSE.md",
    "assets/vendor/npm/tinymce/license.md",
    "assets/vendor/npm/tinymce/notices.txt",
    "assets/vendor/npm/antlr4/LICENSE.txt",
    "assets/vendor/fmfactlabel/NOTICE",
    "assets/js/wheels.LICENSE",
    "assets/js/pyodide/LICENSE",
    "assets/js/pyodide/LICENSE.CPython",
)


class TestWhatAFeatureVendors:
    """A vendored library ships with its license (LG-3).

    No pattern of the scaffold's MANIFEST.in matched a LICENSE, a NOTICE or
    a notices.txt, so a package carried the code without its terms. Features
    added the lines by hand, and feature:sync-template, which rewrites
    MANIFEST.in, would have removed them.
    """

    @pytest.fixture
    def feature(self, workspace, monkeypatch, request):
        monkeypatch.setattr(
            "splent_cli.commands.feature.feature_create.os.chown", lambda *a: None
        )
        result = CliRunner().invoke(
            make_feature,
            ["splent-io/splent_feature_demo", "--type", request.param],
        )
        assert result.exit_code == 0, result.output
        root = workspace / "splent_feature_demo"
        package = root / "src" / "splent_io" / "splent_feature_demo"
        for rel in (*VENDORED_LICENSES, "assets/vendor/npm/antlr4/README.txt"):
            (package / rel).parent.mkdir(parents=True, exist_ok=True)
            (package / rel).write_text("x")
        return root, package

    @pytest.mark.parametrize("feature", FEATURE_TYPES, indirect=True)
    def test_manifest_in_ships_every_license(self, feature, monkeypatch):
        """The sdist, and from it the wheel, take what MANIFEST.in lists."""
        from setuptools.command.egg_info import FileList

        root, package = feature
        monkeypatch.chdir(root)
        files = FileList()
        for line in (root / "MANIFEST.in").read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                files.process_template_line(line)
        shipped = {Path(f).relative_to(package.relative_to(root)) for f in files.files}

        assert {Path(rel) for rel in VENDORED_LICENSES} <= shipped
        assert Path("assets/vendor/npm/antlr4/README.txt") not in shipped

    @pytest.mark.parametrize("feature", FEATURE_TYPES, indirect=True)
    def test_package_data_ships_them_too(self, feature):
        """The pyproject's own table, which no sync rewrites, matched the
        way setuptools' build_py matches it."""
        import glob

        root, package = feature
        tool = tomllib.loads((root / "pyproject.toml").read_text())["tool"]
        patterns = tool["setuptools"]["package-data"]["splent_io.splent_feature_demo"]
        shipped = {
            Path(found).relative_to(package)
            for pattern in patterns
            for found in glob.glob(str(package / pattern), recursive=True)
        }

        assert shipped == {Path(rel) for rel in VENDORED_LICENSES}

    def test_sync_template_leaves_the_pyproject_alone(self):
        """A file type only one feature ships belongs in its package-data,
        which survives feature:sync-template; MANIFEST.in does not."""
        from splent_cli.utils.template_drift import FEATURE_FILES

        assert "MANIFEST.in" in FEATURE_FILES
        assert "pyproject.toml" not in FEATURE_FILES
