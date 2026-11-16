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
