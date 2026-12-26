from pathlib import Path

from typer.testing import CliRunner

from aura import cli


def test_cli_does_not_start_model_analysis_before_file_list_confirmation(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("print('hello')\n", encoding="utf-8")
    monkeypatch.setattr(cli, "authorize_project_path", lambda path: (project, False))

    def should_not_run(*args, **kwargs):
        raise AssertionError("agent must not run before file-list confirmation")

    monkeypatch.setattr(cli, "run_analysis", should_not_run)
    runner = CliRunner()
    result = runner.invoke(cli.app, input=f"analyze\n{project}\nYES\nNO\n")
    assert result.exit_code == 1
    assert "No project content was sent to the model" in result.output


def test_cli_requires_both_directory_and_file_list_confirmations(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("print('hello')\n", encoding="utf-8")
    monkeypatch.setattr(cli, "authorize_project_path", lambda path: (project, False))
    called = {}

    def fake_run_analysis(task, task_id, snapshot_dir, manifest):
        called["task"] = task
        called["files"] = sorted(manifest["files"])
        return tmp_path / "report.md", {
            "files_read": ["main.py"],
            "tool_calls": 1,
            "cumulative_total_tokens": 42,
            "verification_passed": True,
            "verification_errors": [],
        }

    monkeypatch.setattr(cli, "run_analysis", fake_run_analysis)
    runner = CliRunner()
    result = runner.invoke(cli.app, input=f"analyze this project\n{project}\nYES\nYES\n")
    assert result.exit_code == 0, result.output
    assert called == {"task": "analyze this project", "files": ["main.py"]}


def test_cli_prints_verification_errors_without_markup(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("print('hello')\n", encoding="utf-8")
    monkeypatch.setattr(cli, "authorize_project_path", lambda path: (project, True))

    def fake_run_analysis(task, task_id, snapshot_dir, manifest):
        return tmp_path / "report.md", {
            "files_read": ["main.py"],
            "tool_calls": 1,
            "cumulative_total_tokens": 42,
            "verification_passed": False,
            "verification_errors": ["Citation line range does not exist in snapshot: [main.py:1]"],
        }

    monkeypatch.setattr(cli, "run_analysis", fake_run_analysis)
    runner = CliRunner()
    result = runner.invoke(cli.app, input=f"analyze\n{project}\nYES\n")
    assert result.exit_code == 1
    assert "Citation line range does not exist in snapshot: [main.py:1]" in result.output
