from splent_cli.utils.image_pins import (
    compose_file_for,
    compose_findings,
    dockerfile_images,
    feature_findings,
    file_findings,
    float_reason,
    product_findings,
)

DIGEST = "@sha256:" + "c" * 64


class TestFloatReason:
    def test_a_digest_is_fixed_bytes(self):
        assert float_reason("redis:7.4.12" + DIGEST) is None
        assert float_reason("redis" + DIGEST) is None

    def test_latest_and_no_tag_float(self):
        assert float_reason("mailhog/mailhog:latest") == "latest"
        assert float_reason("nginx") == "no tag, so whatever latest is"

    def test_a_tag_alone_can_be_pushed_again(self):
        assert float_reason("mariadb:11.4") == "tag 11.4 without a digest"

    def test_a_registry_port_is_not_a_tag(self):
        assert float_reason("localhost:5000/app") == "no tag, so whatever latest is"

    def test_interpolated_and_scratch_are_not_judged(self):
        assert float_reason("${SPLENT_IMAGE:-app:latest}") is None
        assert float_reason("scratch") is None


class TestDockerfileImages:
    def test_bases_and_copied_images_without_the_stages(self):
        text = (
            "FROM python:3.13 AS deps\n"
            "FROM --platform=linux/amd64 python:3.13-slim AS pins\n"
            "FROM deps AS builder\n"
            "COPY --from=node:24" + DIGEST + " /usr/local/bin/node /opt/node\n"
            "COPY --from=builder /workspace /workspace\n"
            "COPY --from=0 /x /y\n"
        )
        assert dockerfile_images(text) == [
            "python:3.13",
            "python:3.13-slim",
            "node:24" + DIGEST,
        ]


class TestComposeFindings:
    def test_a_built_image_must_never_be_pulled(self, tmp_path):
        (tmp_path / "Dockerfile.prod").write_text("FROM nginx:1.27.5" + DIGEST + "\n")
        raw = {
            "services": {
                "proxy": {
                    "build": {"context": ".", "dockerfile": "Dockerfile.prod"},
                    "image": "splent/proxy:latest",
                }
            }
        }
        assert compose_findings(raw, str(tmp_path)) == [
            "proxy: builds splent/proxy:latest here but Compose may pull that "
            "name from a registry first (add pull_policy: build)"
        ]
        raw["services"]["proxy"]["pull_policy"] = "build"
        assert compose_findings(raw, str(tmp_path)) == []

    def test_a_build_is_judged_by_its_dockerfile(self, tmp_path):
        (tmp_path / "Dockerfile").write_text("FROM python:3.13-slim\n")
        raw = {"services": {"agent": {"build": "."}}}
        assert compose_findings(raw, str(tmp_path)) == [
            "agent: Dockerfile pulls python:3.13-slim (tag 3.13-slim without a digest)"
        ]


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


class TestComposeFileFor:
    def test_the_env_file_wins_and_the_plain_one_is_the_fallback(self, tmp_path):
        assert compose_file_for(str(tmp_path)) is None
        plain = _write(tmp_path / "docker-compose.yml", "services: {}\n")
        assert compose_file_for(str(tmp_path)) == str(plain)
        prod = _write(tmp_path / "docker-compose.prod.yml", "services: {}\n")
        assert compose_file_for(str(tmp_path)) == str(prod)
        assert compose_file_for(str(tmp_path), "dev") == str(plain)


class TestFileFindings:
    def test_the_products_own_web_image_is_not_a_finding(self, tmp_path):
        # The deploy bundle runs ${SPLENT_IMAGE:-...} in its place.
        path = _write(
            tmp_path / "docker-compose.prod.yml",
            "services:\n"
            "  web:\n    image: my_app:latest\n"
            "  cache:\n    image: redis:7.4\n",
        )
        assert file_findings(str(path), own_image="my_app") == [
            "cache: redis:7.4 (tag 7.4 without a digest)"
        ]
        assert len(file_findings(str(path))) == 2

    def test_an_unreadable_file_has_no_findings(self, tmp_path):
        path = _write(tmp_path / "docker-compose.yml", "services: [\n")
        assert file_findings(str(path)) == []
        assert file_findings(str(tmp_path / "missing.yml")) == []


class TestFeatureFindings:
    def test_every_compose_file_is_read_and_named(self, tmp_path):
        docker = tmp_path / "docker"
        _write(docker / "docker-compose.yml", "services:\n  db:\n    image: mariadb\n")
        _write(
            docker / "docker-compose.prod.yml",
            "services:\n  db:\n    image: mariadb:11.4.13" + DIGEST + "\n",
        )
        assert feature_findings(str(tmp_path)) == [
            "docker-compose.yml: db: mariadb (no tag, so whatever latest is)"
        ]

    def test_a_feature_without_docker_has_none(self, tmp_path):
        assert feature_findings(str(tmp_path)) == []


class TestProductFindings:
    def test_findings_are_owned_by_the_copy_the_product_runs(self, tmp_path):
        from tests.conftest import link_pinned_feature

        product = tmp_path / "my_app"
        _write(
            product / "docker" / "docker-compose.prod.yml",
            "services:\n  web:\n    image: my_app:latest\n",
        )
        pinned = link_pinned_feature(tmp_path, "my_app", "splent_feature_redis@v1.0.0")
        _write(
            pinned / "docker" / "docker-compose.prod.yml",
            "services:\n  redis:\n    image: redis:7.4\n",
        )
        _write(
            pinned / "docker" / "docker-compose.dev.yml",
            "services:\n  redis:\n    image: redis:latest\n",
        )
        _write(
            tmp_path / "splent_feature_mail" / "docker" / "docker-compose.yml",
            "services:\n  mail:\n    image: mailhog/mailhog" + DIGEST + "\n",
        )

        found = product_findings(
            str(tmp_path),
            str(product),
            [
                "splent_io/splent_feature_redis@v1.0.0",
                "splent_io/splent_feature_mail",
                "splent_io/splent_feature_gone@v2.0.0",
            ],
        )

        assert found.findings == [
            (
                "splent_feature_redis@v1.0.0",
                "redis: redis:7.4 (tag 7.4 without a digest)",
            )
        ]
        assert found.owners == ["splent_feature_redis@v1.0.0"]
        assert found.unchecked == ["splent_feature_gone@v2.0.0"]

    def test_the_dev_build_reads_the_dev_files(self, tmp_path):
        from tests.conftest import link_pinned_feature

        product = tmp_path / "my_app"
        product.mkdir()
        pinned = link_pinned_feature(tmp_path, "my_app", "splent_feature_redis@v1.0.0")
        _write(
            pinned / "docker" / "docker-compose.dev.yml",
            "services:\n  redis:\n    image: redis:latest\n",
        )
        found = product_findings(
            str(tmp_path),
            str(product),
            ["splent_io/splent_feature_redis@v1.0.0"],
            "dev",
        )
        assert found.findings == [
            ("splent_feature_redis@v1.0.0", "redis: redis:latest (latest)")
        ]
