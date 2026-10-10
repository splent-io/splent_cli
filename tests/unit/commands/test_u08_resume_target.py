"""release:resume acts on the product it is told about, with the run's channels.

* ``product:<name>`` names a product of the workspace, so the hint that
  product:release --product <name> prints resumes that product and not the
  selected one
* ``--no-docker`` keeps a deliberately withheld image withheld
* a failed upload says what is known about the tag, not "already pushed"
* the permanent forge release body follows the declared channels, not a
  per-run --no-pypi
"""

from unittest.mock import patch

import pytest
from click.testing import CliRunner

from splent_cli.commands.release.release_resume import release_resume, resolve_target
from splent_cli.services import release, release_gate


def _product(ws, name, *, channels=None):
    product = ws / name
    product.mkdir()
    body = f'[project]\nname = "{name}"\nversion = "1.0.0"\n\n[tool.splent]\nfeatures = []\n'
    if channels is not None:
        body += (
            "\n[tool.splent.release]\nchannels = ["
            + ", ".join(f'"{c}"' for c in channels)
            + "]\n"
        )
    (product / "pyproject.toml").write_text(body)
    return product


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "my_app")
    monkeypatch.setenv("DOCKERHUB_USERNAME", "me")
    _product(tmp_path, "my_app")
    _product(tmp_path, "other_app")
    return tmp_path


def _report(*, docker=True, forge=None, pypi_published=True, docker_published=False):
    statuses = [
        forge
        or release_gate.ChannelStatus(
            release_gate.FORGE, ok=True, tag_exists=True, already_published=True
        ),
        release_gate.ChannelStatus(
            release_gate.PYPI, ok=True, already_published=pypi_published
        ),
    ]
    if docker:
        statuses.append(
            release_gate.ChannelStatus(
                release_gate.DOCKER, ok=True, already_published=docker_published
            )
        )
    return release_gate.GateReport(statuses=statuses)


def _invoke(args, report):
    with (
        patch.object(release, "get_repo_from_path", return_value="org/other_app"),
        patch.object(release, "local_tag_exists", return_value=True),
        patch.object(release, "git_is_clean", return_value=True),
        patch.object(release, "head_is_at_tag", return_value=True),
        patch.object(release_gate, "run_gate", return_value=report) as gate,
        patch.object(release, "create_github_release", return_value=None) as gh,
        patch.object(release, "build_and_upload_pypi") as pypi,
        patch("splent_cli.commands.clear.clear_build.clean_build_artifacts"),
        patch(
            "splent_cli.commands.product.product_release.release_docker_image"
        ) as docker,
        patch("splent_cli.services.index_refresh.request_rebuild"),
        patch("subprocess.run") as sub,
    ):
        sub.return_value.returncode = 0
        result = CliRunner(mix_stderr=False).invoke(release_resume, args)
    return result, {"gate": gate, "gh": gh, "pypi": pypi, "docker": docker}


# ── product:<name> ────────────────────────────────────────────────────


class TestNamedProductTarget:
    def test_product_name_resolves_to_that_product(self, ws):
        path, label, kind = resolve_target("product:other_app", str(ws))
        assert path == str(ws / "other_app")
        assert label == "other_app"
        assert kind == "product"

    def test_bare_product_still_means_the_selected_one(self, ws):
        path, label, kind = resolve_target("product", str(ws))
        assert label == "my_app"
        assert kind == "product"

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "missing_app",
            "../my_app",
            "my_app/..",
            ".hidden",
            "a/b",
            # Opens my_app on a case-insensitive filesystem, and would name
            # the Docker image 'me/MY_APP', which is not a valid repository.
            "MY_APP",
            # An alias of my_app: its code would be published as alias_app.
            "alias_app",
        ],
    )
    def test_a_name_that_is_not_a_workspace_product_is_refused(self, ws, name):
        (ws / ".hidden").mkdir()
        (ws / "alias_app").symlink_to(ws / "my_app")
        with pytest.raises(SystemExit) as exc:
            resolve_target(f"product:{name}", str(ws))
        assert exc.value.code == 1

    def test_a_feature_directory_is_not_a_product(self, ws):
        feature = ws / "splent_feature_demo"
        feature.mkdir()
        (feature / "pyproject.toml").write_text(
            '[project]\nname = "splent_feature_demo"\nversion = "0.1.0"\n'
        )
        with pytest.raises(SystemExit):
            resolve_target("product:splent_feature_demo", str(ws))

    def test_resume_of_a_named_product_reads_that_product(self, ws):
        """SPLENT_APP is my_app; the resume must still publish other_app."""
        result, mocks = _invoke(["product:other_app", "--yes"], _report())

        assert result.exit_code == 0, result.output
        assert mocks["gate"].call_args.kwargs["package"] == "other_app"
        targets = mocks["gate"].call_args.kwargs["image_targets"]
        assert [t.path for t in targets] == ["org/other_app"]
        assert mocks["docker"].call_args.args[0] == "other_app"
        assert "Resuming other_app v1.0.0" in result.output


# ── --no-docker ───────────────────────────────────────────────────────


class TestNoDocker:
    def test_resume_product_respects_no_docker(self, ws):
        result, mocks = _invoke(
            ["product:other_app", "--no-docker", "--yes"], _report(docker=False)
        )

        assert result.exit_code == 0, result.output
        channels = mocks["gate"].call_args.kwargs["channels"]
        assert release_gate.DOCKER not in channels
        assert mocks["gate"].call_args.kwargs["image_targets"] is None
        mocks["docker"].assert_not_called()

    def test_without_the_flag_the_image_is_still_covered(self, ws):
        result, mocks = _invoke(["product:other_app", "--yes"], _report())
        assert result.exit_code == 0, result.output
        assert release_gate.DOCKER in mocks["gate"].call_args.kwargs["channels"]
        mocks["docker"].assert_called_once()


# ── What a failed upload says about the tag ───────────────────────────


@pytest.fixture
def other_selected(ws, monkeypatch):
    """These cases are about the channels, so they use the plain target."""
    monkeypatch.setenv("SPLENT_APP", "other_app")
    return ws


def _published_image():
    return release_gate.ChannelStatus(
        release_gate.DOCKER, ok=True, already_published=True
    )


class TestUploadFailureWording:
    def _forge(self, *, tag_exists, ok=True):
        return release_gate.ChannelStatus(
            release_gate.FORGE,
            ok=ok,
            tag_exists=tag_exists,
            already_published=tag_exists,
        )

    def test_resume_upload_failure_without_a_remote_tag_is_not_called_divergence(
        self, other_selected
    ):
        report = _report(
            docker=False, forge=self._forge(tag_exists=False), pypi_published=False
        )
        report.statuses.append(_published_image())
        _, mocks = _invoke(["product", "--yes"], report)
        assert mocks["pypi"].call_args.kwargs["diverged"] is False

    def test_a_tag_already_on_the_forge_is_a_divergence(self, other_selected):
        report = _report(
            docker=False, forge=self._forge(tag_exists=True), pypi_published=False
        )
        report.statuses.append(_published_image())
        _, mocks = _invoke(["product", "--yes"], report)
        assert mocks["pypi"].call_args.kwargs["diverged"] is True

    def test_with_the_forge_off_the_state_of_the_tag_is_unknown(self, other_selected):
        report = release_gate.GateReport(
            statuses=[
                release_gate.ChannelStatus(release_gate.FORGE, skipped=True),
                release_gate.ChannelStatus(
                    release_gate.PYPI, ok=True, already_published=False
                ),
                _published_image(),
            ]
        )
        _, mocks = _invoke(["product", "--no-forge", "--yes"], report)
        assert mocks["pypi"].call_args.kwargs["diverged"] is None


# ── The permanent release body ────────────────────────────────────────


class TestReleaseBodyFollowsDeclaredChannels:
    def _missing_release(self):
        return _report(
            docker=False,
            forge=release_gate.ChannelStatus(
                release_gate.FORGE, ok=True, tag_exists=True, already_published=False
            ),
        )

    def test_resume_no_pypi_keeps_pypi_install_line(self, other_selected):
        """A --no-pypi resume (a 429, say) is not a decision about the version."""
        report = release_gate.GateReport(
            statuses=[self._missing_release().forge, _published_image()]
        )
        result, mocks = _invoke(["product", "--no-pypi", "--yes"], report)
        assert result.exit_code == 0, result.output
        assert mocks["gh"].call_args.kwargs["on_pypi"] is True

    def test_a_package_declared_off_pypi_says_so(self, ws, monkeypatch):
        _product(ws, "forge_only_app", channels=["forge"])
        monkeypatch.setenv("SPLENT_APP", "forge_only_app")
        report = release_gate.GateReport(
            statuses=[self._missing_release().forge, _published_image()]
        )
        result, mocks = _invoke(["product", "--yes"], report)
        assert result.exit_code == 0, result.output
        assert mocks["gh"].call_args.kwargs["on_pypi"] is False
