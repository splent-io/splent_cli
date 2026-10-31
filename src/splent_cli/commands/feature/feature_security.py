"""
feature:security, the SQL and XSS sinks of one feature or of every one.

The scan is splent_cli.services.security_scan, the one product:validate
runs in its Security phase and feature:release runs before it changes
anything.
"""

from pathlib import Path

import click

from splent_cli.services import context, security_scan
from splent_cli.utils.feature_resolution import resolve_feature_ref
from splent_cli.utils.feature_utils import editable_feature_dirs


def _targets(workspace: Path, identifiers) -> list[tuple[str, Path]]:
    """``(name, root)`` of each feature to scan: the ones named, else every
    editable feature at the workspace root."""
    if not identifiers:
        return [
            (leaf, Path(path)) for _, leaf, path in editable_feature_dirs(workspace)
        ]
    targets = []
    for identifier in identifiers:
        found = resolve_feature_ref(identifier, workspace)
        if found is None:
            click.secho(
                f"  Feature '{identifier}' not found at the workspace root or "
                "in .splent_cache.",
                fg="red",
            )
            raise SystemExit(1)
        root, _, name = found
        targets.append((root.name if "@" in root.name else name, root))
    return targets


@click.command(
    "feature:security",
    short_help="Find the SQL and XSS sinks the toolchain refuses in features.",
)
@click.argument("feature_identifiers", nargs=-1)
def feature_security(feature_identifiers):
    """
    Scan features for SQL injection and XSS sinks no runtime can catch.

    \b
    Python
      sql-from-string       SQL of text(), execute(), exec_driver_sql(),
                            literal_column(), or a string given to filter(),
                            where(), order_by() or having(), built from a
                            variable string (an f-string, %, + or format())
      markup-from-string    Markup() of a string built that way from values
                            that are not escaped
      template-from-string  render_template_string() of a template that is
                            not a literal
    Templates (.html, .j2, .xml, .svg under templates/)
      autoescape-off        {% autoescape false %}
      inline-handler        an on...= attribute
      inline-script         a <script> with code, no src and no nonce
      javascript-url        href, src, action or formaction with javascript:

    \b
    A reviewed exception says so on its line.
      # splent: allow <rule>            in Python
      {# splent: allow <rule> #}        in a template

    \b
    FEATURE_IDENTIFIERS are short names (notes), package names
    (splent_feature_notes), either under a namespace (splent-io/notes),
    or snapshots (notes@v1.2.0). Without any, every editable feature at
    the workspace root is scanned. Tests are not scanned. Exits 1 when
    there is a finding.

    \b
    Examples:
      splent feature:security notes
      splent feature:security auth profile
      splent feature:security
    """
    workspace = Path(context.workspace())
    targets = _targets(workspace, feature_identifiers)

    click.echo()
    click.echo(click.style("  Security scan (SQL and XSS sinks)", bold=True))
    click.echo()

    total = 0
    flagged = 0
    for name, root in targets:
        findings = security_scan.scan_feature(root)
        if not findings:
            continue
        flagged += 1
        total += len(findings)
        click.echo(click.style(f"  {name}", bold=True))
        security_scan.echo_findings(findings)
        click.echo()

    scanned = f"{len(targets)} feature" + ("" if len(targets) == 1 else "s")
    if total:
        click.secho(
            f"  ❌ {total} finding(s) in {flagged} of {scanned}.", fg="red", bold=True
        )
        click.echo(f"  {security_scan.ALLOW_HINT}")
        click.echo()
        raise SystemExit(1)
    click.secho(f"  ✅ No findings in {scanned}.", fg="green", bold=True)
    click.echo()


cli_command = feature_security
