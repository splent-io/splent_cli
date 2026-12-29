"""A feature is named for what it does, never for the product that uses it.

auth_acmehub, signup_acmehub, profile_planner... each holds what one product
wanted from a base feature: a slot, a setting, its own markup, its texts.
No other product can choose it, and while it exists the base never grows the
extension point every product needed. What a product alone wants belongs in
the product (its templates, seeders and configuration); what several want
belongs in the base, as a slot, a registry or a setting.
"""

from pathlib import Path

from splent_cli.utils.template_drift import not_a_product_reason
from splent_cli.utils.refs import short_name

# Words a product's name carries that say nothing about which product it is.
GENERIC_WORDS = {"app", "splent", "product", "site", "web"}


def product_brands(workspace: str | Path) -> dict[str, str]:
    """``{brand: product}`` for the products at the workspace root.

    The brand is the product's name without its generic words: acmehub for
    acmehub_splent, acme for acme_app, wiki for wiki_app.
    """
    brands: dict[str, str] = {}
    root = Path(workspace)
    if not root.is_dir():
        return brands
    for entry in root.iterdir():
        if not entry.is_dir() or entry.name.startswith((".", "splent_")):
            continue
        if not_a_product_reason(entry) is not None:
            continue
        words = [w for w in entry.name.split("_") if w and w not in GENERIC_WORDS]
        if words:
            brands[words[0]] = entry.name
    return brands


def product_suffix(feature_name: str, workspace: str | Path) -> str | None:
    """The product a feature's name ends with (``auth_acmehub``: acmehub_splent),
    or None. A name that is the brand alone (``marketplace``) is a domain."""
    short = short_name(feature_name)
    head, sep, last = short.rpartition("_")
    if not sep or not head:
        return None
    return product_brands(workspace).get(last)


def product_suffix_message(feature_name: str, product: str) -> str:
    short = short_name(feature_name)
    return (
        f"{short} is named after the product {product}. A feature is named for "
        "what it does, so another product can choose it. What only this "
        "product wants goes in the product (templates, seeders, "
        "[tool.splent.config]); what several want goes in the base feature, "
        "as a slot, a registry or a setting."
    )
