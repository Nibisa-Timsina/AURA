"""Typer CLI for AURA's first read-only project-analysis milestone."""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel

from . import editing, planning, settings, state, testing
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


def _state_confirmed(project_root: Path) -> state.ConfirmedState:
    included_hashes, excluded_paths = _current_fingerprint(project_root)
    return state.ConfirmedState(project_root, included_hashes, excluded_paths)


def _new_task_id() -> str:
    return secrets.token_hex(16)


def _action_hash(payload: dict) -> str:
    return state._sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _journaled_edit(
    task_id: str,
    approval: editing.EditApproval,
    confirmed: state.ConfirmedState,
    manifest: dict,
    snapshot_dir: Path,
) -> editing.EditResult:
    backup_path = settings.BACKUPS_DIR.resolve() / f"{secrets.token_hex(16)}-{Path(approval.path).name}.bak"
    target = confirmed.project_root / approval.path
    mode = stat.S_IMODE(target.stat().st_mode)
    action_hash = _action_hash({
        "action": "edit", "path": approval.path,
        "base_sha256": approval.base_sha256, "new_sha256": approval.new_sha256,
        "backup_path": str(backup_path),
    })
    journal_id = secrets.token_hex(16)
    approval_id = state.issue_approval(task_id, "edit", action_hash)
    state.consume_approval(approval_id, expected_action_hash=action_hash)
    state.start_write_journal(
        journal_id, approval_id, task_id, "edit", approval.path,
        backup_path, approval.base_sha256, approval.new_sha256, mode,
    )

    def on_journal(stage: str) -> None:
        state.set_journal_state(journal_id, stage)

    try:
        result = editing.apply_edit(
            confirmed.project_root, manifest, snapshot_dir, approval, settings.BACKUPS_DIR,
            backup_path=backup_path, on_journal=on_journal,
        )
        editing.record_undo(result, confirmed.project_root / result.path, backups_dir=settings.BACKUPS_DIR)
        state.set_journal_state(journal_id, "undo_recorded")
        state.resolve_journal(journal_id, confirmed=_state_confirmed(confirmed.project_root), backups_dir=settings.BACKUPS_DIR)
        return result
    except BaseException:
        try:
            journal = state.inspect_journal(task_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
        except state.StateError:
            journal = None
        if journal is not None and journal.journal_id == journal_id and not journal.applied:
            try:
                state.resolve_journal(journal_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
            except state.StateError:
                pass
        raise


def _journaled_undo(
    task_id: str,
    backup_path: str,
    confirmation: str,
    confirmed: state.ConfirmedState,
) -> editing.UndoResult:
    preview = editing.preview_undo(backup_path, backups_dir=settings.BACKUPS_DIR)
    backups_root = Path(settings.BACKUPS_DIR).resolve(strict=True)
    record = editing._read_undo_record(preview.backup_path, backups_root)
    project_root = confirmed.project_root.resolve(strict=True)
    if not preview.target_path.is_absolute():
        raise editing.EditingError("Undo target path is invalid.")
    target_abs = preview.target_path.resolve(strict=True)
    if not target_abs.is_relative_to(project_root):
        raise editing.EditingError("Undo target is outside the confirmed project.")
    rel = target_abs.relative_to(project_root).as_posix()
    base = record["new_sha256"]
    new = record["old_sha256"]
    if confirmed.included_hashes.get(rel) != base or not target_abs.is_file():
        raise editing.EditingError("File changed since the edit; undo refused.")
    mode = stat.S_IMODE(target_abs.stat().st_mode)
    action_hash = _action_hash({
        "action": "undo", "path": rel,
        "base_sha256": base, "new_sha256": new,
        "backup_path": str(preview.backup_path),
    })
    journal_id = secrets.token_hex(16)
    approval_id = state.issue_approval(task_id, "undo", action_hash)
    state.consume_approval(approval_id, expected_action_hash=action_hash)
    state.start_write_journal(
        journal_id, approval_id, task_id, "undo", rel,
        preview.backup_path, base, new, mode,
    )
    try:
        restored = editing.undo_edit(backup_path, confirmation, backups_dir=settings.BACKUPS_DIR)
        state.resolve_journal(journal_id, confirmed=_state_confirmed(confirmed.project_root), backups_dir=settings.BACKUPS_DIR)
        return restored
    except BaseException:
        try:
            journal = state.inspect_journal(task_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
        except state.StateError:
            journal = None
        if journal is not None and journal.journal_id == journal_id and not journal.applied:
            try:
                state.resolve_journal(journal_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
            except state.StateError:
                pass
        raise


def _file_sha256(path: Path) -> str | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _find_backup_for_base(base_sha256: str) -> Path | None:
    try:
        root = Path(settings.BACKUPS_DIR).resolve()
        if not root.is_dir():
            return None
        for path in sorted(root.glob("*.bak"), reverse=True):
            if path.is_file() and not path.is_symlink():
                try:
                    if hashlib.sha256(path.read_bytes()).hexdigest() == base_sha256:
                        return path
                except OSError:
                    continue
    except OSError:
        return None
    return None


def _settle_journal_after_failure(
    task_id: str,
    confirmed: state.ConfirmedState,
    *,
    path: str | None = None,
    base_sha256: str | None = None,
) -> state.JournalInspection | None:
    try:
        journal = state.inspect_journal(task_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
    except state.StateError:
        if path is not None and base_sha256 is not None:
            current = _file_sha256(confirmed.project_root / path)
            if current is not None and current != base_sha256:
                _mark_failed_or_paused(task_id, pause=True)
                backup = _find_backup_for_base(base_sha256) or (Path(settings.BACKUPS_DIR).resolve() / "(unknown-backup)")
                return state.JournalInspection(
                    journal_id="unknown",
                    kind="edit",
                    target_path=path,
                    backup_path=backup,
                    base_sha256=base_sha256,
                    new_sha256=current,
                    applied=True,
                    expected_target_sha256=current,
                    needs_undo_record=False,
                    leftover_temp_files=(),
                )
        _mark_failed_or_paused(task_id, pause=True)
        return None
    if journal is None:
        _mark_failed_or_paused(task_id)
        return None
    if not journal.applied:
        try:
            state.resolve_journal(journal.journal_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
        except state.StateError:
            _mark_failed_or_paused(task_id, pause=True)
            return journal
        _mark_failed_or_paused(task_id)
        return None
    _mark_failed_or_paused(task_id, pause=True)
    return journal


def _mark_failed_or_paused(task_id: str, *, pause: bool = False) -> None:
    status = "paused" if pause else "failed"
    try:
        state.set_task_status(task_id, status)
    except state.StateError:
        pass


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
    try:
        state.init_state()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        lock = state.lock_scope("edit")
        lock.__enter__()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 2: explicit edit-proposal mode"))
        task = typer.prompt("What edit would you like AURA to propose?")
        confirmed = _confirm_project_and_scan("edit-proposal inspection")
        task_id = _new_task_id()
        state.create_task(task_id, "edit", task, _state_confirmed(confirmed.project_root))
        typer.echo(f"Task ID: {task_id}")
        state.set_task_status(task_id, "running")

        snapshot_dir = None
        try:
            _verify_confirmation(confirmed)
            snap_id, snapshot_dir, manifest = create_snapshot(_confirmed_scan(confirmed), list(confirmed.included_hashes))
            _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
            approval, summary = run_edit_proposal(task, task_id, confirmed.project_root, snapshot_dir, manifest)
            typer.echo("--- Proposed diff ---")
            typer.echo(approval.diff_text, nl=not approval.diff_text.endswith("\n"))
            typer.echo("--- End diff ---")
            confirmation = typer.prompt("Apply this exact diff to the project? Type YES", default="NO")
            try:
                approved = editing.approve_edit(approval, confirmation)
            except editing.EditingError:
                state.set_task_status(task_id, "aborted")
                typer.echo("Edit cancelled. No files were changed.")
                raise typer.Exit(code=1)
            _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
            backups_before = editing.list_backups(backups_dir=settings.BACKUPS_DIR)
            try:
                result = _journaled_edit(
                    task_id, approved, _state_confirmed(confirmed.project_root), manifest, snapshot_dir,
                )
            except OSError as exc:
                journal = _settle_journal_after_failure(
                    task_id,
                    _state_confirmed(confirmed.project_root),
                    path=approved.path,
                    base_sha256=approved.base_sha256,
                )
                if journal is not None:
                    if journal.applied:
                        typer.echo(f"Write failed after the file WAS changed: {exc}")
                    else:
                        typer.echo(f"Write failed: {exc}")
                        typer.echo("Task paused for journal recovery.")
                    typer.echo(f"Backup: {journal.backup_path}")
                    raise typer.Exit(code=1) from exc
                new_backups = sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - backups_before)
                typer.echo(f"Write failed: {exc}")
                if new_backups:
                    for path in new_backups:
                        typer.echo(f"Backup was made at: {path}")
                else:
                    typer.echo("No backup was made.")
                raise typer.Exit(code=1) from exc
            try:
                state.set_task_status(task_id, "completed")
            except state.StateError as exc:
                current = _file_sha256(confirmed.project_root / approved.path)
                if current is not None and current != approved.base_sha256:
                    backup = sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - backups_before)
                    typer.echo(f"Edit stopped after the file WAS changed: {exc}")
                    if backup:
                        typer.echo(f"Backup: {backup[-1]}")
                else:
                    typer.echo(f"Edit stopped: {exc}")
                raise typer.Exit(code=1) from exc
            typer.echo(f"Applied edit to: {result.path}")
            typer.echo(f"Backup: {result.backup_path}")
            console.print(f"Files read by model tools: {len(summary['files_read'])}")
            console.print(f"Tool calls: {summary['tool_calls']}")
            console.print(f"Cumulative tokens: {summary['cumulative_total_tokens']}")
        except KeyboardInterrupt as exc:
            approved = locals().get("approved")
            if approved is not None:
                current = _file_sha256(confirmed.project_root / approved.path)
                if current is not None and current != approved.base_sha256:
                    journal = _settle_journal_after_failure(task_id, _state_confirmed(confirmed.project_root), path=approved.path, base_sha256=approved.base_sha256)
                    backup = journal.backup_path if journal is not None and journal.backup_path.name != "(unknown-backup)" else (sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - (locals().get("backups_before") or set())) or [None])[-1]
                    typer.echo("Interrupted after the file WAS changed.")
                    if backup is not None:
                        typer.echo(f"Backup: {backup}")
                    raise typer.Exit(code=1) from exc
            _mark_failed_or_paused(task_id)
            typer.echo("Edit interrupted. No files were changed.")
            raise typer.Exit(code=1) from exc
        except (ValueError, AgentError, GatewayError, editing.EditingError, state.StateError, sqlite3.Error) as exc:
            approved_path = locals().get("approved").path if "approved" in locals() else None
            approved_base = locals().get("approved").base_sha256 if "approved" in locals() else None
            journal = _settle_journal_after_failure(task_id, _state_confirmed(confirmed.project_root), path=approved_path, base_sha256=approved_base)
            if journal is not None and journal.applied:
                typer.echo(f"Edit stopped after the file WAS changed: {exc}")
                typer.echo(f"Backup: {journal.backup_path}")
            elif journal is not None:
                typer.echo(f"Edit stopped: {exc}")
                typer.echo("Task paused for journal recovery.")
                typer.echo(f"Backup: {journal.backup_path}")
            else:
                label = "State error" if isinstance(exc, (state.StateError, sqlite3.Error)) else "Edit stopped"
                typer.echo(f"{label}: {exc}")
            raise typer.Exit(code=1) from exc
        finally:
            if snapshot_dir is not None:
                shutil.rmtree(snapshot_dir, ignore_errors=True)
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        lock.__exit__(None, None, None)


@app.command()
def test() -> None:
    try:
        state.init_state()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        lock = state.lock_scope("test")
        lock.__enter__()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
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
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        lock.__exit__(None, None, None)


@app.command()
def undo(backup_path: str = typer.Argument(..., help="Backup file path inside workspace/backups/")) -> None:
    try:
        state.init_state()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        lock = state.lock_scope("undo")
        lock.__enter__()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 2: undo approved edit"))
        try:
            backups_root, resolved_backup = editing._resolve_backup_in_dir(backup_path, backups_dir=settings.BACKUPS_DIR)
        except (editing.EditingError, OSError) as exc:
            typer.echo(f"Undo refused: {exc}")
            raise typer.Exit(code=1) from exc
        task_id = state.find_task_for_backup(resolved_backup, backups_dir=settings.BACKUPS_DIR)
        if task_id is None:
            typer.echo("Undo refused: no persisted edit task was found for this backup (older backup).")
            typer.echo("Safe option: leave the project unchanged, or restore this file manually from the backup after checking its contents.")
            raise typer.Exit(code=1)
        task = state.get_task(task_id)
        typer.echo(f"Task ID: {task_id}")
        confirmed = _state_confirmed(Path(task.project_root))
        try:
            journal = state.inspect_journal(task_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
        except state.StateError as exc:
            _mark_failed_or_paused(task_id, pause=True)
            typer.echo(f"Undo refused: journal could not be inspected: {exc}")
            typer.echo("Task paused for journal recovery.")
            raise typer.Exit(code=1) from exc
        recovered = journal is not None
        if recovered:
            try:
                state.recover_journal(task_id, confirmed=confirmed, backups_dir=settings.BACKUPS_DIR)
            except (state.StateError, OSError) as exc:
                _mark_failed_or_paused(task_id, pause=True)
                typer.echo(f"Undo refused: unresolved journal could not be recovered: {exc}")
                typer.echo(f"Backup is still at: {journal.backup_path}")
                typer.echo("Task paused for journal recovery.")
                raise typer.Exit(code=1) from exc
            typer.echo("Recovered unresolved journal before undo.")
            task = state.get_task(task_id)
            confirmed = _state_confirmed(Path(task.project_root))
        try:
            refreshed = editing._read_undo_record(resolved_backup, Path(settings.BACKUPS_DIR).resolve(strict=True))
            preview = editing.UndoPreview(target_path=Path(refreshed["target_path"]), backup_path=resolved_backup)
        except (editing.EditingError, OSError) as exc:
            typer.echo(f"Undo refused{' after recovery' if recovered else ''}: {exc}")
            raise typer.Exit(code=1) from exc
        previous_status = state.get_task(task_id).status
        typer.echo(f"Will restore: {preview.target_path}")
        confirmation = typer.prompt(f"Restore backup {backup_path}? Type YES", default="NO")
        if confirmation != "YES":
            typer.echo("Undo cancelled. No files were changed.")
            raise typer.Exit(code=1)
        state.set_task_status(task_id, "running")
        pre_undo_hash = _file_sha256(preview.target_path)
        try:
            restored = _journaled_undo(task_id, backup_path, confirmation, confirmed)
        except (OSError, editing.EditingError, state.StateError) as exc:
            journal = _settle_journal_after_failure(task_id, _state_confirmed(confirmed.project_root))
            if journal is not None:
                if journal.applied:
                    if isinstance(exc, OSError):
                        typer.echo(f"Write failed after the file WAS changed: {exc}")
                    else:
                        typer.echo(f"Undo stopped after the file WAS changed: {exc}")
                    typer.echo(f"Backup is still at: {preview.backup_path}")
                else:
                    typer.echo(f"Undo refused: {exc}")
                    typer.echo("Task paused for journal recovery.")
                    typer.echo(f"Backup: {journal.backup_path}")
                raise typer.Exit(code=1) from exc
            current = _file_sha256(preview.target_path)
            if pre_undo_hash is not None and current is not None and current != pre_undo_hash:
                _mark_failed_or_paused(task_id, pause=True)
                typer.echo(f"Undo stopped after the file WAS changed: {exc}")
                typer.echo(f"Backup is still at: {preview.backup_path}")
                raise typer.Exit(code=1) from exc
            try:
                state.set_task_status(task_id, previous_status)
            except state.StateError:
                _mark_failed_or_paused(task_id, pause=True)
            typer.echo(f"Undo refused: {exc}")
            typer.echo(f"Backup is still at: {preview.backup_path}")
            raise typer.Exit(code=1) from exc
        except KeyboardInterrupt as exc:
            current = _file_sha256(preview.target_path)
            if pre_undo_hash is not None and current is not None and current != pre_undo_hash:
                _mark_failed_or_paused(task_id, pause=True)
                typer.echo("Interrupted after the file WAS changed.")
                typer.echo(f"Backup is still at: {preview.backup_path}")
            else:
                try:
                    state.set_task_status(task_id, previous_status)
                except state.StateError:
                    _mark_failed_or_paused(task_id, pause=True)
                typer.echo("Undo interrupted. No files were changed.")
            raise typer.Exit(code=1) from exc
        try:
            state.set_task_status(task_id, "completed")
        except state.StateError as exc:
            current = _file_sha256(preview.target_path)
            if pre_undo_hash is not None and current is not None and current != pre_undo_hash:
                _mark_failed_or_paused(task_id, pause=True)
                typer.echo(f"Undo stopped after the file WAS changed: {exc}")
                typer.echo(f"Backup is still at: {preview.backup_path}")
            else:
                typer.echo(f"Undo stopped: {exc}")
            raise typer.Exit(code=1) from exc
        typer.echo(f"Restored: {restored.target_path}")
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        lock.__exit__(None, None, None)

@app.command()
def resume(task_id: str = typer.Argument(..., help="Task ID to resume")) -> None:
    try:
        state.init_state()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        lock = state.lock_scope("resume")
        lock.__enter__()
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    try:
        try:
            task = state.get_task(task_id)
        except state.StateError as exc:
            typer.echo(f"Resume refused: {exc}")
            raise typer.Exit(code=1) from exc
        if task.mode != "edit" or task.status == "completed":
            typer.echo("Resume refused: only interrupted edit tasks can be resumed.")
            raise typer.Exit(code=1)

        console.print(Panel("AURA — Autonomous Unified Reasoning Assistant", subtitle="Step 3: resume interrupted edit"))
        confirmed = _confirm_project_and_scan("resume edit inspection")
        if confirmed.project_root.resolve(strict=True) != Path(task.project_root).resolve(strict=True):
            typer.echo("Resume refused: confirmed project does not match the task project.")
            raise typer.Exit(code=1)
        try:
            plan = state.resume_plan(task_id, confirmed=_state_confirmed(confirmed.project_root), backups_dir=settings.BACKUPS_DIR)
        except (state.StateError, sqlite3.Error) as exc:
            typer.echo(f"State error: {exc}")
            raise typer.Exit(code=1) from exc

        confirmation = typer.prompt("Resume this interrupted edit task? Type YES", default="NO")
        if confirmation != "YES":
            typer.echo("Resume cancelled. No files were changed.")
            raise typer.Exit(code=1)
        try:
            state.confirm_resume(task_id, confirmation)
        except (state.StateError, sqlite3.Error) as exc:
            typer.echo(f"State error: {exc}")
            raise typer.Exit(code=1) from exc

        if plan.journal is not None and plan.journal.applied:
            try:
                state.recover_journal(task_id, confirmed=_state_confirmed(confirmed.project_root), backups_dir=settings.BACKUPS_DIR)
            except (state.StateError, OSError, sqlite3.Error) as exc:
                _mark_failed_or_paused(task_id, pause=True)
                typer.echo(f"Resume failed: could not finish applied journal: {exc}")
                typer.echo(f"Backup: {plan.journal.backup_path}")
                raise typer.Exit(code=1) from exc
            typer.echo("Applied write was already present. Journal recovered; no model call was made.")
            typer.echo(f"Backup: {plan.journal.backup_path}")
            return

        task_text = typer.prompt("Retype the edit request for this resumed task")
        snapshot_dir = None
        try:
            _verify_confirmation(confirmed)
            snap_id, snapshot_dir, manifest = create_snapshot(_confirmed_scan(confirmed), list(confirmed.included_hashes))
            _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
            approval, summary = run_edit_proposal(task_text, task_id, confirmed.project_root, snapshot_dir, manifest)
            typer.echo("--- Proposed diff ---")
            typer.echo(approval.diff_text, nl=not approval.diff_text.endswith("\n"))
            typer.echo("--- End diff ---")
            confirmation = typer.prompt("Apply this exact diff to the project? Type YES", default="NO")
            try:
                approved = editing.approve_edit(approval, confirmation)
            except editing.EditingError:
                state.set_task_status(task_id, "paused")
                typer.echo("Edit cancelled. No files were changed.")
                raise typer.Exit(code=1)
            _verify_confirmation(confirmed, snapshot_dir=snapshot_dir)
            backups_before = editing.list_backups(backups_dir=settings.BACKUPS_DIR)
            try:
                result = _journaled_edit(
                    task_id, approved, _state_confirmed(confirmed.project_root), manifest, snapshot_dir,
                )
            except OSError as exc:
                journal = _settle_journal_after_failure(
                    task_id,
                    _state_confirmed(confirmed.project_root),
                    path=approved.path,
                    base_sha256=approved.base_sha256,
                )
                if journal is not None:
                    if journal.applied:
                        typer.echo(f"Write failed after the file WAS changed: {exc}")
                    else:
                        typer.echo(f"Write failed: {exc}")
                        typer.echo("Task paused for journal recovery.")
                    typer.echo(f"Backup: {journal.backup_path}")
                    raise typer.Exit(code=1) from exc
                new_backups = sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - backups_before)
                typer.echo(f"Write failed: {exc}")
                if new_backups:
                    for path in new_backups:
                        typer.echo(f"Backup was made at: {path}")
                else:
                    typer.echo("No backup was made.")
                raise typer.Exit(code=1) from exc
            try:
                state.set_task_status(task_id, "completed")
            except state.StateError as exc:
                current = _file_sha256(confirmed.project_root / approved.path)
                if current is not None and current != approved.base_sha256:
                    backup = sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - backups_before)
                    typer.echo(f"Edit stopped after the file WAS changed: {exc}")
                    if backup:
                        typer.echo(f"Backup: {backup[-1]}")
                else:
                    typer.echo(f"Edit stopped: {exc}")
                raise typer.Exit(code=1) from exc
            typer.echo(f"Applied edit to: {result.path}")
            typer.echo(f"Backup: {result.backup_path}")
            console.print(f"Files read by model tools: {len(summary['files_read'])}")
            console.print(f"Tool calls: {summary['tool_calls']}")
            console.print(f"Cumulative tokens: {summary['cumulative_total_tokens']}")
        except KeyboardInterrupt as exc:
            approved = locals().get("approved")
            if approved is not None:
                current = _file_sha256(confirmed.project_root / approved.path)
                if current is not None and current != approved.base_sha256:
                    journal = _settle_journal_after_failure(task_id, _state_confirmed(confirmed.project_root), path=approved.path, base_sha256=approved.base_sha256)
                    backup = journal.backup_path if journal is not None and journal.backup_path.name != "(unknown-backup)" else (sorted(editing.list_backups(backups_dir=settings.BACKUPS_DIR) - (locals().get("backups_before") or set())) or [None])[-1]
                    typer.echo("Interrupted after the file WAS changed.")
                    if backup is not None:
                        typer.echo(f"Backup: {backup}")
                    raise typer.Exit(code=1) from exc
            _mark_failed_or_paused(task_id, pause=True)
            typer.echo("Resume interrupted. No files were changed.")
            raise typer.Exit(code=1) from exc
        except (ValueError, AgentError, GatewayError, editing.EditingError, state.StateError, sqlite3.Error) as exc:
            approved_path = locals().get("approved").path if "approved" in locals() else None
            approved_base = locals().get("approved").base_sha256 if "approved" in locals() else None
            journal = _settle_journal_after_failure(task_id, _state_confirmed(confirmed.project_root), path=approved_path, base_sha256=approved_base)
            if journal is not None and journal.applied:
                typer.echo(f"Edit stopped after the file WAS changed: {exc}")
                typer.echo(f"Backup: {journal.backup_path}")
            elif journal is not None:
                typer.echo(f"Edit stopped: {exc}")
                typer.echo("Task paused for journal recovery.")
                typer.echo(f"Backup: {journal.backup_path}")
            else:
                label = "State error" if isinstance(exc, (state.StateError, sqlite3.Error)) else "Edit stopped"
                typer.echo(f"{label}: {exc}")
            raise typer.Exit(code=1) from exc
        finally:
            if snapshot_dir is not None:
                shutil.rmtree(snapshot_dir, ignore_errors=True)
    except (state.StateError, sqlite3.Error) as exc:
        typer.echo(f"State error: {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        lock.__exit__(None, None, None)


@app.command()
def plan(idea: str = typer.Argument(..., help="Idea to plan (no project files are read)")) -> None:
    console.print(Panel("AURA — idea planning", subtitle="Unverified AI advice; no project files, no tools"))
    try:
        cleaned = planning.screen_idea(idea)
    except planning.PlanningError as exc:
        typer.echo(f"Plan refused: {exc}")
        raise typer.Exit(code=1) from exc
    typer.echo("This will be sent to the model:")
    typer.echo("--- idea ---")
    typer.echo(planning.preview_payload(cleaned))
    typer.echo("--- end idea ---")
    confirmation = typer.prompt("Send this idea to the model? Type YES", default="NO")
    if confirmation != "YES":
        typer.echo("Plan cancelled. No model call was made.")
        raise typer.Exit(code=1)
    try:
        path, usage = planning.generate_plan(cleaned)
    except (planning.PlanningError, GatewayError) as exc:
        typer.echo(f"Plan stopped: {exc}")
        raise typer.Exit(code=1) from exc
    typer.echo(f"Plan saved to: {path}")
    typer.echo(f"Tokens: {usage.get('total_tokens', 0)}")


if __name__ == "__main__":
    app()
