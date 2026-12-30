"""Single agent loop. Python owns tools, limits, usage accounting, and verification."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import state, editing, settings, state
from .gateway import GeminiGateway, GatewayError
from .prompts import EDIT_MODE_SYSTEM_PROMPT, PROPOSE_EDIT_TOOL, READ_TOOL, SYSTEM_PROMPT
from .tools import read_snapshot_files
from .verification import append_inspected_files, verify_report


class AgentError(RuntimeError):
    pass


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    serialized = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
    return max(1, int(len(serialized) / settings.ESTIMATED_CHARS_PER_TOKEN) + 1)


def _save_usage(task_id: str, records: list[dict[str, Any]]) -> None:
    settings.TASK_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    path = settings.TASK_LOGS_DIR / f"{task_id}-usage.json"
    path.write_text(json.dumps({"task_id": task_id, "requests": records, "cumulative_total_tokens": sum(r["total_tokens"] for r in records)}, indent=2), encoding="utf-8")


def _state_enabled() -> bool:
    return bool(state._ACTIVE_LOCK) and settings.STATE_DB_PATH.exists()


def _reserve(task_id: str, estimate: int) -> str | None:
    if not _state_enabled():
        return None
    try:
        return state.reserve_tokens(task_id, estimate).reservation_id
    except state.StateError:
        return None


def _settle(reservation_id: str | None, actual_tokens: int) -> None:
    if reservation_id is None or not _state_enabled():
        return
    try:
        state.settle_reservation(reservation_id, actual_tokens)
    except state.StateLimitError:
        raise
    except state.StateError:
        return


def _record_tool_call(task_id: str) -> None:
    if not _state_enabled():
        return
    try:
        state.record_tool_call(task_id)
    except state.StateError:
        return


def run_analysis(task: str, task_id: str, snapshot_dir: Path, manifest: dict, gateway: GeminiGateway | None = None) -> tuple[Path, dict[str, Any]]:
    owns_gateway = gateway is None
    gateway = gateway or GeminiGateway()
    started = time.monotonic()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Analyze this confirmed Python project snapshot. User request: {task}\nConfirmed snapshot paths: " + ", ".join(sorted(manifest["files"]))},
    ]
    tool_calls = 0
    usage_records: list[dict[str, Any]] = []
    read_ledger: dict[str, set[int]] = {}
    final_report = ""
    stop_reason = None

    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed > settings.MAX_TASK_SECONDS:
                stop_reason = "5-minute task time limit reached"
                break
            cumulative = sum(item["total_tokens"] for item in usage_records)
            estimate = _estimate_tokens(messages + [{"role": "system", "content": json.dumps([READ_TOOL])}])
            remaining = settings.MAX_TASK_TOKENS - cumulative
            if remaining <= estimate + 1:
                stop_reason = "200,000-token task budget would be exceeded"
                break
            max_output = min(settings.MAX_OUTPUT_TOKENS_PER_REQUEST, remaining - estimate)
            reservation_id = _reserve(task_id, estimate)
            result = gateway.complete(messages, [READ_TOOL], max_output)
            message = result.message
            usage = result.usage
            if usage["total_tokens"] <= 0:
                estimated_output = _estimate_tokens([message])
                estimated_total = estimate + estimated_output
                usage = {"prompt_tokens": estimate, "completion_tokens": estimated_output, "total_tokens": estimated_total}
                usage_kind = "estimated"
            else:
                usage_kind = "actual_provider_usage"
            _settle(reservation_id, usage["total_tokens"])
            usage_records.append({
                "model": result.model,
                "prompt_tokens": usage["prompt_tokens"],
                "completion_tokens": usage["completion_tokens"],
                "total_tokens": usage["total_tokens"],
                "usage_kind": usage_kind,
            })
            _save_usage(task_id, usage_records)
            if sum(item["total_tokens"] for item in usage_records) > settings.MAX_TASK_TOKENS:
                stop_reason = "Provider-reported usage exceeded the 200,000-token task budget"
                break

            tool_calls_response = message.get("tool_calls") or []
            if not tool_calls_response:
                final_report = message.get("content") or ""
                break

            assistant_message = {"role": "assistant", "content": message.get("content"), "tool_calls": tool_calls_response}
            for key, value in message.items():
                if key not in assistant_message:
                    assistant_message[key] = value
            messages.append(assistant_message)
            for call in tool_calls_response:
                tool_calls += 1
                _record_tool_call(task_id)
                if tool_calls > settings.MAX_TOOL_CALLS:
                    stop_reason = "20-tool-call task limit reached"
                    break
                try:
                    function = call["function"]
                    if function["name"] != "read_snapshot_files":
                        raise ValueError("Tool is not allowlisted.")
                    args = json.loads(function["arguments"])
                    if set(args) != {"paths"} or not isinstance(args["paths"], list) or not all(isinstance(p, str) for p in args["paths"]):
                        raise ValueError("Invalid tool arguments.")
                    content, ledger = read_snapshot_files(snapshot_dir, manifest, args["paths"])
                    for path, lines in ledger.items():
                        read_ledger.setdefault(path, set()).update(lines)
                    tool_result = content
                except Exception as exc:
                    tool_result = f"Tool error: {type(exc).__name__}: {exc}"
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_result})
            if stop_reason:
                break

        if stop_reason:
            raise AgentError(stop_reason)
        if not read_ledger:
            raise AgentError("The model did not read any project files from the confirmed snapshot.")
        if not final_report.strip():
            raise AgentError("The model returned an empty report.")
        report_text = append_inspected_files(final_report, read_ledger)
        settings.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        report_path = settings.REPORTS_DIR / f"{stamp}-{task_id[:8]}-analysis.md"
        report_path.write_text(report_text, encoding="utf-8")
        verified, errors = verify_report(report_path, snapshot_dir, manifest, read_ledger)
        summary = {
            "task_id": task_id,
            "tool_calls": tool_calls,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "token_usage": usage_records,
            "cumulative_total_tokens": sum(item["total_tokens"] for item in usage_records),
            "verification_passed": verified,
            "verification_errors": errors,
            "verification_scope": "structure and citations only; factual correctness is not certified",
            "files_read": sorted(read_ledger),
        }
        _save_usage(task_id, usage_records)
        summary_path = settings.TASK_LOGS_DIR / f"{task_id}-summary.json"
        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        return report_path, summary
    finally:
        if owns_gateway:
            gateway.close()


def run_edit_proposal(
    task: str,
    task_id: str,
    project_root: Path,
    snapshot_dir: Path,
    manifest: dict,
    gateway: GeminiGateway | None = None,
) -> tuple[editing.EditApproval, dict[str, Any]]:
    owns_gateway = gateway is None
    gateway = gateway or GeminiGateway()
    started = time.monotonic()
    tools = [READ_TOOL, PROPOSE_EDIT_TOOL]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": EDIT_MODE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Propose a single edit for this confirmed Python project snapshot. User request: {task}\n"
                "Confirmed snapshot paths: " + ", ".join(sorted(manifest["files"]))
            ),
        },
    ]
    tool_calls = 0
    usage_records: list[dict[str, Any]] = []
    read_ledger: dict[str, set[int]] = {}
    stop_reason = None
    rejected_proposals = 0

    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed > settings.MAX_TASK_SECONDS:
                stop_reason = "5-minute task time limit reached"
                break
            cumulative = sum(item["total_tokens"] for item in usage_records)
            estimate = _estimate_tokens(messages + [{"role": "system", "content": json.dumps(tools)}])
            remaining = settings.MAX_TASK_TOKENS - cumulative
            if remaining <= estimate + 1:
                stop_reason = "200,000-token task budget would be exceeded"
                break
            max_output = min(settings.MAX_OUTPUT_TOKENS_PER_REQUEST, remaining - estimate)
            reservation_id = _reserve(task_id, estimate)
            result = gateway.complete(messages, tools, max_output)
            message = result.message
            usage = result.usage
            if usage["total_tokens"] <= 0:
                estimated_output = _estimate_tokens([message])
                estimated_total = estimate + estimated_output
                usage = {"prompt_tokens": estimate, "completion_tokens": estimated_output, "total_tokens": estimated_total}
                usage_kind = "estimated"
            else:
                usage_kind = "actual_provider_usage"
            _settle(reservation_id, usage["total_tokens"])
            usage_records.append({
                "model": result.model,
                "prompt_tokens": usage["prompt_tokens"],
                "completion_tokens": usage["completion_tokens"],
                "total_tokens": usage["total_tokens"],
                "usage_kind": usage_kind,
            })
            _save_usage(task_id, usage_records)
            if sum(item["total_tokens"] for item in usage_records) > settings.MAX_TASK_TOKENS:
                stop_reason = "Provider-reported usage exceeded the 200,000-token task budget"
                break

            tool_calls_response = message.get("tool_calls") or []
            if not tool_calls_response:
                raise AgentError("The model did not propose an edit.")

            assistant_message = {"role": "assistant", "content": message.get("content"), "tool_calls": tool_calls_response}
            for key, value in message.items():
                if key not in assistant_message:
                    assistant_message[key] = value
            messages.append(assistant_message)

            for call in tool_calls_response:
                tool_calls += 1
                _record_tool_call(task_id)
                if tool_calls > settings.MAX_TOOL_CALLS:
                    stop_reason = "20-tool-call task limit reached"
                    break
                try:
                    function = call["function"]
                    name = function["name"]
                    if name == "propose_edit":
                        try:
                            proposal = editing.parse_edit_proposal(message)
                            approval = editing.prepare_edit(project_root, manifest, snapshot_dir, proposal)
                        except editing.EditingError as exc:
                            rejected_proposals += 1
                            if rejected_proposals >= 3:
                                stop_reason = f"Stopped after 3 rejected edit proposals; last reason: {exc}"
                                break
                            tool_result = (
                                f"Tool error: {type(exc).__name__}: proposal rejected "
                                f"({rejected_proposals}/3): {exc}. "
                                "Propose a corrected unified diff."
                            )
                            messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_result})
                            continue
                        summary = {
                            "task_id": task_id,
                            "tool_calls": tool_calls,
                            "elapsed_seconds": round(time.monotonic() - started, 2),
                            "token_usage": usage_records,
                            "cumulative_total_tokens": sum(item["total_tokens"] for item in usage_records),
                            "files_read": sorted(read_ledger),
                            "proposed_path": approval.path,
                        }
                        _save_usage(task_id, usage_records)
                        summary_path = settings.TASK_LOGS_DIR / f"{task_id}-edit-summary.json"
                        summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
                        return approval, summary
                    if name != "read_snapshot_files":
                        raise ValueError("Tool is not allowlisted.")
                    args = json.loads(function["arguments"])
                    if set(args) != {"paths"} or not isinstance(args["paths"], list) or not all(isinstance(p, str) for p in args["paths"]):
                        raise ValueError("Invalid tool arguments.")
                    content, ledger = read_snapshot_files(snapshot_dir, manifest, args["paths"])
                    for path, lines in ledger.items():
                        read_ledger.setdefault(path, set()).update(lines)
                    tool_result = content
                except Exception as exc:
                    tool_result = f"Tool error: {type(exc).__name__}: {exc}"
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_result})
            if stop_reason:
                break

        raise AgentError(stop_reason or "The model did not propose an edit.")
    finally:
        if owns_gateway:
            gateway.close()
