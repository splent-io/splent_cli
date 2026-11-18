"""What feature:upgrade asks pip and how it reads the answer.

Each feature left out of the question carries the reason the plan prints
after its name, and the features after it are asked about all the same.
pip is a stand-in that keeps the contract of ``utils.proc.run``.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile

import pytest

from splent_cli.services import registry
from splent_cli.utils import upgrade_plan as up
from splent_cli.utils.proc import CommandTimeout


def _feature(short, version=None, mixed=()):
    name = f"splent_feature_{short}"
    entry = f"splent_io/{name}@{version}" if version else f"splent_io/{name}"
    return up.DeclaredFeature(
        name=name,
        ns_fs="splent_io",
        version=version,
        dist=name.replace("_", "-"),
        entries=(("features", entry),),
        mixed_pins=mixed,
    )


THEME = _feature("theme", "v0.10.0")
THEME_RELEASES = {"splent_feature_theme": ["0.10.0", "0.12.1"]}


def _ask(features, targets=(), releases=None, inline=None, cli="1.27.1"):
    return up.build_requirements(
        features,
        targets=set(targets),
        releases={**THEME_RELEASES, **(releases or {})},
        framework="splent_framework<2,>=1.16",
        cli_version=cli,
        inline=inline,
    )


# Each way a feature is left out, with the feature that follows it.
LEFT_OUT = [
    pytest.param(
        _feature("notes"), {}, (), "is editable", id="editable and not upgraded"
    ),
    pytest.param(
        _feature("auth", "v1.6.2"),
        {},
        (),
        "could not be checked on PyPI",
        id="PyPI did not answer for it",
    ),
    pytest.param(
        _feature("auth", "v1.6.2"),
        {"splent_feature_auth": None},
        (),
        "is not on PyPI",
        id="PyPI has no project",
    ),
    pytest.param(
        _feature("auth", "v1.6.2"),
        {"splent_feature_auth": ["latest", "nightly"]},
        (),
        "is not on PyPI",
        id="PyPI has nothing pip reads as a version",
    ),
    pytest.param(
        _feature("auth", "vbanana"),
        {"splent_feature_auth": ["1.0.0"]},
        (),
        "is pinned at vbanana, which is not a version pip reads",
        id="a pin that is no version",
    ),
    pytest.param(
        _feature("auth", "v2.0.0"),
        {"splent_feature_auth": ["1.0.0", "1.9.9"]},
        ("splent_feature_auth",),
        "has nothing on PyPI at or above v2.0.0",
        id="upgraded with nothing newer",
    ),
    pytest.param(
        _feature("auth", "v2.0.0"),
        {"splent_feature_auth": ["1.0.0", "2.0.1"]},
        (),
        "is not on PyPI at v2.0.0",
        id="held at a pin PyPI lacks",
    ),
    pytest.param(
        _feature("auth", "v1.0.0", mixed=(("features", "v1.0.0"), ("x", "v1.2.0"))),
        {"splent_feature_auth": ["1.0.0", "1.2.0"]},
        ("splent_feature_auth",),
        "is pinned at v1.0.0 in features and v1.2.0 in x",
        id="pinned differently in two lists",
    ),
]


class TestWhoIsLeftOut:
    @pytest.mark.parametrize("feature, releases, targets, reason", LEFT_OUT)
    def test_the_reason_and_the_next_feature_is_still_asked(
        self, feature, releases, targets, reason
    ):
        reqs = _ask([feature, THEME], targets=targets, releases=releases)

        assert reqs.excluded == {feature.name: reason}
        assert reqs.checked == ["splent_feature_theme"]
        assert reqs.lines == [
            "splent-feature-theme==0.10.0",
            "splent_framework<2,>=1.16",
            "splent_cli==1.27.1",
        ]

    def test_pinned_differently_wins_over_its_dependencies(self):
        mixed = _feature("auth", "v1", mixed=(("features", "v1"), ("x", None)))
        reqs = _ask([mixed], inline={mixed.name: ["flask>=3"]})
        assert reqs.excluded == {
            mixed.name: "is pinned at v1 in features and editable in x"
        }
        assert "flask>=3" not in reqs.lines


class TestWhatIsAsked:
    def test_each_kind_of_feature_and_what_it_becomes(self):
        features = [
            _feature("notes"),
            _feature("auth", "v1.6.2"),
            _feature("editions", "v0.0.9"),
            THEME,
        ]
        reqs = _ask(
            features,
            targets={"splent_feature_notes", "splent_feature_auth"},
            releases={
                "splent_feature_notes": ["0.1.0"],
                "splent_feature_auth": ["1.6.2", "1.18.0"],
            },
            inline={"splent_feature_editions": ["flask>=3", "requests"]},
        )

        assert reqs.lines == [
            "splent-feature-notes",
            "splent-feature-auth>=1.6.2",
            "flask>=3",
            "requests",
            "splent-feature-theme==0.10.0",
            "splent_framework<2,>=1.16",
            "splent_cli==1.27.1",
        ]
        assert reqs.checked == [
            "splent_feature_notes",
            "splent_feature_auth",
            "splent_feature_editions",
            "splent_feature_theme",
        ]
        assert reqs.excluded == {}

    def test_an_upgrade_may_stay_at_its_pin(self):
        auth = _feature("auth", "v1.6.2")
        reqs = _ask(
            [auth], targets={auth.name}, releases={auth.name: ["1.0.0", "1.6.2"]}
        )
        assert reqs.lines[0] == "splent-feature-auth>=1.6.2"

    def test_a_pin_matches_the_version_however_it_is_spelled(self):
        auth = _feature("auth", "v1.0")
        reqs = _ask([auth], releases={auth.name: ["1.0.0"]})
        assert reqs.lines[0] == "splent-feature-auth==1.0"
        assert reqs.checked == [auth.name]

    def test_a_feature_with_its_dependencies_needs_nothing_from_pypi(self):
        notes = _feature("notes")
        reqs = _ask([notes], inline={notes.name: []})
        assert reqs.checked == [notes.name]
        assert reqs.excluded == {}

    def test_without_a_cli_version_any_cli(self):
        assert _ask([], cli=None).lines == [
            "splent_framework<2,>=1.16",
            "splent_cli",
        ]


class TestFrameworkRequirement:
    def test_from_the_dependencies(self):
        data = {"project": {"dependencies": ["flask", "Splent-Framework>=1.16"]}}
        assert up.framework_requirement(data) == "splent_framework>=1.16"

    def test_lines_it_cannot_read_are_passed_over(self):
        data = {
            "project": {
                "dependencies": [3, "not a ===requirement"],
                "optional-dependencies": {
                    "odd": "splent_framework==0.1",
                    "core": ["splent_framework==1.2.0"],
                },
            }
        }
        assert up.framework_requirement(data) == "splent_framework==1.2.0"

    def test_listed_without_a_range(self):
        data = {"project": {"dependencies": ["splent_framework"]}}
        assert up.framework_requirement(data) == "splent_framework"


class TestPyPIReleases:
    @pytest.fixture
    def answers(self, monkeypatch):
        """``answers.queue`` is what PyPI says per call, ``answers.calls``
        the keyword arguments of each call."""

        class Queue:
            queue = []
            calls = []
            slept = []

        def pypi_versions(dist, **kwargs):
            Queue.calls.append((dist, kwargs))
            answer = Queue.queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        Queue.queue, Queue.calls, Queue.slept = [], [], []
        monkeypatch.setattr(registry, "pypi_versions", pypi_versions)
        monkeypatch.setattr(up.time, "sleep", Queue.slept.append)
        return Queue

    def test_pypi_is_read_strictly(self, answers):
        answers.queue = [["1.0.0"]]
        assert up.pypi_releases("splent-feature-x") == ["1.0.0"]
        assert answers.calls == [("splent-feature-x", {"strict": True})]
        assert answers.slept == []

    def test_a_500_is_retried(self, answers):
        answers.queue = [registry.RegistryError("x", status=500), ["1.0.0"]]
        assert up.pypi_releases("d") == ["1.0.0"]
        assert answers.slept == [up.PYPI_RETRY_DELAY]

    def test_a_499_is_not_retried(self, answers):
        answers.queue = [registry.RegistryError("x", status=499)]
        with pytest.raises(up.LookupFailed):
            up.pypi_releases("d")
        assert len(answers.calls) == 1

    def test_two_failures_in_a_row_are_a_lookup_failure(self, answers):
        answers.queue = [
            registry.RegistryError("x", status=503),
            registry.RegistryError("x", status=503),
        ]
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_releases("splent-feature-x")
        assert (
            str(caught.value)
            == "PyPI could not be read for splent-feature-x (HTTP 503)"
        )
        assert caught.value.reason == "HTTP 503"
        assert len(answers.calls) == 2

    def test_a_failure_without_a_status_is_not_retried(self, answers):
        answers.queue = [registry.RegistryError("PyPI could not be read (reset)")]
        with pytest.raises(up.LookupFailed) as caught:
            up.pypi_releases("d")
        assert str(caught.value) == (
            "PyPI could not be read for d (PyPI could not be read (reset))"
        )
        assert answers.slept == []


class TestNewestFinal:
    def test_the_first_spelling_of_a_version_is_kept(self):
        assert up.newest_final(["1.0.0", "1.0", "0.9"]) == "1.0.0"

    @pytest.mark.parametrize("versions", [None, [], ["2.0rc1", "2.0.dev3", "x"]])
    def test_no_final_release_is_none(self, versions):
        assert up.newest_final(versions) is None


class TestParsePipReport:
    def test_what_installs_by_its_canonical_name(self):
        report = {
            "install": [
                {"metadata": {"name": "Flask"}},
                {"metadata": {"version": "1.0"}},
                {"download_info": {"url": "u"}},
                {
                    "metadata": {"name": "Splent.Feature_Auth", "version": "1.18.0"},
                    "download_info": {"url": "https://f/a.whl"},
                },
                {"metadata": {"name": "click", "version": "8.1.7"}},
            ]
        }
        assert up.parse_pip_report(report) == {
            "splent-feature-auth": up.Resolved(
                "Splent.Feature_Auth", "1.18.0", "https://f/a.whl"
            ),
            "click": up.Resolved("click", "8.1.7", None),
        }

    @pytest.mark.parametrize("report", [{}, {"install": None}, {"install": []}])
    def test_nothing_to_install(self, report):
        assert up.parse_pip_report(report) == {}


def _done(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(["pip"], rc, stdout, stderr)


class TestWhatPipSaid:
    def test_errors_then_output_without_notices_or_blank_lines(self):
        said = up._pip_said(
            _done(
                1,
                stdout="Collecting x   \n\n[notice] A new release of pip\n",
                stderr="ERROR: Cannot install\n    because b==2   \n"
                "   [notice] To update, run pip install -U pip\n",
            )
        )
        assert said == "ERROR: Cannot install\n    because b==2\nCollecting x"

    def test_a_notice_in_upper_case_is_not_a_notice(self):
        assert up._pip_said(_done(1, stderr="[NOTICE] kept\n")) == "[NOTICE] kept"

    @pytest.mark.parametrize("out", ["", "\n  \n[notice] only this\n"])
    def test_nothing_said_names_the_exit_code(self, out):
        assert up._pip_said(_done(2, stdout=out)) == "pip exited with code 2"


class TestPipAvailable:
    @pytest.mark.parametrize("error", [ImportError("x"), ValueError("x")])
    def test_a_python_that_cannot_look_for_pip_has_none(self, monkeypatch, error):
        def find_spec(name, *args):
            raise error

        monkeypatch.setattr(importlib.util, "find_spec", find_spec)
        assert up.pip_available() is False


class Pip:
    """Stands in for ``run``: writes ``report`` (a dict, or text as is) where
    pip was told to, or raises what ``raises`` holds."""

    def __init__(self, report=None, result=None, raises=None):
        self.report, self.result, self.raises = report, result, raises
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        assert kwargs.get("timeout") is not None
        if self.raises:
            raise self.raises
        if self.report is not None:
            path = cmd[cmd.index("--report") + 1]
            body = self.report
            with open(path, "w", encoding="utf-8") as f:
                f.write(body if isinstance(body, str) else json.dumps(body))
        result = self.result or _done()
        if kwargs.get("check") and result.returncode:
            raise AssertionError("run(check=True) would have raised")
        return result


REPORT = {"install": [{"metadata": {"name": "click", "version": "8.1.7"}}]}


class TestResolveWithPip:
    def test_a_dry_run_from_an_empty_environment(self, monkeypatch):
        pip = Pip(report=REPORT)
        monkeypatch.setattr(up, "run", pip)

        found = up.resolve_with_pip(["click>=8", "flask"])

        assert found == {"click": up.Resolved("click", "8.1.7", None)}
        [(cmd, kwargs)] = pip.calls
        report = cmd[cmd.index("--report") + 1]
        assert cmd == [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--ignore-installed",
            "--no-cache-dir",
            "--quiet",
            "--disable-pip-version-check",
            "--no-input",
            "--report",
            report,
            "click>=8",
            "flask",
        ]
        assert kwargs == {"check": False, "capture": True, "timeout": up.PIP_TIMEOUT}

    def test_the_report_is_written_to_a_folder_of_its_own_that_goes(self, monkeypatch):
        pip = Pip(report=REPORT)
        monkeypatch.setattr(up, "run", pip)
        up.resolve_with_pip(["click"])

        report = pip.calls[0][0][pip.calls[0][0].index("--report") + 1]
        folder = os.path.dirname(report)
        assert os.path.basename(report) == "report.json"
        assert os.path.basename(folder).startswith("splent-upgrade-")
        assert os.path.dirname(folder) == tempfile.gettempdir()
        assert not os.path.exists(folder)

    def test_another_python_is_asked_when_named(self, monkeypatch):
        pip = Pip(report=REPORT)
        monkeypatch.setattr(up, "run", pip)
        up.resolve_with_pip(["click"], python="/venv/bin/python")
        assert pip.calls[0][0][:3] == ["/venv/bin/python", "-m", "pip"]

    def test_no_set_carries_what_pip_said(self, monkeypatch):
        pip = Pip(result=_done(1, stderr="ERROR: ResolutionImpossible\n"))
        monkeypatch.setattr(up, "run", pip)
        with pytest.raises(up.PipFailed) as caught:
            up.resolve_with_pip(["a==1", "a==2"])
        assert caught.value.output == "ERROR: ResolutionImpossible"
        assert str(caught.value) == "ERROR: ResolutionImpossible"

    def test_pip_that_never_finishes(self, monkeypatch):
        monkeypatch.setattr(up, "run", Pip(raises=CommandTimeout("pip", 600)))
        with pytest.raises(up.PipFailed) as caught:
            up.resolve_with_pip(["a"])
        assert caught.value.output == (
            f"pip did not finish within {up.PIP_TIMEOUT} seconds."
        )

    @pytest.mark.parametrize("report", [None, "{not json"])
    def test_a_report_that_cannot_be_read(self, monkeypatch, report):
        monkeypatch.setattr(up, "run", Pip(report=report))
        with pytest.raises(up.PipFailed) as caught:
            up.resolve_with_pip(["a"])
        assert caught.value.output.startswith(
            "pip finished, and its report could not be read ("
        )
