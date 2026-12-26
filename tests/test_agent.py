import json

from pathlib import Path

from aura import settings
from aura.agent import run_analysis
from aura.gateway import GatewayResult


class FakeGateway:
    def __init__(self):
        self.calls = 0
        self.messages = []

    def complete(self, messages, tools, max_tokens):
        self.calls += 1
        self.messages.append(messages)
        if self.calls == 1:
            return GatewayResult(
                message={"role": "assistant", "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "read_snapshot_files", "arguments": json.dumps({"paths": ["main.py"]})},
                    "extra_content": {"google": {"thought_signature": "sig-1"}},
                }]},
                usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                model="gemini-3.8-flash",
            )
        return GatewayResult(
            message={"role": "assistant", "content": """## Executive Summary
Small project.
## Project Structure
One Python file.
## Technologies and Dependencies
Python.
## Findings
No issues found.
## Recommendations
Add tests as the project grows.
"""},
            usage={"prompt_tokens": 100, "completion_tokens": 80, "total_tokens": 180},
            model="gemini-3.8-flash",
        )


def test_agent_reads_snapshot_and_verifies_report(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("print('hello')\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    monkeypatch.setattr(settings, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(settings, "TASK_LOGS_DIR", tmp_path / "logs")
    gateway = FakeGateway()
    report, summary = run_analysis("analyze", "task123456", snapshot, manifest, gateway)
    assert report.exists()
    assert summary["verification_passed"] is True
    assert summary["files_read"] == ["main.py"]
    assert summary["cumulative_total_tokens"] == 240
    assistant_tool_message = gateway.messages[1][-2]
    assert assistant_tool_message["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig-1"


def test_agent_stops_before_call_when_time_limit_already_reached(tmp_path, monkeypatch):
    from aura.agent import AgentError
    import pytest

    class NeverCalled:
        def complete(self, *args, **kwargs):
            raise AssertionError("gateway must not be called")

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    monkeypatch.setattr(settings, "MAX_TASK_SECONDS", -1)
    monkeypatch.setattr(settings, "TASK_LOGS_DIR", tmp_path / "logs")
    with pytest.raises(AgentError, match="5-minute task time limit"):
        run_analysis("analyze", "task-timeout", snapshot, manifest, NeverCalled())


def test_agent_stops_when_provider_usage_exceeds_budget(tmp_path, monkeypatch):
    import pytest
    from aura.agent import AgentError

    class OverBudget:
        def complete(self, *args, **kwargs):
            return GatewayResult(
                message={"role": "assistant", "content": "not enough"},
                usage={"prompt_tokens": 200001, "completion_tokens": 0, "total_tokens": 200001},
                model="gemini-3.8-flash",
            )

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    monkeypatch.setattr(settings, "TASK_LOGS_DIR", tmp_path / "logs")
    with pytest.raises(AgentError, match="exceeded the 200,000-token"):
        run_analysis("analyze", "task-budget", snapshot, manifest, OverBudget())


def test_agent_caps_tool_calls(tmp_path, monkeypatch):
    import pytest
    from aura.agent import AgentError

    class TooManyCalls:
        def __init__(self):
            self.calls = 0

        def complete(self, messages, tools, max_tokens):
            self.calls += 1
            return GatewayResult(
                message={"role": "assistant", "tool_calls": [{
                    "id": f"call_{self.calls}", "type": "function",
                    "function": {"name": "read_snapshot_files", "arguments": json.dumps({"paths": ["main.py"]})}
                }]},
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                model="gemini-3.8-flash",
            )

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    monkeypatch.setattr(settings, "TASK_LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(settings, "MAX_TOOL_CALLS", 2)
    with pytest.raises(AgentError, match="tool-call task limit"):
        run_analysis("analyze", "task-tools", snapshot, manifest, TooManyCalls())
