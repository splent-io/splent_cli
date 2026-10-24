"""The production stack comes back on its own, and says whether it is healthy.

The marketplace rehearsal found that the deploy compose set no restart policy:
after a host reboot, a docker daemon restart or an OOM kill the product stayed
down until somebody noticed. The web service had no healthcheck either, so
`docker ps` showed "Up" for a container whose app answered nothing.

The fix lives in two places. The prod compose template carries the policy and
the healthchecks for new products, and product:build applies them to the
merged deploy compose, so every existing product, and every service a feature
adds to the deploy, gets them on its next build without hand edits.
"""

import http.server
import socket
import subprocess
import sys
import threading

import pytest
import yaml
from click.testing import CliRunner

from tests.conftest import link_pinned_feature

from splent_cli.commands.product.product_build import (
    DB_HEALTHCHECK,
    LEGACY_WEB_HEALTH_PROBES,
    RESTART_POLICY,
    WEB_HEALTH_PROBE,
    WEB_HEALTHCHECK,
    apply_production_policies,
    product_build,
)
from splent_cli.utils.template_drift import product_ctx, render_template

APP = "test_app"


def _rendered_prod_compose(product="probe_app"):
    return yaml.safe_load(
        render_template(
            "product/product_docker-compose.prod.yml.j2", product_ctx(product)
        )
    )


# ---------------------------------------------------------------------------
# The template new products are scaffolded from
# ---------------------------------------------------------------------------


class TestTheProdComposeTemplate:
    def test_web_and_db_restart_unless_stopped(self):
        services = _rendered_prod_compose()["services"]
        assert services["probe_app_web_deploy"]["restart"] == "unless-stopped"
        assert services["probe_app_db_deploy"]["restart"] == "unless-stopped"

    def test_web_has_the_same_healthcheck_product_build_applies(self):
        web = _rendered_prod_compose()["services"]["probe_app_web_deploy"]
        assert web["healthcheck"]["test"] == WEB_HEALTHCHECK["test"]
        assert web["healthcheck"]["start_period"] == WEB_HEALTHCHECK["start_period"]

    def test_web_probe_needs_nothing_but_python(self):
        test = _rendered_prod_compose()["services"]["probe_app_web_deploy"][
            "healthcheck"
        ]["test"]
        assert test[:3] == ["CMD", "python3", "-c"]
        assert "curl" not in " ".join(test) and "wget" not in " ".join(test)

    def test_db_keeps_its_healthcheck(self):
        db = _rendered_prod_compose()["services"]["probe_app_db_deploy"]
        assert db["healthcheck"]["test"] == DB_HEALTHCHECK["test"]


# ---------------------------------------------------------------------------
# The probe itself, against a real HTTP server
# ---------------------------------------------------------------------------


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(status, **by_path):
    """A server answering STATUS, or BY_PATH's for a path it names
    (``readyz=503``)."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = by_path.get(self.path.strip("/"), status)
            self.send_response(code)
            if code in (301, 302):
                self.send_header("Location", "/login")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _probe(port):
    code = WEB_HEALTH_PROBE.replace("5000", str(port))
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, timeout=20
    ).returncode


def _healthy(status, **by_path):
    server = _serve(status, **by_path)
    try:
        return _probe(server.server_address[1]) == 0
    finally:
        server.shutdown()


class TestTheWebProbe:
    def test_ready_is_healthy(self):
        assert _healthy(200)

    def test_not_ready_is_unhealthy_whatever_the_home_page_says(self):
        """A broken database behind a home page served from a cache."""
        assert not _healthy(200, readyz=503)

    def test_trusted_hosts_on_the_home_page_does_not_matter(self):
        """With TRUSTED_HOSTS set, "/" answers 400 to a probe of 127.0.0.1,
        and the deploy wait never saw the app come up."""
        assert _healthy(400, readyz=200)

    @pytest.mark.parametrize("status", [302, 404, 400])
    def test_an_app_without_readyz_is_asked_at_home(self, status):
        """A framework before 1.21, or a product that turned the probe off:
        the app's own routes answer /readyz, and "/" below 500 is healthy,
        as before."""
        assert _healthy(status)

    def test_an_app_without_readyz_and_a_broken_home_is_unhealthy(self):
        assert not _healthy(500, readyz=404)

    def test_a_server_error_is_unhealthy(self):
        assert not _healthy(500)

    def test_nothing_listening_is_unhealthy(self):
        assert _probe(_free_port()) != 0

    def test_it_targets_gunicorns_port(self):
        assert "'127.0.0.1', 5000" in WEB_HEALTH_PROBE


# ---------------------------------------------------------------------------
# product:build applies them to every product and every feature service
# ---------------------------------------------------------------------------


class TestApplyProductionPolicies:
    def test_every_service_without_a_policy_gets_unless_stopped(self):
        data = {
            "services": {
                f"{APP}_web_deploy": {"image": "x"},
                f"{APP}_db_deploy": {"image": "mariadb:11.4"},
                "splent_feature_search": {"image": "elasticsearch"},
            }
        }
        apply_production_policies(data, APP)
        for svc in data["services"].values():
            assert svc["restart"] == RESTART_POLICY == "unless-stopped"

    def test_a_policy_a_feature_chose_is_kept(self):
        data = {
            "services": {
                "splent_feature_nginx": {"image": "nginx", "restart": "always"},
                "one_shot": {"image": "job", "restart": "no"},
            }
        }
        apply_production_policies(data, APP)
        assert data["services"]["splent_feature_nginx"]["restart"] == "always"
        assert data["services"]["one_shot"]["restart"] == "no"

    def test_a_service_with_a_swarm_restart_policy_gets_no_restart_key(self):
        """deploy.restart_policy already says how it restarts, and Compose
        warns about or refuses a service that sets both."""
        policy = {"condition": "on-failure", "max_attempts": 3}
        data = {
            "services": {
                "splent_feature_worker": {
                    "image": "w",
                    "deploy": {"restart_policy": policy},
                }
            }
        }
        apply_production_policies(data, APP)
        svc = data["services"]["splent_feature_worker"]
        assert "restart" not in svc
        assert svc["deploy"]["restart_policy"] == policy

    def test_a_deploy_block_without_a_policy_still_gets_one(self):
        data = {"services": {"svc": {"image": "x", "deploy": {"replicas": 1}}}}
        apply_production_policies(data, APP)
        assert data["services"]["svc"]["restart"] == RESTART_POLICY

    def test_an_unquoted_no_from_yaml_stays_a_one_shot(self):
        """YAML 1.1 reads an unquoted `restart: no` as false. The one-shot job
        must keep not restarting, and the written file must say "no", which
        is what Compose accepts."""
        data = yaml.safe_load(
            "services:\n  migrate_once:\n    image: job\n    restart: no\n"
        )
        assert data["services"]["migrate_once"]["restart"] is False

        apply_production_policies(data, APP)

        assert data["services"]["migrate_once"]["restart"] == "no"
        assert "restart: 'no'" in yaml.safe_dump(data)

    def test_web_gets_a_healthcheck_and_an_own_one_is_kept(self):
        data = {"services": {f"{APP}_web_deploy": {"image": "x"}}}
        apply_production_policies(data, APP)
        assert data["services"][f"{APP}_web_deploy"]["healthcheck"] == WEB_HEALTHCHECK

        own = {"test": ["CMD", "true"]}
        data = {"services": {f"{APP}_web_deploy": {"image": "x", "healthcheck": own}}}
        apply_production_policies(data, APP)
        assert data["services"][f"{APP}_web_deploy"]["healthcheck"] == own

    def test_the_probe_an_older_cli_wrote_asks_readyz_now(self):
        """A product created before the probe asked /readyz has the old one,
        on "/", in its docker-compose.prod.yml."""
        old = {
            "test": ["CMD", "python3", "-c", LEGACY_WEB_HEALTH_PROBES[0]],
            "interval": "10s",
        }
        data = {"services": {f"{APP}_web_deploy": {"image": "x", "healthcheck": old}}}
        apply_production_policies(data, APP)
        healthcheck = data["services"][f"{APP}_web_deploy"]["healthcheck"]
        assert healthcheck["test"] == WEB_HEALTHCHECK["test"]
        assert healthcheck["interval"] == "10s"

    def test_a_mariadb_service_without_a_healthcheck_gets_one(self):
        data = {"services": {f"{APP}_db_deploy": {"image": "mariadb:11.4"}}}
        apply_production_policies(data, APP)
        assert data["services"][f"{APP}_db_deploy"]["healthcheck"] == DB_HEALTHCHECK

    def test_feature_services_get_no_healthcheck_of_ours(self):
        data = {"services": {"splent_feature_redis": {"image": "redis"}}}
        apply_production_policies(data, APP)
        assert "healthcheck" not in data["services"]["splent_feature_redis"]


# The compose file products scaffolded before this change still carry: no
# restart policy and no web healthcheck.
OLD_PROD_COMPOSE = f"""services:
  {APP}_web_deploy:
    image: {APP}:latest
    ports:
      - "5000:5000"
  {APP}_db_deploy:
    image: mariadb:11.4
    healthcheck:
      test: ["CMD-SHELL", "mariadb -e 'SELECT 1'"]
"""


def _redis_feature(ws):
    root = (
        ws / ".splent_cache" / "features" / "splent_io" / "splent_feature_redis@v1.0.0"
    )
    (root / "docker").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "splent_feature_redis"\n')
    (root / "docker" / "docker-compose.yml").write_text(
        "services:\n  splent_feature_redis:\n    image: redis:7.4\n"
    )
    (ws / APP / "pyproject.toml").write_text(
        f'[project]\nname = "{APP}"\nversion = "1.0.0"\n\n'
        '[tool.splent]\nfeatures = ["splent-io/splent_feature_redis@v1.0.0"]\n'
    )
    link_pinned_feature(ws, APP, "splent_feature_redis@v1.0.0")


def test_product_build_gives_an_existing_product_the_policies(product_workspace):
    ws = product_workspace
    (ws / APP / "docker" / "docker-compose.prod.yml").write_text(OLD_PROD_COMPOSE)
    _redis_feature(ws)

    result = CliRunner(mix_stderr=False).invoke(
        product_build, ["--skip-preflight", "--no-image"]
    )

    assert result.exit_code == 0, result.output + result.stderr
    services = yaml.safe_load((ws / APP / "deploy" / "docker-compose.yml").read_text())[
        "services"
    ]
    assert services[f"{APP}_web_deploy"]["restart"] == "unless-stopped"
    assert services[f"{APP}_db_deploy"]["restart"] == "unless-stopped"
    assert services["splent_feature_redis"]["restart"] == "unless-stopped"
    assert services[f"{APP}_web_deploy"]["healthcheck"] == WEB_HEALTHCHECK
    # The product's own database probe is left as it wrote it.
    assert services[f"{APP}_db_deploy"]["healthcheck"]["test"] == [
        "CMD-SHELL",
        "mariadb -e 'SELECT 1'",
    ]


def test_the_written_deploy_compose_keeps_compose_escapes(product_workspace):
    """$$ must reach the file as $$, or Compose interpolates the password
    on the host instead of the shell expanding it in the container."""
    ws = product_workspace
    (ws / APP / "docker" / "docker-compose.prod.yml").write_text(
        f"services:\n  {APP}_db_deploy:\n    image: mariadb:11.4\n"
    )
    result = CliRunner(mix_stderr=False).invoke(
        product_build, ["--skip-preflight", "--no-image"]
    )
    assert result.exit_code == 0, result.output + result.stderr
    text = (ws / APP / "deploy" / "docker-compose.yml").read_text()
    assert "-u$${MARIADB_USER}" in text


def test_the_feature_template_tells_authors_how_to_declare_a_one_shot():
    """The feature contract says it where feature authors read it, in the
    production compose feature:create scaffolds."""
    text = render_template(
        "feature/feature_docker-compose.prod.yml.j2",
        {"feature_name": "splent_feature_x", "short_name": "x", "host_port_ref": "1"},
    )
    assert 'restart: "no"' in text
    assert "unless-stopped" in text
    # The scaffold itself still parses and its service keeps "always".
    data = yaml.safe_load(text)
    assert data["services"]["splent_feature_x"]["restart"] == "always"
