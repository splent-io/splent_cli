from splent_cli.utils.image_pins import (
    compose_findings,
    dockerfile_images,
    float_reason,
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
