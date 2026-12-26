"""Typer CLI for AURA's first read-only project-analysis milestone."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.panel import Panel

import shutil

from . import settings
from .agent import AgentError, run_analysis
from .gateway import GatewayError
from .tools import authorize_project_path, create_snapshot, format_candidate_list, scan_project

app = typer.Typer(help="AURA — a small, safety-first AI assistant", no_args_is_help=False)
console = Console()


@app.callback(invoke_without_command=True)
def main() -> None:
    console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 1: read-only Python project analysis"))
    task = typer.prompt("What would you like AURA to analyze?")
    path_text = typer.prompt("Project directory path")

    try:
        project_root, inside_approved_root = authorize_project_path(path_text)
    except (OSError, ValueError) as exc:
        console.print(f"[red]Invalid project directory:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if not inside_approved_root:
        console.print(f"[yellow]This directory is not inside a root configured in aura/settings.py:[/yellow]\n{project_root}")
        confirmation = typer.prompt("Authorize read-only inspection of this exact directory? Type YES to continue", default="NO")
        if confirmation != "YES":
            console.print("Directory not authorized. No files were inspected.")
            raise typer.Exit(code=1)

    scan = scan_project(project_root)
    console.print(Panel(format_candidate_list(scan), title="Python-screened file list"))
    if not scan.included:
        console.print("No eligible text files were found. No model request was made.")
        raise typer.Exit(code=1)

    confirmation = typer.prompt("Confirm this exact included/excluded file list? Type YES", default="NO")
    if confirmation != "YES":
        console.print("File list not confirmed. No project content was sent to the model.")
        raise typer.Exit(code=1)

    snapshot_dir = None
    try:
        task_id, snapshot_dir, manifest = create_snapshot(scan, [item.relative_path for item in scan.included])
        report_path, summary = run_analysis(task, task_id, snapshot_dir, manifest)
    except (ValueError, AgentError, GatewayError) as exc:
        console.print(f"[red]Task stopped:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        # Do not keep copies of project files after the task.
        if snapshot_dir is not None:
            shutil.rmtree(snapshot_dir, ignore_errors=True)

    console.print(f"Report: {report_path}")
    console.print(f"Files read by model tools: {len(summary['files_read'])}")
    console.print(f"Tool calls: {summary['tool_calls']}")
    console.print(f"Cumulative tokens: {summary['cumulative_total_tokens']}")
    if summary["verification_passed"]:
        console.print("[green]Verified: report structure and citations passed automated checks.[/green]")
        console.print("[yellow]This does not verify that findings are factually correct.[/yellow]")
    else:
        console.print("[red]Not verified:[/red]")
        for error in summary["verification_errors"]:
            console.print(f" - {error}", markup=False)
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
