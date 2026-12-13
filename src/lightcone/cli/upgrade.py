"""CLI rendering for `lc upgrade`, which brings a project made before ASTRA 0.1 to it.

The logic is ``engine/upgrade.py``'s; both go once no such project is left.
"""

from __future__ import annotations

import json
from pathlib import Path

import click


@click.group()
def upgrade() -> None:
    """Bring a project made before ASTRA 0.1 to it, keeping its results.

    `lc upgrade begin` converts what converts mechanically and lists the
    rest. Work through the list, validate, and commit the analysis; then
    `lc upgrade finalize` records each result the old engine made where it
    is exactly what its recipe makes now, and commits those records.
    """


@upgrade.command()
@click.option("--json", "as_json", is_flag=True, help="Emit the report as JSON on stdout.")
def begin(as_json: bool) -> None:
    """Convert the spec and project files mechanically, and list what remains.

    Commits nothing. Does nothing where astra.yaml is already ASTRA 0.1.
    """
    from lightcone.engine import upgrade as engine

    report = engine.begin(Path.cwd())
    if as_json:
        click.echo(json.dumps(report.to_json(), indent=2, ensure_ascii=False))
        return
    if report.current:
        click.echo("astra.yaml is already ASTRA 0.1: nothing to upgrade.")
        return
    click.echo(f"Upgrade begun from {report.base[:12]}.\n\nDone:")
    for line in report.done:
        click.echo(f"  - {line}")
    click.echo("\nLeft for you:")
    for item in report.remaining:
        click.echo(f"  - {item.where}: {item.what}")
    if report.diagnostics:
        click.echo("\nASTRA's validator, on the converted analysis:")
        for line in report.diagnostics:
            click.echo(f"  {line}")
    click.echo(
        "\nThen commit by path (never `git add -A`) and run `lc upgrade finalize`. "
        "Nothing is committed yet; `lc upgrade abort` forgets the upgrade."
    )


@upgrade.command()
@click.option(
    "--rebuild",
    multiple=True,
    metavar="RESULT",
    help="Leave this result, which cannot be adopted, for `lc materialize` to make. Repeatable.",
)
@click.option(
    "--rebuild-unadopted",
    is_flag=True,
    help="Leave every result that cannot be adopted for `lc materialize` to make.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit the report as JSON on stdout.")
def finalize(rebuild: tuple[str, ...], rebuild_unadopted: bool, as_json: bool) -> None:
    """Record the results made before the upgrade at the committed analysis, and commit.

    A result is adopted only where its run manifest shows the same command,
    options, input bytes and code as the analysis now gives, and its file
    holds the bytes that run made. Refuses, naming each other result and
    why, unless --rebuild or --rebuild-unadopted names it. Nothing is
    written until every one is adopted or named.
    """
    from lightcone.engine import upgrade as engine

    report = engine.finalize(Path.cwd(), rebuild=rebuild, rebuild_all=rebuild_unadopted)
    if as_json:
        click.echo(json.dumps(report.to_json(), indent=2, ensure_ascii=False))
        if not report.ok:
            raise click.exceptions.Exit(1)
        return
    if report.current:
        click.echo("No upgrade is in progress, and astra.yaml is ASTRA 0.1: nothing to do.")
        return
    if report.refused:
        click.echo("Nothing written. These results cannot be adopted:")
        for result, why in report.refused.items():
            click.echo(f"  {result}")
            for reason in why:
                click.echo(f"    - {reason}")
        click.echo(
            "\nFix the cause and commit, or accept to rebuild them: "
            "--rebuild RESULT, or --rebuild-unadopted."
        )
        raise click.exceptions.Exit(1)
    click.echo(f"Upgrade finished: {report.commit[:12] if report.commit else ''}")
    for result, manifest in report.adopted.items():
        click.echo(f"  adopted  {result}  (from {manifest})")
    for result in report.rebuild:
        click.echo(f"  rebuild  {result}")
    for result in report.unmade:
        click.echo(f"  unmade   {result}")
    if report.rebuild or report.unmade:
        click.echo("\n`lc materialize <cluster>` makes the rest.")


@upgrade.command()
def abort() -> None:
    """Forget an upgrade in progress. Files stay as they are: restore them with git."""
    from lightcone.engine import upgrade as engine

    base = engine.abort(Path.cwd())
    click.echo(
        f"Upgrade forgotten. It began at {base[:12]}; what it changed is in the working tree "
        "or in commits since, for git to keep or undo."
    )
