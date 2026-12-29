"""Reading and writing a pyproject.toml.

Every command reads through here, so a product that follows a release of its
line has its features, its model and its runtime wherever they are looked for,
and what a command changes is written back as the product's choice. See
``splent_framework.utils.product_line``. Any other pyproject.toml, a feature's
included, is read and written as it is.
"""

import os
import tomllib

import click
from splent_framework.utils import product_line


def load(handle) -> dict:
    """The pyproject.toml open in *handle*, in binary mode."""
    return _expanded(tomllib.load(handle), os.path.dirname(handle.name))


def loads(text: str, folder: str | os.PathLike) -> dict:
    """The pyproject.toml *text*, of the project in *folder*."""
    return _expanded(tomllib.loads(text), os.fspath(folder))


def _expanded(data: dict, folder: str) -> dict:
    try:
        return product_line.expand(data, folder)
    except product_line.LineError as e:
        raise click.ClickException(str(e)) from e


def as_written(data: dict, text: str, folder: str | os.PathLike) -> dict:
    """*data*, read here and then changed, as the file whose text is *text*
    should say it."""
    try:
        return product_line.collapse(data, tomllib.loads(text), os.fspath(folder))
    except product_line.LineError as e:
        raise click.ClickException(str(e)) from e
