# splent_cli/utils/decorators.py


def requires_app(command):
    command.requires_app = True
    return command


def reaches_product_services(command):
    """Mark a command that talks to the product's services by host name (its
    database) without building the app, so the CLI's container joins the
    product's network first, as building the app does."""
    command.reaches_product_services = True
    return command


def requires_db(command):
    """Mark a command as needing both Flask app context and an active DB connection.

    The CLI runner will perform a connectivity check before executing the command
    and show a clean error if the database is unreachable.
    """
    command.requires_app = True
    command.requires_db = True
    return command


def boots_the_app(command):
    """Mark a command whose body builds the product's app (product:routes,
    product:config, product:signals, product:console).

    It is built where requires_app builds it: in the product's web container
    for another product than the selection (SPLENT_APP=<name>), or when the
    features need packages the CLI's image lacks, and here otherwise. They
    used to build it here whatever the product, and failed on the first
    package of the product's image ("needs qrcode"). Unless SPLENT_ENV says
    otherwise the app is the development one, as these commands always
    built it.
    """
    command.requires_app = True
    command.boot_env = "dev"
    return command
