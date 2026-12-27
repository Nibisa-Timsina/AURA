"""Typer CLI for AURA's first read-only project-analysis milestone."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel

from . import editing, settings, testing
from .agent import AgentError, run_analysis, run_edit_proposal
from .gateway import GatewayError
from .tools import FileCandidate, ScanResult, authorize_project_path, create_snapshot, format_candidate_list, scan_project

app = typer.Typer(help="AURA — a small, safety-first AI assistant", no_args_is_help=False)
console = Console()


@dataclass(frozen=True)
class ConfirmedProject:
    project_root: Path
    included_hashes: dict[str, str]
    excluded_paths: tuple[str, ...]


def _current_fingerprint(project_root: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    scan = scan_project(project_root)
    return (
        {item.relative_path: item.sha256 for item in scan.included},
        tuple(sorted(item.relative_path for item in scan.excluded)),
    )


def _verify_confirmation(confirmed: ConfirmedProject, snapshot_dir: Path | None = None) -> None:
    included_hashes, excluded_paths = _current_fingerprint(confirmed.project_root)
    if included_hashes != confirmed.included_hashes or excluded_paths != confirmed.excluded_paths:
        raise ValueError("Confirmed file list or file contents changed; re-confirmation required.")
    if snapshot_dir is None:
        return
    snapshot_hashes = {
        path.relative_to(snapshot_dir).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(snapshot_dir.rglob("*"))
        if path.is_file() and path.name != "manifest.json"
    }
    if snapshot_hashes != confirmed.included_hashes:
        raise ValueError("Snapshot files do not match the hashes captured at confirmation.")
    manifest = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest_hashes = {rel: info["sha256"] for rel, info in manifest["files"].items()}
    if manifest_hashes != confirmed.included_hashes:
        raise ValueError("Snapshot manifest does not match the hashes captured at confirmation.")


def _confirmed_scan(confirmed: ConfirmedProject) -> ScanResult:
    return ScanResult(
        confirmed.project_root,
        [
            FileCandidate(relative, 0, True, "eligible text file", digest)
            for relative, digest in sorted(confirmed.included_hashes.items())
        ],
        [],
    )


def _confirm_project_and_scan(action_label: str) -> ConfirmedProject:
    path_text = typer.prompt("Project directory path")
    try:
        project_root, inside_approved_root = authorize_project_path(path_text)
    except (OSError, ValueError) as exc:
        console.print(f"[red]Invalid project directory:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if not inside_approved_root:
        console.print(f"[yellow]This directory is not inside a root configured in aura/settings.py:[/yellow]\n{project_root}")
        confirmation = typer.prompt(f"Authorize {action_label} of this exact directory? Type YES to continue", default="NO")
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

    return ConfirmedProject(
        project_root,
        {item.relative_path: item.sha256 for item in scan.included},
        tuple(sorted(item.relative_path for item in scan.excluded)),
    )


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is not None:
        return
    console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 1: read-only Python project analysis"))
    task = typer.prompt("What would you like AURA to analyze?")
    confirmed = _confirm_project_and_scan("read-only inspection")

    snapshot_dir = None
    try:
        _verify_confirmation(confirmed)
        task_id, snapshot_dir, manifest = create_snapshot(_confirmed_scan(confirmed), list(confirmed.included_hashes))
        _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
        report_path, summary = run_analysis(task, task_id, snapshot_dir, manifest)
    except (ValueError, AgentError, GatewayError) as exc:
        console.print(f"[red]Task stopped:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        # Do not keep copies of project files after the task.
        if snapshot_dir is not None:
            shutil.rmtree(snapshot_dir, ignore_errors=True)

    typer.echo(f"Report: {report_path}")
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


@app.command()
def edit() -> None:
    console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 2: explicit edit-proposal mode"))
    task = typer.prompt("What edit would you like AURA to propose?")
    confirmed = _confirm_project_and_scan("edit-proposal inspection")

    snapshot_dir = None
    try:
        _verify_confirmation(confirmed)
        task_id, snapshot_dir, manifest = create_snapshot(_confirmed_scan(confirmed), list(confirmed.included_hashes))
        _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
        approval, summary = run_edit_proposal(task, task_id, confirmed.project_root, snapshot_dir, manifest)
        typer.echo("--- Proposed diff ---")
        typer.echo(approval.diff_text, nl=not approval.diff_text.endswith("\n"))
        typer.echo("--- End diff ---")
        confirmation = typer.prompt("Apply this exact diff to the project? Type YES", default="NO")
        try:
            approved = editing.approve_edit(approval, confirmation)
        except editing.EditingError:
            typer.echo("Edit cancelled. No files were changed.")
            raise typer.Exit(code=1)
        _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
        backups_before = editing.list_backups(backups_dir=settings.BACKUPS_DIR)
        try:
            result = editing.apply_edit(confirmed.project_root, manifest, snapshot_dir, approved, settings.BACKUPS_DIR)
        except OSError as exc:
            new_backups = sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - backups_before)
            typer.echo(f"Write failed: {exc}")
            if new_backups:
                for path in new_backups:
                    typer.echo(f"Backup was made at: {path}")
            else:
                typer.echo("No backup was made.")
            raise typer.Exit(code=1) from exc
        try:
            editing.record_undo(result, confirmed.project_root / result.path, backups_dir=settings.BACKUPS_DIR)
        except (editing.EditingError, OSError) as exc:
            typer.echo(f"Warning: could not save undo record: {exc}")
        typer.echo(f"Applied edit to: {result.path}")
        typer.echo(f"Backup: {result.backup_path}")
        console.print(f"Files read by model tools: {len(summary['files_read'])}")
        console.print(f"Tool calls: {summary['tool_calls']}")
        console.print(f"Cumulative tokens: {summary['cumulative_total_tokens']}")
    except (ValueError, AgentError, GatewayError, editing.EditingError) as exc:
        typer.echo(f"Edit stopped: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        if snapshot_dir is not None:
            shutil.rmtree(snapshot_dir, ignore_errors=True)


@app.command()
def test() -> None:
    console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 2: sandboxed pytest run"))
    confirmed = _confirm_project_and_scan("sandboxed pytest inspection")

    confirmation = typer.prompt("Run fixed python3 -m pytest in sandbox on these confirmed files? Type YES", default="NO")
    if confirmation != "YES":
        typer.echo("Test run cancelled. pytest was not executed.")
        raise typer.Exit(code=1)
    try:
        _verify_confirmation(confirmed)
    except ValueError as exc:
        typer.echo(f"Test stopped: {exc}")
        raise typer.Exit(code=1) from exc

    result = testing.run_pytest(
        confirmed.project_root,
        list(confirmed.included_hashes),
        confirmation,
        expected_hashes=confirmed.included_hashes,
    )
    typer.echo(f"Status: {result.status.value}")
    typer.echo(f"Counts: passed={result.passed} failed={result.failed} skipped={result.skipped} errors={result.errors}")
    typer.echo(f"Reason: {result.reason}")
    if result.output:
        typer.echo("--- Test output ---")
        typer.echo(result.output, nl=not result.output.endswith("\n"))
        typer.echo("--- End output ---")
    if result.status != testing.TestRunStatus.PASSED:
        raise typer.Exit(code=1)


@app.command()
def undo(backup_path: str = typer.Argument(..., help="Backup file path inside workspace/backups/")) -> None:
    console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 2: undo approved edit"))
    try:
        preview = editing.preview_undo(backup_path, backups_dir=settings.BACKUPS_DIR)
    except (editing.EditingError, OSError) as exc:
        typer.echo(f"Undo refused: {exc}")
        raise typer.Exit(code=1) from exc
    typer.echo(f"Will restore: {preview.target_path}")
    confirmation = typer.prompt(f"Restore backup {backup_path}? Type YES", default="NO")
    if confirmation != "YES":
        typer.echo("Undo cancelled. No files were changed.")
        raise typer.Exit(code=1)
    try:
        restored = editing.undo_edit(backup_path, confirmation, backups_dir=settings.BACKUPS_DIR)
    except OSError as exc:
        typer.echo(f"Write failed: {exc}")
        typer.echo(f"Backup is still at: {preview.backup_path}")
        raise typer.Exit(code=1) from exc
    except editing.EditingError as exc:
        typer.echo(f"Undo refused: {exc}")
        raise typer.Exit(code=1) from exc
    typer.echo(f"Restored: {restored.target_path}")


if __name__ == "__main__":
    app()
