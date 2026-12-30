from __future__ import annotations

import difflib
import json
import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from aura import agent, cli, editing, settings, testing
from aura.gateway import GatewayResult
from aura.tools import create_snapshot, scan_project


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


class ScriptedGateway:
    def __init__(self, messages: list[dict], usage_total: int = 10):
        self.messages = list(messages)
        self.usage_total = usage_total
        self.seen_tools: list[list[str]] = []
        self.seen_messages: list[list[dict]] = []
        self.closed = False

    def complete(self, messages, tools, max_output_tokens):
        self.seen_messages.append(list(messages))
        self.seen_tools.append([tool["function"]["name"] for tool in tools])
        message = self.messages.pop(0)
        return GatewayResult(
            message=message,
            usage={
                "prompt_tokens": self.usage_total // 2,
                "completion_tokens": self.usage_total - self.usage_total // 2,
                "total_tokens": self.usage_total,
            },
            model="mock-model",
        )

    def close(self):
        self.closed = True


def setup_project(tmp_path: Path, monkeypatch, content: str = "items = [1]\nvalue = 1\n", filename: str = "app.py"):
    project = tmp_path / "project"
    project.mkdir()
    target = project / filename
    target.write_text(content, encoding="utf-8")
    backups = tmp_path / "backups"
    backups.mkdir()
    snapshots = tmp_path / "snapshots"
    logs = tmp_path / "logs"
    reports = tmp_path / "reports"
    monkeypatch.setattr(settings, "BACKUPS_DIR", backups)
    monkeypatch.setattr(settings, "SNAPSHOTS_DIR", snapshots)
    monkeypatch.setattr(settings, "TASK_LOGS_DIR", logs)
    monkeypatch.setattr(settings, "REPORTS_DIR", reports)
    monkeypatch.setattr(cli, "authorize_project_path", lambda path: (project, True))
    return project, target, backups


def test_default_cli_stays_read_only_and_exposes_only_read_tool(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "VALUE = 1\n")
    original = target.read_text(encoding="utf-8")
    report_body = (
        "## Executive Summary\nAll good.\n\n"
        "## Project Structure\nContains app.py.\n\n"
        "## Technologies and Dependencies\nPython.\n\n"
        "## Findings\nNo issues found.\n\n"
        "## Recommendations\nNone.\n"
    )
    gateway = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]})]},
        {"role": "assistant", "content": report_body},
    ])
    orig_run_analysis = agent.run_analysis
    monkeypatch.setattr(
        cli,
        "run_analysis",
        lambda task, task_id, snapshot_dir, manifest: orig_run_analysis(task, task_id, snapshot_dir, manifest, gateway=gateway),
    )

    result = CliRunner().invoke(cli.app, input=f"analyze\n{project}\nYES\n")
    assert result.exit_code == 0, result.output
    assert gateway.seen_tools == [["read_snapshot_files"], ["read_snapshot_files"]]
    assert target.read_text(encoding="utf-8") == original
    assert list(backups.iterdir()) == []


def test_model_cannot_switch_to_edit_mode_or_use_forbidden_tools(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "VALUE = 1\n")
    scan = scan_project(project)
    task_id, snapshot_dir, manifest = create_snapshot(scan, ["app.py"])
    try:
        # In default read-only analysis, propose_edit is refused.
        read_gw = ScriptedGateway([
            {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": "--- a/app.py\n+++ b/app.py\n"})]},
            {"role": "assistant", "content": "Cannot comply"},
        ])
        with pytest.raises(agent.AgentError):
            agent.run_analysis("analyze", task_id, snapshot_dir, manifest, gateway=read_gw)
        assert read_gw.seen_tools[0] == ["read_snapshot_files"]
        assert "Tool is not allowlisted." in read_gw.seen_messages[1][-1]["content"]

        # In edit mode, only read_snapshot_files and propose_edit exist; forbidden tools are refused.
        edit_gw = ScriptedGateway([
            {"role": "assistant", "content": None, "tool_calls": [make_call("write_file", {"path": "app.py"}, "c1")]},
            {"role": "assistant", "content": None, "tool_calls": [make_call("approve_edit", {"ok": True}, "c2")]},
            {"role": "assistant", "content": None, "tool_calls": [make_call("run_pytest", {"args": []}, "c3")]},
            {"role": "assistant", "content": "YES"},
        ])
        with pytest.raises(agent.AgentError, match="did not propose an edit"):
            agent.run_edit_proposal("edit", task_id, project, snapshot_dir, manifest, gateway=edit_gw)
        assert all(tools == ["read_snapshot_files", "propose_edit"] for tools in edit_gw.seen_tools)
        for idx in (1, 2, 3):
            assert "Tool is not allowlisted." in edit_gw.seen_messages[idx][-1]["content"]
        assert target.read_text(encoding="utf-8") == "VALUE = 1\n"
        assert list(backups.iterdir()) == []
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)


def test_edit_mode_refuses_unconfirmed_file(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "VALUE = 1\n")
    other = project / "other.py"
    other.write_text("OTHER = 1\n", encoding="utf-8")
    scan = scan_project(project)
    task_id, snapshot_dir, manifest = create_snapshot(scan, ["app.py"])
    try:
        diff = make_diff("OTHER = 1\n", "OTHER = 2\n", "other.py")
        gw = ScriptedGateway([
            {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "other.py", "unified_diff": diff})]},
            {"role": "assistant", "content": "YES"},
        ])
        with pytest.raises(agent.AgentError, match="did not propose an edit"):
            agent.run_edit_proposal("edit other", task_id, project, snapshot_dir, manifest, gateway=gw)
        assert "not a confirmed snapshot file" in gw.seen_messages[1][-1]["content"]
        assert other.read_text(encoding="utf-8") == "OTHER = 1\n"
        assert list(backups.iterdir()) == []
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)


@pytest.mark.parametrize("reply", ["NO", "yes", " YES ", ""])
def test_edit_cli_cancels_on_non_exact_yes(tmp_path, monkeypatch, reply):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    original = target.read_text(encoding="utf-8")
    diff = make_diff(original, "value = 2\n")
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )

    result = CliRunner().invoke(cli.app, ["edit"], input=f"change value\n{project}\nYES\n{reply}\n")
    assert result.exit_code == 1
    assert "Edit cancelled" in result.output
    assert target.read_text(encoding="utf-8") == original
    assert list(backups.iterdir()) == []


def test_edit_cli_shows_exact_diff_applies_on_yes_and_prints_backup(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "items = [1]\n")
    original = target.read_text(encoding="utf-8")
    new_text = "items = [1]\nprint(items[i], '[bold]', ':smile:')\n"
    diff = make_diff(original, new_text)
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "r1")]},
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff}, "p1")]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )

    result = CliRunner().invoke(cli.app, ["edit"], input=f"add print\n{project}\nYES\nYES\n")
    assert result.exit_code == 0, result.output
    assert "+print(items[i], '[bold]', ':smile:')" in result.output
    assert "\\[bold]" not in result.output
    assert target.read_text(encoding="utf-8") == new_text
    backup_lines = [line for line in result.output.splitlines() if line.startswith("Backup: ")]
    assert len(backup_lines) == 1
    backup_path = Path(backup_lines[0].removeprefix("Backup: "))
    assert backup_path.parent == backups.resolve()
    assert backup_path.read_text(encoding="utf-8") == original
    assert backup_path.with_name(backup_path.name + ".undo.json").is_file()


def test_edit_cli_fails_closed_when_undo_record_fails(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    diff = make_diff("value = 1\n", "value = 2\n")
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )

    def fail_record(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(editing, "record_undo", fail_record)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert target.read_text(encoding="utf-8") == "value = 2\n"
    assert "Write failed after the file WAS changed: disk full" in result.output
    assert "Backup: " in result.output
    assert len(list(backups.glob("*.bak"))) == 1


@pytest.mark.parametrize("reply", ["NO", "yes", " YES ", ""])
def test_test_cli_requires_exact_yes_before_running(tmp_path, monkeypatch, reply):
    project, target, backups = setup_project(tmp_path, monkeypatch, "def test_ok(): assert True\n")

    def must_not_run(*args, **kwargs):
        raise AssertionError("run_pytest must not run without typed YES")

    monkeypatch.setattr(testing, "run_pytest", must_not_run)
    result = CliRunner().invoke(cli.app, ["test"], input=f"{project}\nYES\n{reply}\n")
    assert result.exit_code == 1
    assert "Test run cancelled" in result.output


@pytest.mark.parametrize(
    ("status", "exit_code", "expected_cli_exit"),
    [
        (testing.TestRunStatus.PASSED, 0, 0),
        (testing.TestRunStatus.FAILED, 1, 1),
        (testing.TestRunStatus.TIMED_OUT, -1, 1),
        (testing.TestRunStatus.COULD_NOT_RUN, 137, 1),
    ],
)
def test_test_cli_prints_distinct_statuses_and_exact_output(tmp_path, monkeypatch, status, exit_code, expected_cli_exit):
    project, target, backups = setup_project(tmp_path, monkeypatch, "def test_ok(): assert True\n")
    raw_output = "items[i] [bold] :smile: \x1b[32mgreen\x1b[0m\n"

    def fake_run_pytest(root, files, confirmation, *, expected_hashes=None):
        assert confirmation == "YES"
        assert expected_hashes == {"app.py": scan_project(root).included[0].sha256}
        return testing.TestRunResult(
            status=status,
            exit_code=exit_code,
            output=testing._safe_output(raw_output),
            redacted=False,
            timed_out=status == testing.TestRunStatus.TIMED_OUT,
            output_capped=False,
            passed=1 if status == testing.TestRunStatus.PASSED else 0,
            failed=1 if status == testing.TestRunStatus.FAILED else 0,
            skipped=0,
            errors=0,
            reason=f"status is {status.value}",
            unit_name="unit.scope",
        )

    monkeypatch.setattr(testing, "run_pytest", fake_run_pytest)
    result = CliRunner().invoke(cli.app, ["test"], input=f"{project}\nYES\nYES\n")
    assert result.exit_code == expected_cli_exit
    assert f"Status: {status.value}" in result.output
    assert "items[i] [bold] :smile: green" in result.output
    assert "\\[bold]" not in result.output
    assert "\x1b" not in result.output


def test_undo_cli_requires_yes_restores_unchanged_and_refuses_changed(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    os.chmod(target, 0o640)
    diff = make_diff("value = 1\n", "value = 2\n")
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )

    edit_res = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert edit_res.exit_code == 0, edit_res.output
    backup_path = [line.removeprefix("Backup: ") for line in edit_res.output.splitlines() if line.startswith("Backup: ")][0]

    # Non-YES cancels undo.
    cancel_res = CliRunner().invoke(cli.app, ["undo", backup_path], input="yes\n")
    assert cancel_res.exit_code == 1
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    # Exact YES restores original file and mode.
    undo_res = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert undo_res.exit_code == 0, undo_res.output
    assert target.read_text(encoding="utf-8") == "value = 1\n"
    assert (target.stat().st_mode & 0o777) == 0o640

    # Refuses if file changed since edit (including already reverted).
    refused_res = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert refused_res.exit_code == 1
    assert "File changed since the edit" in refused_res.output


def test_undo_cli_shows_target_before_yes(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    diff = make_diff("value = 1\n", "value = 2\n")
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )
    edit_res = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert edit_res.exit_code == 0, edit_res.output
    backup_path = [line.removeprefix("Backup: ") for line in edit_res.output.splitlines() if line.startswith("Backup: ")][0]

    result = CliRunner().invoke(cli.app, ["undo", backup_path], input="NO\n")
    assert result.exit_code == 1
    assert f"Will restore: {target.resolve()}" in result.output
    assert result.output.index("Will restore:") < result.output.index("Type YES")
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_edit_cli_reports_write_oserror_with_and_without_backup(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    diff = make_diff("value = 1\n", "value = 2\n")
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(
            task,
            task_id,
            root,
            snap,
            manifest,
            gateway=ScriptedGateway([
                {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
            ]),
        ),
    )

    def fail_with_backup(*args, **kwargs):
        backup = backups / "abc123-app.py.bak"
        backup.write_text("value = 1\n", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(editing, "apply_edit", fail_with_backup)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert "Write failed: disk full" in result.output
    assert f"Backup was made at: {backups / 'abc123-app.py.bak'}" in result.output
    assert "Traceback" not in result.output

    backups.joinpath("abc123-app.py.bak").unlink()

    def fail_without_backup(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(editing, "apply_edit", fail_without_backup)
    result = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert result.exit_code == 1
    assert "Write failed: permission denied" in result.output
    assert "No backup was made." in result.output
    assert "Traceback" not in result.output


def test_undo_cli_reports_write_oserror_with_backup_location(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    diff = make_diff("value = 1\n", "value = 2\n")
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )
    edit_res = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert edit_res.exit_code == 0, edit_res.output
    backup_path = [line.removeprefix("Backup: ") for line in edit_res.output.splitlines() if line.startswith("Backup: ")][0]

    def fail_undo(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(editing, "undo_edit", fail_undo)
    result = CliRunner().invoke(cli.app, ["undo", backup_path], input="YES\n")
    assert result.exit_code == 1
    assert "Undo refused: permission denied" in result.output
    assert f"Backup is still at: {backup_path}" in result.output
    assert "Traceback" not in result.output


def test_undo_refuses_outside_backups_dir_symlink_and_hash_mismatch(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    diff = make_diff("value = 1\n", "value = 2\n")
    gw = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gw),
    )

    edit_res = CliRunner().invoke(cli.app, ["edit"], input=f"bump\n{project}\nYES\nYES\n")
    assert edit_res.exit_code == 0, edit_res.output
    backup_path = Path([line.removeprefix("Backup: ") for line in edit_res.output.splitlines() if line.startswith("Backup: ")][0])
    sidecar = backup_path.with_name(backup_path.name + ".undo.json")

    # Outside BACKUPS_DIR.
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_backup = outside_dir / backup_path.name
    shutil.copy2(backup_path, outside_backup)
    shutil.copy2(sidecar, outside_backup.with_name(outside_backup.name + ".undo.json"))
    out_res = CliRunner().invoke(cli.app, ["undo", str(outside_backup)], input="YES\n")
    assert out_res.exit_code == 1
    assert "BACKUPS_DIR" in out_res.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    # Symlink inside BACKUPS_DIR.
    symlink_backup = backups / "link.bak"
    symlink_backup.symlink_to(backup_path)
    sym_res = CliRunner().invoke(cli.app, ["undo", str(symlink_backup)], input="YES\n")
    assert sym_res.exit_code == 1
    assert "Symlink" in sym_res.output
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    # Tampered backup bytes fail hash check.
    backup_path.write_text("value = 999\n", encoding="utf-8")
    hash_res = CliRunner().invoke(cli.app, ["undo", str(backup_path)], input="YES\n")
    assert hash_res.exit_code == 1
    assert "hash" in hash_res.output.lower()
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_edit_mode_enforces_step_time_and_token_limits(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    scan = scan_project(project)
    task_id, snapshot_dir, manifest = create_snapshot(scan, ["app.py"])
    try:
        # Step limit.
        monkeypatch.setattr(settings, "MAX_TOOL_CALLS", 1)
        step_gw = ScriptedGateway([
            {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c1")]},
            {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c2")]},
        ])
        with pytest.raises(agent.AgentError, match="tool-call task limit"):
            agent.run_edit_proposal("edit", task_id, project, snapshot_dir, manifest, gateway=step_gw)

        # Token limit.
        monkeypatch.setattr(settings, "MAX_TOOL_CALLS", 20)
        monkeypatch.setattr(settings, "MAX_TASK_TOKENS", 1000)
        token_gw = ScriptedGateway([
            {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["app.py"]}, "c1")]},
        ], usage_total=1001)
        with pytest.raises(agent.AgentError, match="token task budget"):
            agent.run_edit_proposal("edit", task_id, project, snapshot_dir, manifest, gateway=token_gw)

        # Time limit.
        monkeypatch.setattr(settings, "MAX_TASK_TOKENS", 200_000)
        monkeypatch.setattr(settings, "MAX_TASK_SECONDS", -1)
        time_gw = ScriptedGateway([])
        with pytest.raises(agent.AgentError, match="time limit"):
            agent.run_edit_proposal("edit", task_id, project, snapshot_dir, manifest, gateway=time_gw)
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)


def test_gitignore_includes_workspace_backups():
    gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "workspace/backups/" in gitignore


BASELINE_TEST = "def test_ok():\n    assert True\n"


def _mutate_confirmation(project: Path, target: Path, mutation: str) -> None:
    if mutation == "added":
        (project / "new.py").write_text("ADDED = 1\n", encoding="utf-8")
    elif mutation == "removed":
        target.unlink()
    elif mutation == "changed":
        target.write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")


@pytest.mark.parametrize("mutation", ["added", "removed", "changed", "unchanged"])
@pytest.mark.parametrize("command", ["analyze", "edit", "test"])
def test_reconfirmation_after_file_list_yes(tmp_path, monkeypatch, command, mutation):
    project, target, backups = setup_project(tmp_path, monkeypatch, BASELINE_TEST, filename="test_app.py")
    baseline = target.read_text(encoding="utf-8")
    original_confirm = cli._confirm_project_and_scan

    def confirm_then_mutate(label):
        confirmed = original_confirm(label)
        _mutate_confirmation(project, target, mutation)
        return confirmed

    monkeypatch.setattr(cli, "_confirm_project_and_scan", confirm_then_mutate)

    def must_not_call(*args, **kwargs):
        raise AssertionError("model or pytest must not run after confirmation mismatch")

    report_body = (
        "## Executive Summary\nAll good.\n\n"
        "## Project Structure\nContains test_app.py.\n\n"
        "## Technologies and Dependencies\nPython.\n\n"
        "## Findings\nNo issues found.\n\n"
        "## Recommendations\nNone.\n"
    )
    diff = make_diff(baseline, baseline + "VALUE = 2\n", "test_app.py")

    if command == "analyze":
        if mutation == "unchanged":
            gateway = ScriptedGateway([
                {"role": "assistant", "content": None, "tool_calls": [make_call("read_snapshot_files", {"paths": ["test_app.py"]})]},
                {"role": "assistant", "content": report_body},
            ])
            orig_run = agent.run_analysis
            monkeypatch.setattr(
                cli,
                "run_analysis",
                lambda task, task_id, snapshot_dir, manifest: orig_run(task, task_id, snapshot_dir, manifest, gateway=gateway),
            )
        else:
            monkeypatch.setattr(cli, "run_analysis", must_not_call)
        result = CliRunner().invoke(cli.app, input=f"analyze\n{project}\nYES\n")
    elif command == "edit":
        if mutation == "unchanged":
            gateway = ScriptedGateway([
                {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "test_app.py", "unified_diff": diff})]},
            ])
            orig_edit = agent.run_edit_proposal
            monkeypatch.setattr(
                cli,
                "run_edit_proposal",
                lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gateway),
            )
        else:
            monkeypatch.setattr(cli, "run_edit_proposal", must_not_call)
        result = CliRunner().invoke(cli.app, ["edit"], input=f"add value\n{project}\nYES\nYES\n")
    else:
        if mutation != "unchanged":
            monkeypatch.setattr(cli.testing, "run_pytest", must_not_call)
        result = CliRunner().invoke(cli.app, ["test"], input=f"{project}\nYES\nYES\n")

    if mutation == "unchanged":
        assert result.exit_code == 0, result.output
        if command == "analyze":
            assert "Report: " in result.output
        elif command == "edit":
            assert target.read_text(encoding="utf-8") == baseline + "VALUE = 2\n"
            assert len(list(backups.glob("*.bak"))) == 1
        else:
            assert "Status: passed" in result.output
    else:
        assert result.exit_code == 1, result.output
        assert "re-confirmation" in result.output
        assert list(backups.glob("*.bak")) == []
        if command == "analyze":
            assert "Task stopped:" in result.output
        elif command == "edit":
            assert "Edit stopped:" in result.output
        else:
            assert "Test stopped:" in result.output


@pytest.mark.parametrize("mutation", ["added", "removed", "changed", "unchanged"])
def test_reconfirmation_after_diff_yes_before_write(tmp_path, monkeypatch, mutation):
    project, target, backups = setup_project(tmp_path, monkeypatch, BASELINE_TEST, filename="test_app.py")
    baseline = target.read_text(encoding="utf-8")
    new_text = baseline + "VALUE = 2\n"
    diff = make_diff(baseline, new_text, "test_app.py")
    gateway = ScriptedGateway([
        {"role": "assistant", "content": None, "tool_calls": [make_call("propose_edit", {"path": "test_app.py", "unified_diff": diff})]},
    ])
    orig_edit = agent.run_edit_proposal
    monkeypatch.setattr(
        cli,
        "run_edit_proposal",
        lambda task, task_id, root, snap, manifest: orig_edit(task, task_id, root, snap, manifest, gateway=gateway),
    )
    expected_target = {"value": baseline}

    original_approve = editing.approve_edit

    def approve_then_mutate(approval, reply):
        approved = original_approve(approval, reply)
        _mutate_confirmation(project, target, mutation)
        expected_target["value"] = None if mutation == "removed" else target.read_text(encoding="utf-8")
        return approved

    monkeypatch.setattr(cli.editing, "approve_edit", approve_then_mutate)
    if mutation != "unchanged":
        def must_not_write(*args, **kwargs):
            raise AssertionError("apply_edit must not run after confirmation mismatch")

        monkeypatch.setattr(cli.editing, "apply_edit", must_not_write)

    result = CliRunner().invoke(cli.app, ["edit"], input=f"add value\n{project}\nYES\nYES\n")
    if mutation == "unchanged":
        assert result.exit_code == 0, result.output
        assert target.read_text(encoding="utf-8") == new_text
        assert len(list(backups.glob("*.bak"))) == 1
    else:
        assert result.exit_code == 1, result.output
        assert "re-confirmation" in result.output
        assert "Edit stopped:" in result.output
        if expected_target["value"] is None:
            assert not target.exists()
        else:
            assert target.read_text(encoding="utf-8") == expected_target["value"]
        assert list(backups.glob("*.bak")) == []


@pytest.mark.parametrize("mutation", ["added", "removed", "changed", "unchanged"])
def test_reconfirmation_after_test_yes_before_run(tmp_path, monkeypatch, mutation):
    project, target, backups = setup_project(tmp_path, monkeypatch, BASELINE_TEST, filename="test_app.py")
    original_verify = cli._verify_confirmation

    def verify_then_mutate(confirmed, snapshot_dir=None):
        _mutate_confirmation(project, target, mutation)
        return original_verify(confirmed, snapshot_dir=snapshot_dir)

    monkeypatch.setattr(cli, "_verify_confirmation", verify_then_mutate)
    if mutation != "unchanged":
        def must_not_run(*args, **kwargs):
            raise AssertionError("pytest must not run after confirmation mismatch")

        monkeypatch.setattr(cli.testing, "run_pytest", must_not_run)

    result = CliRunner().invoke(cli.app, ["test"], input=f"{project}\nYES\nYES\n")
    if mutation == "unchanged":
        assert result.exit_code == 0, result.output
        assert "Status: passed" in result.output
    else:
        assert result.exit_code == 1, result.output
        assert "Test stopped:" in result.output
        assert "re-confirmation" in result.output


def test_snapshot_files_must_match_confirmed_hashes(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, BASELINE_TEST, filename="test_app.py")
    original_snapshot = cli.create_snapshot

    def snapshot_then_tamper(scan, selected):
        created = original_snapshot(scan, selected)
        tampered = created[1] / "test_app.py"
        tampered.chmod(0o644)
        tampered.write_text("def test_ok():\n    assert False\n", encoding="utf-8")
        tampered.chmod(0o444)
        return created

    monkeypatch.setattr(cli, "create_snapshot", snapshot_then_tamper)

    def must_not_call(*args, **kwargs):
        raise AssertionError("model must not run when snapshot hashes differ")

    monkeypatch.setattr(cli, "run_analysis", must_not_call)
    result = CliRunner().invoke(cli.app, input=f"analyze\n{project}\nYES\n")
    assert result.exit_code == 1
    assert "Snapshot files do not match" in result.output
    assert target.read_text(encoding="utf-8") == BASELINE_TEST


def test_sandbox_copy_must_match_confirmed_hashes(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, BASELINE_TEST, filename="test_app.py")
    original_copy = testing.sandbox.copy_confirmed_files

    def copy_then_tamper(root, files, destination):
        copied = original_copy(root, files, destination)
        (Path(destination) / "test_app.py").write_text("def test_ok():\n    assert False\n", encoding="utf-8")
        return copied

    monkeypatch.setattr(testing.sandbox, "copy_confirmed_files", copy_then_tamper)

    def must_not_run(*args, **kwargs):
        raise AssertionError("sandboxed pytest must not run when copied hashes differ")

    monkeypatch.setattr(testing.sandbox, "run_sandboxed", must_not_run)
    digest = scan_project(project).included[0].sha256
    result = testing.run_pytest(project, ["test_app.py"], "YES", expected_hashes={"test_app.py": digest})
    assert result.status == testing.TestRunStatus.COULD_NOT_RUN
    assert "Confirmed file hashes changed" in result.output


def test_ctrl_c_after_edit_write_reports_file_changed_and_backup(tmp_path, monkeypatch):
    project, target, backups = setup_project(tmp_path, monkeypatch, "value = 1\n")
    scan = scan_project(project)
    task_id, snapshot_dir, manifest = create_snapshot(scan, ["app.py"])
    approval = editing.prepare_edit(
        project,
        manifest,
        snapshot_dir,
        editing.EditProposal("app.py", make_diff("value = 1\n", "value = 2\n")),
    )
    approved = editing.approve_edit(approval, "YES")
    real_apply = editing.apply_edit

    def apply_then_interrupt(*args, **kwargs):
        result = real_apply(*args, **kwargs)
        raise KeyboardInterrupt()

    monkeypatch.setattr(editing, "apply_edit", apply_then_interrupt)
    try:
        try:
            editing.apply_edit(project, manifest, snapshot_dir, approved, backups)
        except KeyboardInterrupt as exc:
            # simulate the cli's best-effort reporting path
            changed = target.read_bytes() != b"value = 1\n"
            backup = next(backups.glob("*.bak"), None)
            assert changed is True
            assert backup is not None
            raise
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
