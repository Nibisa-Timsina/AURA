from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from aura import cli, planning, settings
from aura.gateway import GatewayResult

PLAN_MARKDOWN = """# Plan

## Problem and users
People need X.

## Core features
- Feature one

## Suggested stack
Python, with reasons; alternative: another stack.

## Architecture
Small modules.

## Build order
1. Smallest version first

## Tests
Pytest for core logic.

## Risks and privacy
No secrets in prompts.

## Costs
Check current pricing.

## Open questions
- Who is the first user?
"""


class FakeGateway:
    def __init__(self, content: str = PLAN_MARKDOWN, total_tokens: int = 123):
        self.content = content
        self.total_tokens = total_tokens
        self.calls: list[dict] = []

    def complete(self, messages, tools, max_tokens):
        self.calls.append(
            {"messages": messages, "tools": tools, "max_tokens": max_tokens}
        )
        return GatewayResult(
            message={"role": "assistant", "content": self.content},
            usage={
                "prompt_tokens": self.total_tokens - 1,
                "completion_tokens": 1,
                "total_tokens": self.total_tokens,
            },
            model="mock-model",
        )

    def close(self):
        pass


@pytest.fixture
def plans_workspace(tmp_path: Path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "WORKSPACE_DIR", workspace)
    return workspace / "plans"


def test_cli_refusal_makes_no_model_call_and_writes_nothing(
    plans_workspace: Path, monkeypatch
):
    fake = FakeGateway()
    monkeypatch.setattr(planning, "GeminiGateway", lambda: fake)
    result = CliRunner().invoke(cli.app, ["plan", "a tiny habit tracker"], input="NO\n")
    assert result.exit_code == 1
    assert "cancelled" in result.output.lower()
    assert fake.calls == []
    assert not plans_workspace.exists() or list(plans_workspace.iterdir()) == []


def test_cli_yes_saves_plan_with_disclaimer_and_no_tools(
    plans_workspace: Path, monkeypatch
):
    fake = FakeGateway()
    monkeypatch.setattr(planning, "GeminiGateway", lambda: fake)
    result = CliRunner().invoke(
        cli.app, ["plan", "a tiny habit tracker for students"], input="YES\n"
    )
    assert result.exit_code == 0, result.output
    assert len(fake.calls) == 1
    assert fake.calls[0]["tools"] == []
    assert 0 < fake.calls[0]["max_tokens"] <= settings.MAX_OUTPUT_TOKENS_PER_REQUEST
    sent = fake.calls[0]["messages"][1]["content"]
    assert "a tiny habit tracker for students" in sent

    saved = next(plans_workspace.glob("*.md"))
    text = saved.read_text(encoding="utf-8")
    header = "\n".join(text.splitlines()[:3]).lower()
    assert "unverified ai advice" in header
    assert "versions, prices, and free tiers must be checked" in header
    for section in (
        "Problem and users",
        "Core features",
        "Suggested stack",
        "Architecture",
        "Build order",
        "Tests",
        "Risks and privacy",
        "Costs",
        "Open questions",
    ):
        assert section in text


def test_secret_like_idea_is_refused_before_any_model_call(plans_workspace: Path):
    fake = FakeGateway()
    idea = "build an app; token = 'sk-" + "x" * 24 + "'"
    with pytest.raises(planning.PlanningError):
        planning.generate_plan(idea, gateway=fake, base_dir=plans_workspace)
    assert fake.calls == []


def test_unsafe_names_stay_inside_plans_folder(plans_workspace: Path):
    path = planning.save_plan("../../evil idea", PLAN_MARKDOWN, base_dir=plans_workspace)
    assert path.resolve().parent == plans_workspace.resolve()
    assert path.name == "evil-idea.md"
    direct = planning.plan_path_for("../../etc/passwd", base_dir=plans_workspace)
    assert direct.resolve().parent == plans_workspace.resolve()


def test_existing_plan_files_are_never_overwritten(plans_workspace: Path):
    first = planning.save_plan("habit tracker", "# First\n", base_dir=plans_workspace)
    second = planning.save_plan("habit tracker", "# Second\n", base_dir=plans_workspace)
    assert first != second
    assert first.read_text(encoding="utf-8") != "# First\n"  # disclaimer prepended
    assert "# First" in first.read_text(encoding="utf-8")
    assert "# Second" in second.read_text(encoding="utf-8")
    assert second.name == "habit-tracker-2.md"
