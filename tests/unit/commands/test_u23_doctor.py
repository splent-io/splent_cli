"""doctor: the section table, its run mechanics, and that it never writes."""

import contextlib
import os
import sys
import threading

import click
import pytest
from click.testing import CliRunner

from splent_cli.commands import doctor as doctor_mod
from splent_cli.commands.doctor import SECTIONS, doctor
from splent_cli.utils import contract_freshness, dynamic_imports

OLD = 1_000_000.0
NEW = 2_000_000.0


# ---------------------------------------------------------------------------
# The real table, as doctor.md documents it
# ---------------------------------------------------------------------------


class TestSectionsTable:
    def test_eleven_checks_in_four_sections(self):
        assert [s for s, _ in SECTIONS] == [
            "Environment",
            "Product",
            "Services",
            "Credentials",
        ]
        names = [name for _, checks in SECTIONS for name, *_ in checks]
        assert names == [
            "check:env",
            "check:pyproject",
            "check:docker",
            "check:infra",
            "check:product",
            "check:features",
            "feature:status",
            "product:containers",
            "db:status",
            "check:forge",
            "check:pypi",
        ]

    def test_fast_skips_exactly_network_and_db_checks(self):
        skipped = {
            name
            for _, checks in SECTIONS
            for name, _cmd, requires_db, network_only in checks
            if requires_db or network_only
        }
        assert skipped == {"check:forge", "check:pypi", "db:status"}

    def test_every_entry_is_a_click_command_named_as_listed(self):
        for _, checks in SECTIONS:
            for name, cmd, _db, _net in checks:
                assert isinstance(cmd, click.Command)
                assert cmd.name == name


# ---------------------------------------------------------------------------
# Mechanics, with stub checks
# ---------------------------------------------------------------------------


def _stub(name, action):
    @click.command(name)
    def cmd():
        action()

    return cmd


def _ok():
    click.echo("stub ran")


def _exit1():
    raise SystemExit(1)


def _click_error():
    raise click.ClickException("pyproject.toml is not valid TOML")


def _abort():
    raise click.Abort()


def _blank_error():
    raise RuntimeError()


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("SPLENT_APP", "test_app")
    (tmp_path / "test_app").mkdir()
    return tmp_path


@pytest.fixture
def fake_app(monkeypatch):
    class App:
        @contextlib.contextmanager
        def app_context(self):
            yield

    monkeypatch.setattr(dynamic_imports, "get_app", lambda: App())


def _use(monkeypatch, *checks):
    monkeypatch.setattr(doctor_mod, "SECTIONS", [("Stub", list(checks))])


class TestMechanics:
    def test_all_pass_exits_zero(self, configured, monkeypatch):
        _use(
            monkeypatch,
            ("a:ok", _stub("a:ok", _ok), False, False),
            ("b:ok", _stub("b:ok", _ok), False, False),
        )
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 0, result.output
        assert "Passed: 2" in result.output
        assert "All checks passed." in result.output

    def test_failure_sets_exit_code_and_keeps_going(self, configured, monkeypatch):
        _use(
            monkeypatch,
            ("a:fail", _stub("a:fail", _exit1), False, False),
            ("b:ok", _stub("b:ok", _ok), False, False),
        )
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 1
        assert "stub ran" in result.output
        assert "Passed: 1" in result.output
        assert "Failed: 1" in result.output
        assert "Some checks failed." in result.output

    def test_fast_skips_db_and_network_checks(self, configured, monkeypatch, fake_app):
        _use(
            monkeypatch,
            ("a:ok", _stub("a:ok", _ok), False, False),
            ("db:x", _stub("db:x", _exit1), True, False),
            ("net:x", _stub("net:x", _exit1), False, True),
        )
        result = CliRunner().invoke(doctor, ["--fast"])
        assert result.exit_code == 0, result.output
        assert "Skipped: 2" in result.output
        assert "(skipped)" in result.output

    def test_db_check_runs_inside_an_app_context(
        self, configured, monkeypatch, fake_app
    ):
        _use(monkeypatch, ("db:x", _stub("db:x", _ok), True, False))
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 0, result.output
        assert "stub ran" in result.output

    def test_click_exception_is_a_plain_failure(self, configured, monkeypatch):
        _use(monkeypatch, ("a:x", _stub("a:x", _click_error), False, False))
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 1
        assert "pyproject.toml is not valid TOML" in result.output
        assert "Unexpected error" not in result.output
        assert "Failed: 1" in result.output

    def test_abort_is_named(self, configured, monkeypatch):
        _use(
            monkeypatch,
            ("a:x", _stub("a:x", _abort), False, False),
            ("b:ok", _stub("b:ok", _ok), False, False),
        )
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 1
        assert "aborted (no input)" in result.output
        assert "Unexpected error" not in result.output
        assert "stub ran" in result.output

    def test_an_exception_with_no_message_shows_its_type(self, configured, monkeypatch):
        _use(monkeypatch, ("a:x", _stub("a:x", _blank_error), False, False))
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 1
        assert "Unexpected error: RuntimeError" in result.output

    def test_precondition_warning_when_working_dir_unset(self, tmp_path, monkeypatch):
        monkeypatch.delenv("WORKING_DIR", raising=False)
        monkeypatch.delenv("SPLENT_APP", raising=False)
        monkeypatch.chdir(tmp_path)
        _use(monkeypatch, ("a:ok", _stub("a:ok", _ok), False, False))
        result = CliRunner().invoke(doctor)
        assert "Workspace not fully configured" in result.output
        assert "WORKING_DIR is not set" in result.output
        assert "SPLENT_APP is not set" in result.output
        # A warning, not a gate: the checks still ran.
        assert "stub ran" in result.output

    def test_no_precondition_warning_when_configured(self, configured, monkeypatch):
        _use(monkeypatch, ("a:ok", _stub("a:ok", _ok), False, False))
        result = CliRunner().invoke(doctor)
        assert "Workspace not fully configured" not in result.output


class TestNetworkChecksRunAhead:
    def test_a_network_check_waits_while_the_others_run(self, configured, monkeypatch):
        started = threading.Event()

        def network():
            started.set()
            click.echo("forge answered")

        def local():
            if not started.wait(5):
                raise SystemExit(1)
            click.echo("local ran")

        _use(
            monkeypatch,
            ("a:local", _stub("a:local", local), False, False),
            ("net:x", _stub("net:x", network), False, True),
        )
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 0, result.output
        out = result.output
        assert (
            out.index("a:local")
            < out.index("local ran")
            < out.index("net:x")
            < out.index("forge answered")
        )

    def test_its_failure_is_printed_and_counted_at_its_turn(
        self, configured, monkeypatch
    ):
        def network():
            click.echo("token rejected")
            raise SystemExit(1)

        _use(
            monkeypatch,
            ("a:ok", _stub("a:ok", _ok), False, False),
            ("net:x", _stub("net:x", network), False, True),
            ("net:y", _stub("net:y", _blank_error), False, True),
        )
        result = CliRunner().invoke(doctor)
        assert result.exit_code == 1
        out = result.output
        assert out.index("net:x") < out.index("token rejected") < out.index("net:y")
        assert out.index("net:y") < out.index("Unexpected error: RuntimeError")
        assert "Passed: 1" in out
        assert "Failed: 2" in out

    def test_output_is_given_back_afterwards(self, configured, monkeypatch):
        _use(monkeypatch, ("net:x", _stub("net:x", _exit1), False, True))
        stdout, stderr = sys.stdout, sys.stderr
        CliRunner().invoke(doctor)
        assert (sys.stdout, sys.stderr) == (stdout, stderr)


# ---------------------------------------------------------------------------
# doctor runs check:product, and must not prompt or write through it
# ---------------------------------------------------------------------------


def _stale_feature(root, name):
    pkg = root / "src" / "splent_io" / name
    pkg.mkdir(parents=True)
    (pkg / "routes.py").write_text("x = 1\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    os.utime(root / "pyproject.toml", (OLD, OLD))
    os.utime(pkg / "routes.py", (NEW, NEW))


def _snapshot(root):
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(dirpath, f)
            with open(p, "rb") as fh:
                out[p] = (fh.read(), os.path.getmtime(p))
    return out


class TestDoctorDoesNotWrite:
    @pytest.mark.parametrize("tty", [True, False])
    def test_stale_contracts_without_stdin(self, configured, monkeypatch, tty):
        from splent_cli.commands.check.check_product import check_product

        def no_app():
            raise RuntimeError("no app in unit tests")

        monkeypatch.setattr(dynamic_imports, "get_app", no_app)
        monkeypatch.setattr(contract_freshness, "_stdin_is_tty", lambda: tty)
        monkeypatch.delenv("SPLENT_ENV", raising=False)
        ws = configured
        _stale_feature(ws / "splent_feature_notes", "splent_feature_notes")
        _stale_feature(ws / "splent_feature_auth", "splent_feature_auth")
        (ws / "test_app" / "pyproject.toml").write_text(
            '[project]\nname = "test_app"\nversion = "1.0.0"\n\n'
            "[tool.splent]\nfeatures = ["
            '"splent-io/splent_feature_notes", '
            '"splent-io/splent_feature_auth@v1.0.0"]\n'
        )
        _use(monkeypatch, ("check:product", check_product, False, False))
        before = _snapshot(ws)

        result = CliRunner().invoke(doctor, input=None)

        assert "Update stale contracts" not in result.output
        assert "Unexpected error" not in result.output
        assert "splent feature:contract <feature> --write" in result.output
        assert _snapshot(ws) == before
