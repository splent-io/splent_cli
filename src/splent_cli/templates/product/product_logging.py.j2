"""
Custom logging configuration for this SPLENT product.

This function allows the product to override the default logging setup
provided by the framework. It will be called automatically by the
LoggingManager during application initialization if present.
"""

import logging
import os
from logging.handlers import WatchedFileHandler

from flask.logging import default_handler


def configure_logging(app):
    """
    Configure the logging behavior for this product.

    This function is detected and invoked by the SPLENT LoggingManager.
    You can modify log levels, handlers, and formats as needed.

    It may run more than once in one process (the tests, CLI commands and
    the dev reloader build the app again, and app.logger is shared by all of
    them), so it never adds a handler that is already there.
    """
    logger = app.logger

    # Set the global log level
    logger.setLevel(logging.DEBUG)

    # Define the log format
    formatter = logging.Formatter("[%(levelname)s] %(message)s")

    # Console handler (stderr). Flask's own default handler would print every
    # line a second time next to it.
    logger.removeHandler(default_handler)
    if not any(type(h) is logging.StreamHandler for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    # Optional log file, only when LOG_FILE is configured. In production
    # several gunicorn workers write it at once, so it is never rotated from
    # here: a rotating handler in each worker would rotate the file behind the
    # others' backs and lose lines. WatchedFileHandler reopens the file after
    # an external tool (logrotate) has rotated it.
    log_file = app.config.get("LOG_FILE")
    if log_file:
        log_path = os.path.abspath(os.fspath(log_file))
        if not any(
            isinstance(h, logging.FileHandler) and h.baseFilename == log_path
            for h in logger.handlers
        ):
            file_handler = WatchedFileHandler(log_path)
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
