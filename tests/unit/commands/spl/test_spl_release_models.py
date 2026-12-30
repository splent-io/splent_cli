"""spl:release brings the model of each feature with its version."""

import pytest

pytest.importorskip("flamapy.core")

from splent_framework.params.schema import read_pyproject  # noqa: E402

from splent_cli.commands.spl import spl_publish, spl_release  # noqa: E402
from splent_cli.services import line_matrix, line_products, spl_store  # noqa: E402
from tests.unit.commands.spl.test_spl_release import line  # noqa: E402, F401
from tests.unit.commands.spl.test_spl_release_publish import shop  # noqa: E402, F401
from tests.unit.commands.spl.test_spl_test import FakeLab, lab  # noqa: E402, F401

CACHE = """features
	cache {org 'splent-io', package 'splent_feature_cache'}
		mandatory
			Integer cache_mb {param 'CACHE_SIZE'}
"""
AUTH = """features
	auth {org 'splent-io', package 'splent_feature_auth'}
		mandatory
			Integer auth_photo_mb {param 'AUTH_PHOTO'}
"""
RULE = "cache.cache & auth.auth => cache.cache_mb >= auth.auth_photo_mb"


def _schema(short, key, front, value):
    splent = {
        "config": {key: value},
        "config_schema": {key: {"type": "size", "uvl": True, "front": front}},
    }
    read = read_pyproject(f"splent_feature_{short}", {"tool": {"splent": splent}})
    return {k: p.as_dict() for k, p in read.params.items()}


@pytest.fixture
def models(line, monkeypatch, tmp_path):  # noqa: F811
    """cache and auth publish a model, and the marketplace gives DOIs."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "user-cache"))
    index = line_matrix.index_for(None)
    entries = {f["short"]: f for f in index["features"]}
    entries["cache"]["uvl"] = CACHE
    entries["cache"]["schema"] = _schema("cache", "CACHE_SIZE", "request_limit", "50M")
    entries["auth"]["uvl"] = AUTH
    entries["auth"]["schema"] = _schema("auth", "AUTH_PHOTO", "request_size", "5M")
    sent = []

    def publish(spl_name, registry_option, dry_run):
        workspace = line.path.parent.parent
        sent.append(open(spl_store.find_uvl(workspace, spl_name)).read())
        pin = spl_store.SplPin(name=spl_name, doi=f"10.1/{len(sent)}", version="2")
        spl_store.write_metadata(line.path.parent, pin)

    monkeypatch.setattr(spl_publish.cli_command, "callback", publish)

    class Models:
        published, features = sent, entries
        folder = line.path.parent
        text = property(lambda self: (self.folder / "shop_spl.uvl").read_text())

        def run(self, *args, answer="y\n"):
            from click.testing import CliRunner

            return CliRunner().invoke(
                spl_release.cli_command, ["shop_spl", *args], input=answer
            )

    return Models()


def test_the_line_gets_the_models_the_rule_and_a_doi(models, line):  # noqa: F811
    result = models.run()
    assert result.exit_code == 0, result.output
    assert (models.folder / "models" / "cache.uvl").read_text() == CACHE
    assert RULE in models.text
    (sent,) = models.published
    assert "imports" not in sent and "Integer cache_mb" in sent
    assert line.read()["model"]["doi"] == "10.1/1"
    assert "shop_spl.uvl models metadata.toml" in result.output


def test_what_is_tested_is_the_model_of_the_versions(models):
    models.run()
    assert all("Integer cache_mb" in t.spec["line"]["uvl"] for t in FakeLab.ran)


def test_saying_no_leaves_the_folder_as_it_was(models, line):  # noqa: F811
    before = models.text
    result = models.run(answer="n\n")
    assert result.exit_code != 0
    assert models.text == before and not models.published
    assert not list((models.folder / "models").glob("*"))
    assert not line.path.exists()


def test_with_the_same_models_there_is_no_release(models):
    models.run()
    result = models.run()
    assert "newest of everything" in result.output, result.output
    assert len(models.published) == 1


def test_an_upgrade_that_stays_out_leaves_its_model_out(models, line):  # noqa: F811
    models.run()
    models.features["cache"]["uvl"] = CACHE.replace("cache_mb", "cache_room_mb")
    line.publish("cache", "v1.0.1")
    line.publish("auth", "v1.0.1")
    line.breaks(lambda features, spec: ["cache"] if "cache@v1.0.1" in str(spec) else [])
    result = models.run()
    assert result.exit_code == 0, result.output
    assert (models.folder / "models" / "cache.uvl").read_text() == CACHE
    assert line.read()["features"]["auth"]["version"] == "v1.0.1"
    assert len(models.published) == 1


def test_a_product_that_would_break_stops_it(models, line):  # noqa: F811
    line.product(
        "small_shop",
        "splent-io/splent_feature_auth@v1.0.0",
        "splent-io/splent_feature_cache@v1.0.0",
        extra='[tool.splent.config]\nCACHE_SIZE = "2M"\n',
    )
    FakeLab.ran.clear()
    result = models.run()
    assert result.exit_code == 1
    assert (
        "small_shop: the constraint (cache & auth) => cache_mb >= auth_photo_mb "
        "does not hold" in result.output
    ), result.output
    assert "cache_mb is 2, auth_photo_mb is 5" in result.output
    assert not FakeLab.ran and not models.published


def test_the_settings_of_published_products_count(models, line, monkeypatch):  # noqa: F811
    line.follower("far_shop", "auth", "cache")
    monkeypatch.setattr(
        line_products, "published_config", lambda entry: {"CACHE_SIZE": "2M"}
    )
    result = models.run()
    assert result.exit_code == 1 and "far_shop: the constraint" in result.output

    monkeypatch.setattr(line_products, "published_config", lambda entry: None)
    result = models.run()
    assert result.exit_code == 0, result.output
    assert "not checked" in result.output and "far_shop" in result.output


def test_the_ci_leaves_a_new_model_for_a_person(shop, models, line):  # noqa: F811
    assert models.run().exit_code == 0
    folder = models.folder
    from tests.unit.commands.spl.test_spl_release_publish import _git

    _git(folder, "add", "-A")
    _git(folder, "commit", "-qm", "Models")
    _git(folder, "push", "-q", "origin", "main")
    models.features["cache"]["uvl"] = CACHE.replace("cache_mb", "cache_room_mb")
    line.publish("cache", "v1.0.1")
    result = shop.publish()
    assert result.exit_code == 0, result.output
    ((title, body),) = shop.issues
    assert title == "cache v1.0.1 waits for a person in shop_spl"
    assert "splent spl:release shop_spl" in body
    assert len(models.published) == 1 and shop.clean()

    line.publish("auth", "v1.0.1")
    result = shop.publish()
    assert result.exit_code == 0, result.output
    released = tomllib_of(folder)["features"]
    assert released["auth"]["version"] == "v1.0.1"
    assert released["cache"]["version"] == "v1.0.0"
    assert shop.issues


def tomllib_of(folder):
    import tomllib

    return tomllib.loads((folder / "splent.line.toml").read_text())
