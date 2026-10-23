"""What the scaffold's MANIFEST.in puts in a feature's package.

feature:sync-template rewrites MANIFEST.in, so a file type a feature had to
add by hand is lost at the next sync, and its package ships without it.
"""

from pathlib import Path

from splent_cli.utils.template_drift import feature_ctx, render_template

PACKAGE = Path("src/splent_io/splent_feature_demo")


def _shipped(root, monkeypatch, files):
    """The files of ``files`` the rendered MANIFEST.in includes, matched as
    setuptools matches it when it builds the sdist."""
    from setuptools.command.egg_info import FileList

    for rel in files:
        (root / PACKAGE / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / PACKAGE / rel).write_text("x")
    manifest = render_template(
        "feature/feature_MANIFEST.in.j2",
        feature_ctx("splent_io", "splent_feature_demo"),
    )
    monkeypatch.chdir(root)
    found = FileList()
    for line in manifest.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            found.process_template_line(line)
    return {str(Path(f).relative_to(PACKAGE)) for f in found.files}


def test_a_vendored_packages_es_and_commonjs_builds_ship(tmp_path, monkeypatch):
    """dataset and hubfile listed *.mjs and *.cjs by hand."""
    files = [
        "assets/vendor/npm/mustache/mustache.mjs",
        "assets/vendor/npm/antlr4/dist/antlr4.web.mjs",
        "assets/vendor/npm/antlr4/dist/antlr4.web.cjs",
    ]

    assert _shipped(tmp_path, monkeypatch, files) == set(files)


def test_node_modules_never_ship(tmp_path, monkeypatch):
    files = ["assets/node_modules/x/index.mjs", "assets/node_modules/x/index.js"]

    assert _shipped(tmp_path, monkeypatch, files) == set()
