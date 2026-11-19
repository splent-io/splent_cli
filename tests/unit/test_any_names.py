"""A product called POPEYE, with features called OFELIA and BRUTUS.

Nothing in SPLENT may depend on a folder being called like a convention
(``splent_feature_*``, ``splent_spl_*``) or like the product inside it. What
a folder is comes from what it holds; a product's name is its
[project].name; a feature's name is its package. This workspace breaks
every convention at once, and every command that finds, names or runs
something must still get it right.

* POPEYE/ holds the product ``Popeye_App`` (upper case: Docker will not take
  it as is) and uses OFELIA from its checkout and BRUTUS at a release.
* OFELIA/ holds the feature ``ofelia`` of the namespace ``acme``.
* BRUTUS/ holds the feature ``brutus`` of the namespace ``acme``.
* LINE/ holds the product line ``sailors_spl``.
"""

import json

import pytest
from click.testing import CliRunner

from splent_cli.services import compose, context, web_container
from splent_cli.utils import workspace_entities as entities
from splent_cli.utils.feature_utils import (
    editable_feature_dirs,
    get_normalize_feature_name_in_splent_format,
)

PRODUCT = """\
[project]
name = "Popeye_App"
version = "2.0.0"

[tool.splent]
spl = "sailors_spl"
features = [
    "acme/ofelia",
    "acme/brutus@v1.2.0",
]
"""


def _feature(root, folder, ns, name, version):
    (root / folder / "src" / ns / name).mkdir(parents=True)
    (root / folder / "src" / ns / name / "__init__.py").write_text("")
    (root / folder / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{version}"\n\n[tool.splent.contract]\n'
    )


@pytest.fixture
def sailors(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    for var in ("SPLENT_APP", "SPLENT_APP_DIR", "SPLENT_ENV"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "POPEYE" / "src" / "Popeye_App").mkdir(parents=True)
    (tmp_path / "POPEYE" / "pyproject.toml").write_text(PRODUCT)
    _feature(tmp_path, "OFELIA", "acme", "ofelia", "0.3.0")
    _feature(tmp_path, "BRUTUS", "acme", "brutus", "1.3.0")
    (tmp_path / "LINE").mkdir()
    (tmp_path / "LINE" / "metadata.toml").write_text('[spl]\nname = "sailors_spl"\n')
    return tmp_path


def test_every_folder_is_what_it_holds(sailors):
    kinds = {e.folder: (e.kind, e.name) for e in entities.scan(sailors).entities}

    assert kinds == {
        "POPEYE": (entities.PRODUCT, "Popeye_App"),
        "OFELIA": (entities.FEATURE, "ofelia"),
        "BRUTUS": (entities.FEATURE, "brutus"),
        "LINE": (entities.SPL, "sailors_spl"),
    }


def test_the_editable_features_are_found_by_their_package(sailors):
    found = {(ns, name) for ns, name, _ in editable_feature_dirs(sailors)}

    assert found == {("acme", "ofelia"), ("acme", "brutus")}


def test_a_short_name_is_not_given_a_prefix_a_real_feature_lacks(sailors):
    assert get_normalize_feature_name_in_splent_format("ofelia") == "ofelia"
    # A name no feature in reach has still gets SPLENT's short form.
    assert get_normalize_feature_name_in_splent_format("auth") == "splent_feature_auth"


def test_selecting_the_product_writes_its_name_and_its_folder(sailors):
    from splent_cli.commands.product.product_select import select_app

    result = CliRunner(mix_stderr=False).invoke(select_app, ["POPEYE"])

    assert result.exit_code == 0, result.output
    env = (sailors / ".env").read_text()
    assert "SPLENT_APP=Popeye_App\n" in env
    assert "SPLENT_APP_DIR=POPEYE\n" in env


def test_the_product_is_found_by_its_name_too(sailors, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "Popeye_App")

    assert context.active_app() == "POPEYE"
    assert context.product_name() == "Popeye_App"


def test_docker_gets_a_name_it_accepts(sailors, monkeypatch):
    monkeypatch.setenv("SPLENT_APP", "Popeye_App")
    monkeypatch.setenv("SPLENT_APP_DIR", "POPEYE")

    assert context.docker_name("POPEYE") == "popeye_app"
    assert web_container.name("POPEYE") == "popeye_app_web"
    assert web_container.name("POPEYE", "prod") == "popeye_app_web_deploy"
    assert compose.project_name("POPEYE", "dev") == "popeye_app_dev"
    assert compose.deploy_project_name("POPEYE") == "popeye_app_deploy"
    # The network too, whether the product comes as its folder or its name.
    assert compose.network_name("POPEYE") == "popeye_app_network"
    assert compose.network_name("Popeye_App") == "popeye_app_network"
    assert (
        compose.feature_project_name("acme/ofelia", "POPEYE", "dev")
        == "popeye_app_acme_ofelia_dev"
    )


def test_the_templates_name_the_product_and_never_its_folder(sailors, monkeypatch):
    from splent_cli.utils.template_drift import (
        product_ctx,
        render_template,
        resolve_product_rel,
    )

    monkeypatch.setattr(
        "splent_cli.utils.template_drift._forge_host", lambda: "forge.example"
    )
    ctx = product_ctx("POPEYE")

    assert ctx["product_name"] == "Popeye_App"
    assert ctx["product_docker"] == "popeye_app"
    assert (
        resolve_product_rel("docker/Dockerfile.{name}.dev", "POPEYE")
        == "docker/Dockerfile.Popeye_App.dev"
    )
    for template in (
        "product/product_docker-compose.dev.yml.j2",
        "product/product_entrypoint.dev.sh.j2",
        "product/product_Dockerfile.dev.j2",
        "product/product_00_install_features.sh.j2",
    ):
        text = render_template(template, ctx)
        assert "POPEYE" not in text, template
    compose_dev = render_template("product/product_docker-compose.dev.yml.j2", ctx)
    assert "container_name: popeye_app_web" in compose_dev
    assert "SPLENT_APP_DIR: ${SPLENT_APP_DIR:-Popeye_App}" in compose_dev
    assert "SPLENT_APP: Popeye_App" in compose_dev


def test_workspace_status_tells_editable_from_pinned(sailors, monkeypatch):
    from splent_cli.commands.workspace.workspace_status import workspace_status

    monkeypatch.setenv("SPLENT_APP", "Popeye_App")
    result = CliRunner(mix_stderr=False).invoke(
        workspace_status, ["--json", "--no-git"]
    )

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["selected"] == "POPEYE"
    [product] = data["products"]
    assert (product["folder"], product["name"], product["spl"]) == (
        "POPEYE",
        "Popeye_App",
        "sailors_spl",
    )
    assert (product["features"], product["editable"]) == (2, 1)
    uses = {f["name"]: f["uses"] for f in data["features"]}
    assert uses["ofelia"] == [
        {"product": "POPEYE", "version": None, "lists": ["features"], "editable": True}
    ]
    assert uses["brutus"][0]["version"] == "v1.2.0"
    assert data["spls"] == [{"folder": "LINE", "name": "sailors_spl"}]


def test_workspace_status_reads_as_a_table(sailors):
    from splent_cli.commands.workspace.workspace_status import workspace_status

    result = CliRunner(mix_stderr=False).invoke(workspace_status, ["--no-git"])

    assert result.exit_code == 0, result.output
    assert "Popeye_App" in result.output
    assert "POPEYE editable" in result.output
    assert "POPEYE v1.2.0" in result.output


def test_the_package_is_the_product_name_not_its_folder(sailors):
    assert entities.package_of(sailors / "POPEYE") == "Popeye_App"
    # A folder with no product in it is reported by its own name.
    assert entities.package_of(sailors / "LINE") == "LINE"


def test_db_seed_imports_the_seeders_of_the_package(sailors, monkeypatch):
    from splent_cli.commands.database import db_seed

    monkeypatch.setenv("SPLENT_APP", "Popeye_App")
    monkeypatch.setenv("SPLENT_APP_DIR", "POPEYE")
    imported = []
    monkeypatch.setattr(
        db_seed, "_load_seeders", lambda module, *a, **k: imported.append(module) or []
    )

    db_seed._product_seeders([])

    assert imported == ["Popeye_App.seeders"]


@pytest.mark.parametrize("module", ["POPEYE", "Popeye_App"])
def test_db_seed_takes_the_product_by_its_folder_or_its_name(
    sailors, monkeypatch, module
):
    from splent_cli.commands.database import db_seed

    monkeypatch.setenv("SPLENT_APP", "Popeye_App")
    monkeypatch.setenv("SPLENT_APP_DIR", "POPEYE")
    seeder = type("PopeyeSeeder", (), {})
    monkeypatch.setattr(db_seed, "_product_seeders", lambda errors: [seeder])
    monkeypatch.setattr(
        db_seed, "get_features_from_pyproject", lambda: ["acme/brutus@v1.2.0"]
    )
    monkeypatch.setattr(db_seed, "_resolve_feature_order", lambda f: list(f))

    assert db_seed.get_installed_seeders(module) == ([seeder], [])


def test_check_product_reads_the_templates_of_the_package(sailors):
    from splent_cli.commands.check.check_product import _broken_static_links

    templates = sailors / "POPEYE" / "src" / "Popeye_App" / "templates"
    templates.mkdir()
    (templates / "base.html").write_text(
        "<img src=\"{{ url_for('static', filename='gone.png') }}\">\n"
    )

    broken = _broken_static_links(str(sailors / "POPEYE"))

    assert [(rel, filename) for rel, _, _, filename in broken] == [
        ("templates/base.html", "gone.png")
    ]


def test_the_frontend_check_reads_the_templates_of_the_package(sailors):
    from splent_cli.utils.frontend_check import _product_sources

    templates = sailors / "POPEYE" / "src" / "Popeye_App" / "templates"
    templates.mkdir()
    (templates / "base.html").write_text("<p>hi</p>\n")

    paths = [path for path, _, _ in _product_sources(str(sailors / "POPEYE"))]

    assert paths == ["src/Popeye_App/templates/base.html"]


def test_product_test_takes_the_product_by_its_name_too(sailors):
    """product:release asks for the tests of the product by its name."""
    from splent_cli.commands.product.product_test import _folder_of

    assert _folder_of(str(sailors), "Popeye_App") == "POPEYE"
    assert _folder_of(str(sailors), "POPEYE") == "POPEYE"
    # one it does not know is left as given, to be reported as not found
    assert _folder_of(str(sailors), "nobody") == "nobody"


def test_the_deploy_files_name_the_product_and_never_its_folder(sailors, monkeypatch):
    """The CI checks a product out under its name, the workspace may not: the
    deploy files product:build writes must come out the same in both."""
    from splent_cli.commands.product.product_build import (
        _DATABASE_NAMES,
        apply_production_policies,
        resolve_product_placeholders,
    )
    from splent_cli.commands.product.product_deploy import suggest_value
    from splent_cli.services import deploy_bundle
    from splent_cli.utils.frontend_check import product_shell

    monkeypatch.setenv("SPLENT_APP", "Popeye_App")

    assert resolve_product_placeholders("__PRODUCT__", "POPEYE", prod=True) == (
        "popeye_app"
    )
    assert (
        resolve_product_placeholders(
            "http://__PRODUCT___autodeploy:8080", "POPEYE", prod=True
        )
        == "http://popeye_app_autodeploy:8080"
    )
    assert suggest_value("MARIADB_DATABASE", "POPEYE") == "popeye_app_db"
    assert _DATABASE_NAMES["MARIADB_USER"].format(product="popeye_app") == (
        "popeye_app_db_user"
    )
    compose_data = {"services": {"popeye_app_db_deploy": {"image": "mariadb:11"}}}
    apply_production_policies(compose_data, "POPEYE")
    assert "healthcheck" in compose_data["services"]["popeye_app_db_deploy"]
    assert product_shell(sailors / "POPEYE").product == "Popeye_App"
    readme = deploy_bundle.readme(
        context.product_name("POPEYE"), image="x", published=False, required=[]
    )
    assert readme.startswith("# Running Popeye_App")
