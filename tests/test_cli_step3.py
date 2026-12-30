from __future__ import annotations

import difflib
import json
import os
import secrets
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aura import agent, cli, editing, settings, state, tools
from aura.gateway import GatewayResult


class ScriptedGateway:
    def __init__(self, messages: list[dict]):
        self.messages = list(messages)
        self.calls = 0

    def complete(self, messages, tools, max_output_tokens):
        self.calls += 1
        return GatewayResult(
            message=self.messages.pop(0),
            usage={"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            model="mock-model",
        )

    def close(self):
        pass


def make_diff(old: str, new: str, rel: str = "app.py") -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
    )


def make_call(name: str, args: dict, call_id: str = "call-1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def setup(tmp_path: Path, monkeypatch, content: str = "value = 1\n"):
    project = tmp_path / "project"
    project.mkdir()
    target = project / "app.py"
    target.write_text(content, encoding="utf-8")
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(settings, "BACKUPS_DIR", backups)
    monkeypatch.setattr(cli, "authorize_project_path", lambda path: (project, True))
    return project, target, backups


def patch_gateway(monkeypatch, old: str, new: str) -> list[int]:
    calls: list[int] = []

    def fake(task, task_id, root, snap, manifest):
        gateway = ScriptedGateway([
            {"role": "assistant", "content": None, "tool_calls": [
                make_call("propose_edit", {"path": "app.py", "unified_diff": make_diff(old, new)})
            ]},
        ])
        calls.append(1)
        return agent.run_edit_proposal(task, task_id, root, snap, manifest, gateway=gateway)

    monkeypatch.setattr(cli, "run_edit_proposal", fake)
    return calls


def invoke_edit(tmp_path, monkeypatch, old: str, new: str):
    project, target, backups = setup(tmp_path, monkeypatch, old)
    calls = patch_gateway(monkeypatch, old, new)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    task_id = next(
        (line.removeprefix("Task ID: ") for line in result.output.splitlines() if line.startswith("Task ID: ")),
        None,
    )
    backup_path = next(
        (line.removeprefix("Backup: ") for line in result.output.splitlines() if line.startswith("Backup: ")),
        None,
    )
    return project, target, backups, calls, result, task_id, backup_path


def confirmed(project: Path) -> state.ConfirmedState:
    return cli._state_confirmed(project)


def last_task_id(result) -> str:
    return [line.removeprefix("Task ID: ") for line in result.output.splitlines() if line.startswith("Task ID: ")][-1]


@pytest.mark.parametrize("stage", ["planned", "backup_written", "target_replaced", "undo_recorded"])
def test_crash_at_every_edit_write_stage_recovers_without_repeating_write(tmp_path, monkeypatch, stage):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")

    orig_apply = editing.apply_edit
    orig_resolve = state.resolve_journal

    with monkeypatch.context() as crash:
        def fail_apply(*args, **kwargs):
            if stage == "planned":
                raise OSError("crash after planned")
            if stage in {"backup_written", "target_replaced"}:
                orig_on_journal = kwargs["on_journal"]
                def on_journal(step):
                    orig_on_journal(step)
                    if step == stage:
                        raise OSError(f"crash after {stage}")
                kwargs["on_journal"] = on_journal
            return orig_apply(*args, **kwargs)

        def fail_resolve(*args, **kwargs):
            if stage == "undo_recorded":
                raise OSError("crash after undo_recorded")
            return orig_resolve(*args, **kwargs)

        crash.setattr(editing, "apply_edit", fail_apply)
        crash.setattr(state, "resolve_journal", fail_resolve)
        crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1, crashed.output
    crashed_task_id = last_task_id(crashed)
    applied_stage = stage in {"target_replaced", "undo_recorded"}
    assert state.get_task(crashed_task_id).status == ("paused" if applied_stage else "failed")

    with state.lock_scope("resume"):
        journal = state.inspect_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups)
    if not applied_stage:
        assert journal is None
        assert target.read_bytes() == b"value = 1\n"
        with state.lock_scope("resume"):
            assert all(item.task_id != crashed_task_id for item in state.list_unfinished_tasks())
        return
    assert journal is not None
    assert journal.kind == "edit"
    assert journal.applied is True
    if stage == "target_replaced":
        assert journal.needs_undo_record is True
    assert journal.backup_path.is_file()

    target_bytes_before = target.read_bytes()
    backup_bytes_before = journal.backup_path.read_bytes()
    replace_calls = []
    orig_replace = os.replace

    def spy_replace(src, dst, *args, **kwargs):
        replace_calls.append((Path(src), Path(dst)))
        return orig_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as spy:
        spy.setattr(editing.os, "replace", spy_replace)
        with state.lock_scope("resume"):
            recovered = state.recover_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups)
            assert recovered.journal_id == journal.journal_id
            assert state.inspect_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups) is None
            assert state.get_task(crashed_task_id).included_hashes["app.py"] == state._sha256(target.read_bytes())
    assert not any(dst in {target, journal.backup_path} for _, dst in replace_calls)
    assert target.read_bytes() == target_bytes_before
    assert journal.backup_path.read_bytes() == backup_bytes_before
    sidecar = journal.backup_path.with_name(journal.backup_path.name + ".undo.json")
    assert sidecar.is_file() is True
    with state.lock_scope("resume"):
        assert state.get_task(crashed_task_id).status == "paused"
        assert crashed_task_id in [item.task_id for item in state.list_unfinished_tasks()]


def test_recovery_removes_only_aura_temp_files_and_updates_hash(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")

    orig_apply = editing.apply_edit
    with monkeypatch.context() as crash:
        def fail_after_replace(*args, **kwargs):
            orig_on_journal = kwargs["on_journal"]
            def on_journal(step):
                orig_on_journal(step)
                if step == "target_replaced":
                    raise OSError("crash after replace")
            kwargs["on_journal"] = on_journal
            return orig_apply(*args, **kwargs)
        crash.setattr(editing, "apply_edit", fail_after_replace)
        crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    crashed_task_id = last_task_id(crashed)
    aura_tmp = target.parent / f".aura-edit-{secrets.token_hex(16)}.tmp"
    aura_tmp.write_bytes(b"leftover\n")

    target_before = target.read_bytes()
    with state.lock_scope("resume"):
        journal = state.inspect_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups)
        assert aura_tmp.name in journal.leftover_temp_files
        state.recover_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups)
        assert state.get_task(crashed_task_id).included_hashes["app.py"] == state._sha256(target_before)
        assert state.inspect_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups) is None
    assert not aura_tmp.exists()
    assert target.is_file()
    assert target.read_bytes() == target_before


def test_recovered_edit_can_be_undone(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")

    orig_apply = editing.apply_edit
    with monkeypatch.context() as crash:
        def fail_after_replace(*args, **kwargs):
            orig_on_journal = kwargs["on_journal"]
            def on_journal(step):
                orig_on_journal(step)
                if step == "target_replaced":
                    raise OSError("crash after replace")
            kwargs["on_journal"] = on_journal
            return orig_apply(*args, **kwargs)
        crash.setattr(editing, "apply_edit", fail_after_replace)
        crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    crashed_task_id = last_task_id(crashed)

    with state.lock_scope("resume"):
        journal = state.inspect_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups)
        backup = journal.backup_path
        state.recover_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups)
    assert target.read_text(encoding="utf-8") == "value = 2\n"
    undo_result = CliRunner().invoke(cli.app, ["undo", str(backup)], input="YES\n")
    assert undo_result.exit_code == 0, undo_result.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    with state.lock_scope("resume"):
        assert state.inspect_journal(crashed_task_id, confirmed=confirmed(project), backups_dir=backups) is None
        assert state.get_task(crashed_task_id).included_hashes["app.py"] == state._sha256(b"value = 1\n")


@pytest.mark.parametrize("stage", ["planned", "target_replaced"])
def test_crash_at_every_undo_write_stage_recovers_without_repeating_write(tmp_path, monkeypatch, stage):
    project, target, backups, _, edit_result, task_id, backup_path = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert edit_result.exit_code == 0, edit_result.output
    after_edit = target.read_bytes()

    orig_undo = editing.undo_edit
    orig_resolve = state.resolve_journal
    with monkeypatch.context() as crash:
        def fail_undo(*args, **kwargs):
            if stage == "planned":
                raise OSError("crash after undo planned")
            return orig_undo(*args, **kwargs)
        def fail_resolve(*args, **kwargs):
            if stage == "target_replaced":
                raise OSError("crash after undo replace")
            return orig_resolve(*args, **kwargs)
        crash.setattr(editing, "undo_edit", fail_undo)
        crash.setattr(state, "resolve_journal", fail_resolve)
        crashed = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert crashed.exit_code == 1
    with state.lock_scope("resume"):
        journal = state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups)
    if stage == "planned":
        assert journal is None
        assert state.get_task(task_id).status == "completed"
        assert target.read_bytes() == after_edit
        return
    assert journal is not None
    assert journal.kind == "undo"
    assert journal.applied is True
    assert state.get_task(task_id).status == "paused"
    assert target.read_bytes() == b"value = 1\n"

    replace_calls = []
    orig_replace = os.replace
    def spy_replace(src, dst, *args, **kwargs):
        replace_calls.append((Path(src), Path(dst)))
        return orig_replace(src, dst, *args, **kwargs)

    expected_hash = state._sha256(target.read_bytes())
    with monkeypatch.context() as spy:
        spy.setattr(editing.os, "replace", spy_replace)
        with state.lock_scope("resume"):
            state.recover_journal(task_id, confirmed=confirmed(project), backups_dir=backups)
            assert state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups) is None
            assert state.get_task(task_id).included_hashes["app.py"] == expected_hash
    assert replace_calls == []
    assert target.read_bytes() == (b"value = 1\n" if stage == "target_replaced" else after_edit)


def test_two_edits_in_a_row_journal_and_resolve_independently(tmp_path, monkeypatch):
    project, target, backups, _, first, first_task, first_backup = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert first.exit_code == 0, first.output
    patch_gateway(monkeypatch, "value = 2\n", "value = 3\n")
    second = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert second.exit_code == 0, second.output
    second_task = last_task_id(second)
    second_backup = [line.removeprefix("Backup: ") for line in second.output.splitlines() if line.startswith("Backup: ")][-1]
    assert first_task != second_task
    assert target.read_text(encoding="utf-8") == "value = 3\n"
    assert state.get_task(second_task).included_hashes["app.py"] == state._sha256(b"value = 3\n")
    with state.lock_scope("resume"):
        assert state.inspect_journal(first_task, confirmed=confirmed(project), backups_dir=backups) is None
        assert state.inspect_journal(second_task, confirmed=confirmed(project), backups_dir=backups) is None
        assert state.find_task_for_backup(Path(first_backup), backups_dir=backups) == first_task
        assert state.find_task_for_backup(Path(second_backup), backups_dir=backups) == second_task
        assert state.list_unfinished_tasks() == []


def test_edit_then_undo_restores_and_resolves_both_journals(tmp_path, monkeypatch):
    project, target, backups, _, edit_result, task_id, backup_path = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert edit_result.exit_code == 0, edit_result.output
    undo_result = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert undo_result.exit_code == 0, undo_result.output
    assert f"Task ID: {task_id}" in undo_result.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert state.get_task(task_id).status == "completed"
    assert state.get_task(task_id).included_hashes["app.py"] == state._sha256(b"value = 1\n")
    with state.lock_scope("resume"):
        assert state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups) is None
        assert state.list_unfinished_tasks() == []


def test_undo_stops_for_older_backup_with_no_task_and_proposes_safe_option(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    _, snapshot_dir, manifest = tools.create_snapshot(tools.scan_project(project), ["app.py"])
    try:
        approval = editing.prepare_edit(
            project, manifest, snapshot_dir,
            editing.EditProposal("app.py", make_diff("value = 1\n", "value = 2\n")),
        )
        approved = editing.approve_edit(approval, "YES")
        result = editing.apply_edit(project, manifest, snapshot_dir, approved, backups)
        editing.record_undo(result, project / result.path, backups_dir=backups)
    finally:
        import shutil
        shutil.rmtree(snapshot_dir, ignore_errors=True)
    state.init_state()
    with state.lock_scope("undo"):
        assert state.find_task_for_backup(result.backup_path, backups_dir=backups) is None

    undo_result = CliRunner().invoke(cli.app, ["undo", str(result.backup_path)], input="YES\n")
    assert undo_result.exit_code == 1
    assert "no persisted edit task" in undo_result.output
    assert "Safe option:" in undo_result.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_state_save_failure_stops_before_any_write(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    calls = patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    with monkeypatch.context() as fail:
        def fail_journal(*args, **kwargs):
            raise state.StateError("state save failed")
        fail.setattr(state, "start_write_journal", fail_journal)
        result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert "state save failed" in result.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert list(backups.iterdir()) == []
    assert len(calls) == 1


def test_unfinished_tasks_exclude_completed_failed_and_aborted(tmp_path, monkeypatch):
    project, _, _ = setup(tmp_path, monkeypatch)
    state.init_state()
    ids = [secrets.token_hex(16) for _ in range(6)]
    with state.lock_scope("resume"):
        for task_id in ids:
            state.create_task(task_id, "edit", "check app.py", confirmed(project))
        state.set_task_status(ids[1], "running")
        state.set_task_status(ids[2], "paused")
        state.set_task_status(ids[3], "completed")
        state.set_task_status(ids[4], "failed")
        state.set_task_status(ids[5], "aborted")
        unfinished = [item.task_id for item in state.list_unfinished_tasks()]
    assert set(unfinished) == set(ids[:3])


def test_edit_and_undo_hold_state_lock(tmp_path, monkeypatch):
    project, target, backups, _, edit_result, task_id, backup_path = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert edit_result.exit_code == 0, edit_result.output
    state.init_state()
    with state.lock_scope("edit"):
        result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
        assert result.exit_code == 1
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "State error:" in result.output
        assert "Traceback" not in result.output
        assert target.read_text(encoding="utf-8") == "value = 2\n"
    with state.lock_scope("undo"):
        undo_result = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
        assert undo_result.exit_code == 1
        assert undo_result.exception is None or isinstance(undo_result.exception, SystemExit)
        assert "State error:" in undo_result.output
        assert "Traceback" not in undo_result.output
        assert target.read_text(encoding="utf-8") == "value = 2\n"
    assert state.get_task(task_id).status == "completed"


def test_failure_after_target_replaced_reports_file_changed_and_backup(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    def fail_resolve(*args, **kwargs):
        raise state.StateError("boom after replace")
    monkeypatch.setattr(state, "resolve_journal", fail_resolve)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert "file WAS changed" in result.output
    backup = next(Path(backups).glob("*.bak"))
    assert str(backup) in result.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_unresolved_journal_leaves_task_paused_not_failed(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit
    def fail_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise OSError("crash after replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)
    monkeypatch.setattr(editing, "apply_edit", fail_after_replace)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    task_id = last_task_id(result)
    assert state.get_task(task_id).status == "paused"
    with state.lock_scope("resume"):
        assert state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups) is not None


def test_undo_recovers_unresolved_edit_journal_first(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit
    def fail_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise OSError("crash after replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)
    monkeypatch.setattr(editing, "apply_edit", fail_after_replace)
    crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    task_id = last_task_id(crashed)
    with state.lock_scope("resume"):
        journal = state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups)
        assert journal is not None and journal.needs_undo_record
        backup = str(journal.backup_path)

    orig_start = state.start_write_journal
    started = []
    def guarded_start(*a, **k):
        with state._db() as conn:
            unresolved = conn.execute("SELECT COUNT(*) FROM write_journal WHERE state != 'resolved'").fetchone()[0]
        started.append(unresolved)
        return orig_start(*a, **k)
    monkeypatch.setattr(state, "start_write_journal", guarded_start)

    result = CliRunner().invoke(cli.app, ["undo", backup], input="YES\n")
    assert result.exit_code == 0, result.output
    assert "Recovered unresolved journal before undo." in result.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert started and all(count == 0 for count in started)
    with state.lock_scope("resume"):
        assert state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups) is None
    assert state.get_task(task_id).status == "completed"


def test_cancelled_or_refused_undo_leaves_task_status_unchanged(tmp_path, monkeypatch):
    project, target, backups, _, edit_result, task_id, backup_path = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert edit_result.exit_code == 0, edit_result.output
    assert state.get_task(task_id).status == "completed"

    cancelled = CliRunner().invoke(cli.app, ["undo", backup_path], input="NO\n")
    assert cancelled.exit_code == 1
    assert "cancelled" in cancelled.output.lower()
    assert state.get_task(task_id).status == "completed"
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    target.write_text("value = 999\n", encoding="utf-8")
    refused = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert refused.exit_code == 1
    assert state.get_task(task_id).status == "completed"
    assert target.read_text(encoding="utf-8") == "value = 999\n"


def test_state_error_including_busy_lock_gives_clear_message_no_traceback(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch)
    state.init_state()
    with state.lock_scope("edit"):
        result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "State error:" in result.output
    assert "Traceback" not in result.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"


def test_edit_reports_changed_by_file_hash_when_db_fails_after_apply(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    real_set = state.set_task_status

    def fail_completed(task_id, status, **kwargs):
        if status == "completed":
            raise state.StateError("db locked")
        return real_set(task_id, status, **kwargs)

    monkeypatch.setattr(state, "set_task_status", fail_completed)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "file WAS changed" in result.output
    backup = next(Path(backups).glob("*.bak"))
    assert str(backup) in result.output
    assert "Traceback" not in result.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_edit_failure_reports_changed_by_file_hash_when_journal_inspection_fails(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit

    def fail_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise OSError("crash after replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(editing, "apply_edit", fail_after_replace)
    monkeypatch.setattr(state, "inspect_journal", lambda *a, **k: (_ for _ in ()).throw(state.StateError("db locked")))
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "file WAS changed" in result.output
    backup = next(Path(backups).glob("*.bak"))
    assert str(backup) in result.output
    assert "Traceback" not in result.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_undo_failure_reports_changed_by_file_hash_when_db_fails(tmp_path, monkeypatch):
    project, target, backups, _, edit_result, task_id, backup_path = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert edit_result.exit_code == 0, edit_result.output
    real_set = state.set_task_status

    def fail_completed(tid, status, **kwargs):
        if tid == task_id and status == "completed":
            raise state.StateError("db locked")
        return real_set(tid, status, **kwargs)

    monkeypatch.setattr(state, "set_task_status", fail_completed)
    result = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "file WAS changed" in result.output
    assert backup_path in result.output
    assert "Traceback" not in result.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"


def test_undo_journal_inspection_failure_leaves_task_paused(tmp_path, monkeypatch):
    project, target, backups, _, edit_result, task_id, backup_path = invoke_edit(
        tmp_path, monkeypatch, "value = 1\n", "value = 2\n"
    )
    assert edit_result.exit_code == 0, edit_result.output
    monkeypatch.setattr(state, "inspect_journal", lambda *a, **k: (_ for _ in ()).throw(state.StateError("db locked")))
    result = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "paused" in result.output.lower()
    assert "db locked" in result.output
    assert "Traceback" not in result.output
    assert state.get_task(task_id).status == "paused"
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_undo_unresolved_journal_stays_paused_when_recovery_fails(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit

    def fail_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise OSError("crash after replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(editing, "apply_edit", fail_after_replace)
    crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    task_id = last_task_id(crashed)
    with state.lock_scope("resume"):
        journal = state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups)
        backup = str(journal.backup_path)
    assert state.get_task(task_id).status == "paused"

    monkeypatch.setattr(state, "recover_journal", lambda *a, **k: (_ for _ in ()).throw(state.StateError("db locked")))
    result = CliRunner().invoke(cli.app, ["undo", backup], input="YES\n")
    assert result.exit_code == 1
    assert "Undo refused" in result.output
    assert "Traceback" not in result.output
    assert state.get_task(task_id).status == "paused"
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_sqlite_lock_becomes_state_error(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch)
    state.init_state()
    # simulate sqlite3.OperationalError from locked db surfacing as sqlite error
    def boom(*a, **k):
        import sqlite3
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(state, "_db", boom)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "State error:" in result.output
    assert "Traceback" not in result.output


def test_ctrl_c_after_edit_write_reports_file_changed(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit

    def interrupt_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise KeyboardInterrupt()
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(editing, "apply_edit", interrupt_after_replace)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "file WAS changed" in result.output
    backup = next(Path(backups).glob("*.bak"))
    assert str(backup) in result.output
    assert "Traceback" not in result.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_edit_saves_model_usage_totals_to_state(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    state_dir = tmp_path / "state"
    db_path = state_dir / "aura.sqlite3"
    lock_path = state_dir / ".lock"
    monkeypatch.setattr(settings, "STATE_DIR", state_dir)
    monkeypatch.setattr(settings, "STATE_DB_PATH", db_path)
    monkeypatch.setattr(settings, "STATE_LOCK_PATH", lock_path)

    usage_totals = [1000, 1000, 1000, 1000, 1000, 1000, 2039]
    messages = [
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c1")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c2")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c3")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c4")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c5")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c6")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": make_diff("value = 1\n", "value = 2\n")}, "c7")]},
    ]

    class UsageGateway:
        def __init__(self):
            self.i = 0
        def complete(self, messages, tools, max_output_tokens):
            msg = messages
            m = messages_list[self.i]
            total = usage_totals[self.i]
            self.i += 1
            return GatewayResult(message=m, usage={"prompt_tokens": total - 1, "completion_tokens": 1, "total_tokens": total}, model="mock-model")
        def close(self):
            pass

    messages_list = messages
    monkeypatch.setattr(cli, "run_edit_proposal", lambda task, task_id, root, snap, manifest: agent.run_edit_proposal(task, task_id, root, snap, manifest, gateway=UsageGateway()))

    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 0, result.output
    assert "Cumulative tokens: 8039" in result.output
    assert "Tool calls: 7" in result.output

    task_id = last_task_id(result)
    row = state.get_task(task_id)
    assert row.tokens_used == 8039
    assert row.tool_calls_used == 7


def test_resume_anything_but_yes_makes_no_model_call_and_no_write(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit
    def fail_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise OSError("crash after replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)
    monkeypatch.setattr(editing, "apply_edit", fail_after_replace)
    crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    task_id = last_task_id(crashed)

    calls = []
    monkeypatch.setattr(cli, "run_edit_proposal", lambda *a, **k: calls.append(1))
    result = CliRunner().invoke(cli.app, ["resume", task_id], input=f"{project}\nYES\nNO\n")
    assert result.exit_code == 1
    assert "cancelled" in result.output.lower()
    assert calls == []
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_resume_not_applied_calls_model_and_increases_totals(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    usage_totals = [1000, 2039]
    messages = [
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c1")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": make_diff("value = 1\n", "value = 2\n")}, "c2")]},
    ]
    class G:
        i = 0
        def complete(self, messages, tools, max_output_tokens):
            m = messages_list[self.i]; t = usage_totals[self.i]; self.i += 1
            return GatewayResult(message=m, usage={"prompt_tokens": t-1, "completion_tokens": 1, "total_tokens": t}, model="mock")
        def close(self): pass
    messages_list = messages
    monkeypatch.setattr(cli, "run_edit_proposal", lambda task, tid, root, snap, manifest: agent.run_edit_proposal(task, tid, root, snap, manifest, gateway=G()))

    orig_apply = editing.apply_edit
    def fail_before_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "backup_written":
                raise OSError("crash before replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)
    monkeypatch.setattr(editing, "apply_edit", fail_before_replace)
    crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    monkeypatch.setattr(editing, "apply_edit", orig_apply)
    task_id = last_task_id(crashed)
    before = state.get_task(task_id)
    assert before.tokens_used == 3039
    assert before.tool_calls_used == 2
    assert target.read_text(encoding="utf-8") == "value = 1\n"

    usage_totals2 = [500, 500]
    messages2 = [
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "r1")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": make_diff("value = 1\n", "value = 2\n")}, "r2")]},
    ]
    class G2:
        i = 0
        def complete(self, messages, tools, max_output_tokens):
            m = messages_list2[self.i]; t = usage_totals2[self.i]; self.i += 1
            return GatewayResult(message=m, usage={"prompt_tokens": t-1, "completion_tokens": 1, "total_tokens": t}, model="mock")
        def close(self): pass
    messages_list2 = messages2
    monkeypatch.setattr(cli, "run_edit_proposal", lambda task, tid, root, snap, manifest: agent.run_edit_proposal(task, tid, root, snap, manifest, gateway=G2()))

    resumed = CliRunner().invoke(cli.app, ["resume", task_id], input=f"{project}\nYES\nYES\nbump again\nYES\n")
    assert resumed.exit_code == 0, resumed.output
    after = state.get_task(task_id)
    assert after.tokens_used == 4039
    assert after.tool_calls_used == 4
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_resume_already_applied_write_finishes_journal_no_model_no_second_write(tmp_path, monkeypatch):
    project, target, backups = setup(tmp_path, monkeypatch, "value = 1\n")
    patch_gateway(monkeypatch, "value = 1\n", "value = 2\n")
    orig_apply = editing.apply_edit
    def fail_after_replace(*args, **kwargs):
        orig = kwargs["on_journal"]
        def on_journal(stage):
            orig(stage)
            if stage == "target_replaced":
                raise OSError("crash after replace")
        kwargs["on_journal"] = on_journal
        return orig_apply(*args, **kwargs)
    monkeypatch.setattr(editing, "apply_edit", fail_after_replace)
    crashed = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert crashed.exit_code == 1
    task_id = last_task_id(crashed)
    before = target.read_bytes()

    calls = []
    monkeypatch.setattr(cli, "run_edit_proposal", lambda *a, **k: calls.append(1))
    resumed = CliRunner().invoke(cli.app, ["resume", task_id], input=f"{project}\nYES\nYES\n")
    assert resumed.exit_code == 0, resumed.output
    assert "no model call" in resumed.output.lower()
    assert calls == []
    assert target.read_bytes() == before
    with state.lock_scope("resume"):
        assert state.inspect_journal(task_id, confirmed=confirmed(project), backups_dir=backups) is None
