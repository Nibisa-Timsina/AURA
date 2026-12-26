"""Run AURA's bundled evaluation fixtures with rate limiting and local scoring.

Safe to run directly: only tests/fixtures/ paths are authorized, and expected
answers stay in this process for scoring; they are never part of model input.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from aura.agent import AgentError, run_analysis
from aura.gateway import GatewayError
from aura.tools import authorize_project_path, create_snapshot, format_candidate_list, scan_project
from aura.verification import CITATION_RE

PROJECT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = PROJECT_DIR / "tests" / "fixtures"
CASES_PATH = PROJECT_DIR / "tests" / "evaluation_cases.json"
RUNS_PER_CASE = 3
ANALYSIS_TASK = "Analyze this project snapshot and report concrete issues with exact line citations."
REQUEST_DELAY_SECONDS = 6.0
RATE_LIMIT_BACKOFF_SECONDS = (10.0, 20.0, 40.0)
MAX_RATE_LIMIT_RETRIES = 3
FINDINGS_HEADING_RE = re.compile(r"^## Findings[ \t]*$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_fixture(case: dict[str, Any]) -> Path:
    relative = case["fixture_path"]
    candidate = (PROJECT_DIR / relative).resolve(strict=True)
    root, inside_bundled_fixtures = authorize_project_path(str(candidate), approved_roots=[FIXTURES_DIR])
    if not inside_bundled_fixtures:
        raise ValueError(f"Evaluation fixture is not inside tests/fixtures: {relative}")
    return root


def extract_findings(report_text: str) -> list[dict[str, Any]]:
    match = FINDINGS_HEADING_RE.search(report_text)
    if not match:
        return []
    body = match.group(1).strip()
    if not body or body == "No issues found.":
        return []
    _, *blocks = re.split(r"^### ", body, flags=re.MULTILINE)
    findings = []
    for block in blocks:
        lines = block.splitlines()
        findings.append({
            "title": lines[0].strip() if lines else "",
            "text": block.strip(),
            "citations": [citation.group(0) for citation in CITATION_RE.finditer(block)],
        })
    return findings


def classify_findings(
    findings: list[dict[str, Any]],
    expected: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    matched_titles: set[str] = set()
    scored: list[dict[str, Any]] = []
    for item in expected:
        patterns = [re.compile(pattern, re.IGNORECASE) for pattern in item["patterns"]]
        hits = [finding for finding in findings if all(pattern.search(finding["text"]) for pattern in patterns)]
        matched_titles.update(hit["title"] for hit in hits)
        scored.append({
            "id": item["id"],
            "description": item["description"],
            "matched_findings": [{"title": hit["title"], "citations": hit["citations"]} for hit in hits],
        })
    missed = [entry for entry in scored if not entry["matched_findings"]]
    extra = [
        {"title": finding["title"], "citations": finding["citations"]}
        for finding in findings
        if finding["title"] not in matched_titles
    ]
    return scored, missed, extra


def _is_rate_limit(exc: GatewayError) -> bool:
    lowered = str(exc).lower()
    return any(token in lowered for token in ("429", "resource_exhausted", "rate limit", "too many requests"))


def run_case(
    case: dict[str, Any],
    *,
    gateway_factory: Callable[[], Any] | None = None,
    runs: int = RUNS_PER_CASE,
    delay: float = REQUEST_DELAY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    backoffs: tuple[float, ...] = RATE_LIMIT_BACKOFF_SECONDS,
) -> dict[str, Any]:
    root = resolve_fixture(case)
    scan = scan_project(root)
    expected = case.get("expected_findings", [])
    if not scan.included:
        return {
            "case_id": case["id"],
            "name": case["name"],
            "fixture_path": case["fixture_path"],
            "candidate_list": format_candidate_list(scan),
            "runs_total": runs,
            "verified_runs": 0,
            "runs": [{"run": index, "error": "No eligible text files; no model request made"} for index in range(1, runs + 1)],
            "expected": [],
            "missed": [],
            "extra_findings": [],
        }

    results: list[dict[str, Any]] = []
    for index in range(1, runs + 1):
        snapshot_dir = None
        retries = 0
        while True:
            try:
                task_id, snapshot_dir, manifest = create_snapshot(scan, [item.relative_path for item in scan.included])
                gateway = gateway_factory() if gateway_factory is not None else None
                report_path, summary = run_analysis(ANALYSIS_TASK, task_id, snapshot_dir, manifest, gateway)
                report_text = report_path.read_text(encoding="utf-8")
                findings = extract_findings(report_text)
                scored, missed, extra = classify_findings(findings, expected)
                results.append({
                    "run": index,
                    "verified": summary["verification_passed"],
                    "verification_errors": summary["verification_errors"],
                    "expected_found": scored,
                    "expected_missed": missed,
                    "extra_findings": extra,
                    "report_path": str(report_path),
                    "cumulative_total_tokens": summary["cumulative_total_tokens"],
                    "files_read": summary["files_read"],
                })
                break
            except GatewayError as exc:
                if _is_rate_limit(exc) and retries < min(MAX_RATE_LIMIT_RETRIES, len(backoffs)):
                    sleep(backoffs[retries])
                    retries += 1
                    continue
                results.append({"run": index, "verified": False, "error": str(exc)})
                break
            except (ValueError, AgentError, OSError) as exc:
                results.append({"run": index, "verified": False, "error": str(exc)})
                break
            finally:
                if snapshot_dir is not None:
                    shutil.rmtree(snapshot_dir, ignore_errors=True)
        if index < runs:
            sleep(delay)

    aggregated: list[dict[str, Any]] = []
    for item in expected:
        count = sum(
            1 for result in results
            if any(entry["id"] == item["id"] and entry["matched_findings"] for entry in result.get("expected_found", []))
        )
        aggregated.append({"id": item["id"], "description": item["description"], "runs_found": count, "runs_total": runs})
    missed = [entry for entry in aggregated if entry["runs_found"] < runs]
    extra_titles: dict[str, dict[str, Any]] = {}
    for result in results:
        for finding in result.get("extra_findings", []):
            entry = extra_titles.setdefault(finding["title"], {"title": finding["title"], "citations": set(), "runs": 0})
            entry["citations"].update(finding["citations"])
            entry["runs"] += 1
    extra = [{"title": k, "citations": sorted(v["citations"]), "runs": v["runs"]} for k, v in extra_titles.items()]

    return {
        "case_id": case["id"],
        "name": case["name"],
        "fixture_path": case["fixture_path"],
        "candidate_list": format_candidate_list(scan),
        "runs_total": runs,
        "verified_runs": sum(1 for result in results if result.get("verified") is True),
        "runs": results,
        "expected": aggregated,
        "missed": missed,
        "extra_findings": extra,
    }


def format_summary(results: list[dict[str, Any]]) -> str:
    lines = [
        "AURA bundled fixture evaluation",
        "Verified = required structure and citations passed Python checks; findings are not factually certified.",
        "Expected-bug detection = local keyword match on report Findings blocks; extra findings are for human review.",
        "",
    ]
    for result in results:
        lines.append(f"[{result['case_id']}] {result['name']} — verified: {result['verified_runs']}/{result['runs_total']}")
        if result["expected"]:
            lines.append("  expected bugs found:")
            for item in result["expected"]:
                lines.append(f"    - {item['runs_found']}/{item['runs_total']} {item['id']}: {item['description']}")
            if result["missed"]:
                lines.append("  missed in at least one run:")
                for item in result["missed"]:
                    lines.append(f"    - {item['id']} ({item['runs_found']}/{item['runs_total']})")
        else:
            lines.append("  expected bugs: none defined")
        if result["extra_findings"]:
            lines.append("  extra findings for you to judge:")
            for item in result["extra_findings"]:
                citations = ", ".join(item["citations"]) or "no citation"
                lines.append(f"    - {item['title']} [{citations}] ({item['runs']}/{result['runs_total']} runs)")
        else:
            lines.append("  extra findings for you to judge: none")
        for run in result["runs"]:
            if run.get("error"):
                lines.append(f"  run {run['run']} error: {run['error']}")
            elif not run.get("verified"):
                lines.append(f"  run {run['run']} not verified: {'; '.join(run['verification_errors'])}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=REQUEST_DELAY_SECONDS, help="Seconds to wait between model requests")
    parser.add_argument("--runs", type=int, default=RUNS_PER_CASE, help="Runs per bundled fixture")
    parser.add_argument("--output", type=Path, help="Optional path to save the JSON results")
    args = parser.parse_args(argv)
    if args.runs < 1 or args.delay < 0:
        parser.error("--runs must be >= 1 and --delay must be >= 0")

    cases = load_cases()
    print("BUNDLED FIXTURE FILE LISTS (confirmed before any model request):")
    for case in cases:
        root = resolve_fixture(case)
        scan = scan_project(root)
        print(f"[{case['id']}] {case['fixture_path']}")
        print(format_candidate_list(scan))
        print()
    confirmation = input("Confirm these exact included/excluded file lists? Type YES to continue: ")
    if confirmation != "YES":
        print("File lists not confirmed. No project content was sent to the model.")
        return 1

    results = []
    for case in cases:
        result = run_case(case, runs=args.runs, delay=args.delay)
        results.append(result)
        print(format_summary([result]))
    print(format_summary(results))
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"JSON results: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
