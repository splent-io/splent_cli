"""From an empty workspace to a valid product, and keeping it current."""

import tomllib


def test_a_feature_outside_the_line_fails_validation_until_added(sandbox):
    ws = sandbox.workspace("ws")
    sandbox.splent(ws, "spl:create", "shop_line")
    sandbox.splent(
        ws, "feature:create", "splent-io/splent_feature_notes", "--type", "light"
    )
    sandbox.splent(ws, "product:create", "shop", "--spl", "shop_line")
    sandbox.splent(ws, "product:select", "shop")
    sandbox.splent(ws, "feature:add", "splent-io/splent_feature_notes")

    refused = sandbox.splent(ws, "product:validate", ok=False)
    assert refused.returncode != 0
    assert "not in UVL: notes" in refused.output

    # The line is edited with no product selected.
    sandbox.splent(ws, "product:deselect")
    sandbox.splent(
        ws, "spl:add-feature", "shop_line", "splent_feature_notes", input="y\n"
    )
    sandbox.splent(ws, "product:select", "shop")

    assert "Product is valid" in sandbox.splent(ws, "product:validate").output


def test_a_new_product_records_what_it_was_made_of(shop):
    pyproject = tomllib.loads((shop / "shop" / "pyproject.toml").read_text())
    splent = pyproject["tool"]["splent"]

    assert splent["spl"] == "shop_line"
    assert splent["features"] == ["splent-io/splent_feature_notes"]
    uvl = (shop / "splent_spl_shop_line" / "shop_line.uvl").read_text()
    assert "package 'splent_feature_notes'" in uvl


def test_an_edited_workflow_is_drift_until_synced(sandbox, shop):
    assert sandbox.splent(shop, "product:drift", "--check").returncode == 0

    workflow = shop / "shop" / ".forgejo" / "workflows" / "splent-validate.yml"
    written = workflow.read_text()
    workflow.write_text(written + "# edited by hand\n")

    drifted = sandbox.splent(shop, "product:drift", "--check", ok=False)
    assert drifted.returncode == 1
    assert "splent-validate.yml" in drifted.output

    sandbox.splent(shop, "product:sync-template", "--ci", "--yes")

    assert workflow.read_text() == written
    sandbox.splent(shop, "product:drift", "--check")


def test_a_product_workflow_alerts_on_failure(shop):
    workflow = shop / "shop" / ".forgejo" / "workflows" / "splent-validate.yml"

    assert "splent_ci_alert@v1" in workflow.read_text()
