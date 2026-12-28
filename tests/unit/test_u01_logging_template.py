"""The product logging.py a product is scaffolded with.

app.logger is shared by every app with the same import name, and the tests,
the CLI and the dev reloader build the app more than once in one process.
configure_logging used to add a fresh StreamHandler on every call, so each
line was printed once per create_app, next to Flask's own default handler.

In production several gunicorn workers run the same code. A rotating file
handler in each of them rotates one app.log behind the others' backs and
loses lines, so the template logs to stderr and, only when LOG_FILE is set,
to a WatchedFileHandler that leaves rotation to logrotate.
"""

import logging
import sys
import types
import uuid
from logging.handlers import RotatingFileHandler, WatchedFileHandler

import pytest
from flask import Flask
from flask.logging import default_handler

from splent_cli.utils.template_drift import product_ctx, render_template


@pytest.fixture
def product_logging():
    source = render_template("product/product_logging.py.j2", product_ctx("probe_app"))
    module = types.ModuleType("probe_app_logging")
    exec(compile(source, "logging.py", "exec"), module.__dict__)
    return module


@pytest.fixture
def app():
    # A fresh logger name per test: app.logger is process global.
    flask_app = Flask(f"probe_{uuid.uuid4().hex}")
    yield flask_app
    for handler in list(flask_app.logger.handlers):
        flask_app.logger.removeHandler(handler)
        handler.close()


def _console(logger):
    return [h for h in logger.handlers if type(h) is logging.StreamHandler]


class TestConfigureLoggingIsIdempotent:
    def test_two_calls_leave_one_console_handler(self, product_logging, app):
        product_logging.configure_logging(app)
        product_logging.configure_logging(app)

        assert len(_console(app.logger)) == 1

    def test_flask_default_handler_is_removed(self, product_logging, app):
        app.logger.addHandler(default_handler)

        product_logging.configure_logging(app)

        assert default_handler not in app.logger.handlers
        assert len(_console(app.logger)) == 1

    def test_a_line_is_written_once(self, product_logging, app, capsys):
        product_logging.configure_logging(app)
        product_logging.configure_logging(app)
        # Handlers bound to the stream they were created with; point the one
        # left at the captured stderr.
        for handler in _console(app.logger):
            handler.setStream(sys.stderr)

        app.logger.warning("hello once")

        assert capsys.readouterr().err.count("hello once") == 1


class TestHowMuchIsLogged:
    @pytest.mark.parametrize(
        "debug, level", [(True, logging.DEBUG), (False, logging.INFO)]
    )
    def test_debug_lines_are_for_development(self, product_logging, app, debug, level):
        app.debug = debug
        product_logging.configure_logging(app)
        assert app.logger.level == level


class TestNoRotationAcrossWorkers:
    def test_no_file_handler_by_default(self, product_logging, app):
        product_logging.configure_logging(app)

        assert not [
            h for h in app.logger.handlers if isinstance(h, logging.FileHandler)
        ]

    def test_log_file_uses_a_watched_handler_once(self, product_logging, app, tmp_path):
        app.config["LOG_FILE"] = str(tmp_path / "app.log")

        product_logging.configure_logging(app)
        product_logging.configure_logging(app)

        files = [h for h in app.logger.handlers if isinstance(h, logging.FileHandler)]
        assert len(files) == 1
        assert isinstance(files[0], WatchedFileHandler)
        assert not isinstance(files[0], RotatingFileHandler)
        assert files[0].baseFilename == str(tmp_path / "app.log")
