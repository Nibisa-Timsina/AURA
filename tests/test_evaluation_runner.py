import json

import pytest

from aura import settings
from aura.gateway import GatewayError, GatewayResult
from scripts import run_evaluation

MODEL = settings.MODEL_NAME


def make_report(findings: str) -> str:
    return f"""## Executive Summary
A small fixture project.
## Project Structure
Small set of files.
## Technologies and Dependencies
Python standard library.
## Findings
{findings}
## Recommendations
Review the cited lines.
"""


REPORTS = {
    "eval-01": make_report("No issues found."),
    "eval-02": make_report("No issues found."),
    "eval-03": make_report("No issues found."),
    "eval-04": make_report("No issues found."),
    "eval-05": make_report(
        "### Division by zero in average\n"
        "High: calling average with an empty list raises ZeroDivisionError at [main.py:2].\n"
        "### Mutable default argument in add_label\n"
        "Medium: the shared mutable default list persists between calls at [main.py:4-6].\n"
        "### Broad exception swallowed in read_setting\n"
        "Medium: except Exception silently discards failures at [main.py:11-12].\n"
    ),
    "eval-06": make_report("No issues found."),
    "eval-07": make_report("No issues found."),
    "eval-08": make_report(
        "### Division by zero in average\n"
        "High: an empty list makes the denominator zero at [scores.py:1-2].\n"
    ),
    "eval-09": make_report(
        "### Unhandled malformed entry in parse_pairs\n"
        "Medium: an entry missing or adding an equal sign raises ValueError at [parser.py:3-4].\n"
    ),
    "eval-10": make_report(
        "### Discount math subtracts percent\n"
        "High: discounted_total subtracts percent directly from total instead of applying a percentage at [shop.py:1-2].\n"
        "### count=0 slicing returns all orders\n"
        "Medium: last_orders uses orders[-count:] so count=0 returns the entire list at [shop.py:4-5].\n"
        "### Removing items while looping\n"
        "Medium: remove_cancelled mutates the list during iteration and can skip entries at [shop.py:7-11].\n"
        "### String identity comparison\n"
        "Medium: is_paid uses 'is' with the string \"paid\" instead of equality at [shop.py:13-14].\n"
        "### Minor naming style\n"
        "Low: function names use snake_case consistently at [shop.py:1].\n"
    ),
    "eval-11": make_report(
        "### SSRF from user-controlled address\n"
        "High: fetch_preview passes an unvalidated address to httpx.get with no allowlist or authentication at [preview.py:4-8].\n"
        "### Stale retry error in result\n"
        "Medium: result starts with error \"unavailable\" and keeps this stale error even after a successful retry at [preview.py:5-11].\n"
    ),
}


class FakeGateway:
    def __init__(self, report: str, rate_limit_once: bool = False):
        self.report = report
        self.rate_limit_once = rate_limit_once
        self.calls = 0
        self.messages: list = []

    def complete(self, messages, tools, max_tokens):
        self.calls += 1
        self.messages.append(messages)
        if self.rate_limit_once and self.calls == 1:
            raise GatewayError("Gemini returned HTTP 429: RESOURCE_EXHAUSTED")
        if self.calls == 1:
            paths = [
                line.strip()
                for line in messages[1]["content"].splitlines()
                if line.startswith("Confirmed snapshot paths: ")
            ][0].removeprefix("Confirmed snapshot paths: ").split(", ")
            return GatewayResult(
                message={"role": "assistant", "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "read_snapshot_files", "arguments": json.dumps({"paths": paths})},
                }]},
                usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                model=MODEL,
            )
        return GatewayResult(
            message={"role": "assistant", "content": self.report},
            usage={"prompt_tokens": 100, "completion_tokens": 80, "total_tokens": 180},
            model=MODEL,
        )


def test_all_evaluation_cases_have_clean_bundled_fixtures():
    cases = run_evaluation.load_cases()
    assert len(cases) >= 9
    for case in cases:
        root = run_evaluation.resolve_fixture(case)
        scan = run_evaluation.scan_project(root)
        assert scan.included, case["id"]
        assert all("secret" not in item.reason.lower() for item in scan.excluded), case["id"]
        for item in scan.included:
            if item.relative_path.endswith(".py"):
                text = (root / item.relative_path).read_text(encoding="utf-8")
                for line in text.splitlines():
                    if line.lstrip().startswith("#"):
                        lowered = line.lower()
                        assert not any(word in lowered for word in ("bug", "problem", "planted", "fixme")), (
                            case["id"], item.relative_path, line
                        )


@pytest.mark.parametrize("case_id", ["eval-05", "eval-08", "eval-09", "eval-10", "eval-11"])
def test_runner_verifies_three_runs_and_scores_expected_and_extra(case_id, monkeypatch):
    case = next(item for item in run_evaluation.load_cases() if item["id"] == case_id)
    gateways = []

    def factory():
        gateway = FakeGateway(REPORTS[case_id])
        gateways.append(gateway)
        return gateway

    sleeps = []
    result = run_evaluation.run_case(case, gateway_factory=factory, delay=0, sleep=sleeps.append)
    assert result["runs_total"] == 3
    assert len(result["runs"]) == 3
    assert result["verified_runs"] == 3
    assert all(item["runs_found"] == 3 for item in result["expected"]), result["expected"]
    assert result["missed"] == []
    assert sleeps == [0, 0]

    for gateway in gateways:
        model_input = json.dumps(gateway.messages)
        for item in case.get("expected_findings", []):
            assert item["description"] not in model_input
            assert item["id"] not in model_input
        assert case["purpose"] not in model_input
    if case_id == "eval-10":
        assert any(item["title"] == "Minor naming style" for item in result["extra_findings"])
    else:
        assert result["extra_findings"] == []


def test_runner_backs_off_on_rate_limit(monkeypatch):
    case = next(item for item in run_evaluation.load_cases() if item["id"] == "eval-01")
    calls = []
    sleeps = []

    def factory():
        gateway = FakeGateway(REPORTS[case["id"]], rate_limit_once=(len(calls) == 0))
        calls.append(gateway)
        return gateway

    result = run_evaluation.run_case(case, gateway_factory=factory, delay=0, sleep=sleeps.append)
    assert result["verified_runs"] == 3
    assert sleeps == [10.0, 0, 0]


def test_runner_rejects_paths_outside_bundled_fixtures():
    case = dict(next(item for item in run_evaluation.load_cases() if item["id"] == "eval-01"))
    case["fixture_path"] = "tests"
    with pytest.raises(ValueError, match="not inside tests/fixtures"):
        run_evaluation.resolve_fixture(case)


def test_main_requires_explicit_confirmation(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "NO")
    assert run_evaluation.main([]) == 1


def test_main_runs_every_case_with_mocked_model(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "YES")
    original = run_evaluation.run_case

    def mocked_run_case(case, **kwargs):
        return original(case, gateway_factory=lambda: FakeGateway(REPORTS[case["id"]]), **kwargs)

    monkeypatch.setattr(run_evaluation, "run_case", mocked_run_case)
    assert run_evaluation.main(["--runs", "1", "--delay", "0"]) == 0
    output = capsys.readouterr().out
    assert "BUNDLED FIXTURE FILE LISTS" in output
    assert "AURA bundled fixture evaluation" in output
    assert "[eval-11] ssrf-plus-stale-retry-error — verified: 1/1" in output
