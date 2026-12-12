"""Shared terminal options for a local run, a preview or a queued job."""

from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from blackreach.run_requirements import RunRequirements


def requirement_options(command):
    """Attach the same acceptance criteria to every command starting a new run."""
    for option in reversed(
        (
            click.option(
                "--min-files",
                "minimum_files",
                type=click.IntRange(min=1),
                help="Require at least this many distinct verified files.",
            ),
            click.option(
                "--expect-type",
                "expected_type",
                metavar="TYPE",
                help="Require this file format, for example pdf, epub, image, text or zip.",
            ),
            click.option(
                "--sha256", metavar="HEX", help="Require one file with this exact SHA-256 digest."
            ),
            click.option(
                "--min-sources",
                "minimum_sources",
                type=click.IntRange(min=1),
                help="Require this many distinct observed sources cited in the answer.",
            ),
            click.option(
                "--require-answer",
                is_flag=True,
                help="Require a written answer even if the requested files are ready.",
            ),
        )
    ):
        command = option(command)
    return command


def options_to_requirements(
    *,
    minimum_files=None,
    minimum_sources=None,
    expected_type=None,
    sha256=None,
    require_answer=False,
) -> "RunRequirements | None":
    """Return None when no overrides are present. Validation raises ValueError."""
    from blackreach.run_requirements import RunRequirements

    requirements = RunRequirements(
        minimum_files=minimum_files,
        minimum_sources=minimum_sources,
        expected_type=expected_type,
        sha256=sha256,
        require_answer=require_answer,
    )
    return requirements if requirements.to_dict() else None


def render_plan(preview: dict, console=None) -> None:
    """Render the same completion checks locally and in the interactive terminal."""
    from rich.console import Console
    from rich.table import Table
    from rich.text import Text

    console = console or Console()
    values = preview["completion_plan"]
    minimum = values["minimum_files"]
    kind = values["expected_type"]
    files = "No files required"
    if minimum:
        plural = "file" if minimum == 1 else "files"
        kind_label = f"{kind.upper()} " if kind else ""
        files = f"At least {minimum:,} distinct {kind_label}{plural}"
    citations = values["minimum_sources"]
    if citations:
        noun = "source" if citations == 1 else "sources"
        answer = f"Written answer citing at least {citations:,} observed {noun}"
    else:
        answer = (
            "Written answer required" if values["require_answer"] else "No written answer required"
        )
    if values["file_count_uncertain"]:
        finish = (
            "The count is unclear. Automatic completion is off. Set --min-files for a known count."
        )
    elif values["auto_complete_at"]:
        finish = "The run can finish automatically once the verified file count is met."
    else:
        finish = "The agent must report completion."
    table = Table.grid(padding=(0, 2), expand=True)
    table.add_column(style="cyan", no_wrap=True)
    table.add_column(ratio=1)
    table.add_row("Goal", Text(preview["goal"]))
    table.add_row("Files", Text(files))
    if values["sha256"]:
        table.add_row("SHA-256", Text(values["sha256"]))
    table.add_row("Answer", Text(answer))
    table.add_row("Finish", Text(finish))
    console.print("Completion checks", style="bold")
    console.print(table)
    console.print("Offline preview. No browser or model was started.", style="dim")


@click.command("plan")
@click.argument("goal")
@requirement_options
@click.option(
    "--json", "json_output", is_flag=True, help="Print machine-readable completion criteria."
)
def plan_command(goal: str, json_output: bool, **options):
    """Preview what a successful run must deliver, without opening a browser or calling a model."""
    import json

    from blackreach.run_requirements import plan

    try:
        preview = plan(goal, requirements=options_to_requirements(**options))
    except ValueError as exc:
        if not json_output:
            raise click.ClickException(str(exc)) from None
        click.echo(
            json.dumps(
                {
                    "success": False,
                    "started": False,
                    "stop_reason": "invalid_request",
                    "error": str(exc),
                }
            )
        )
        raise click.exceptions.Exit(1) from None
    if json_output:
        click.echo(json.dumps(preview, ensure_ascii=False))
    else:
        render_plan(preview)
