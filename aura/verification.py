"""Independent structural and citation verification for generated reports."""

from __future__ import annotations

import re
import hashlib
from pathlib import Path

REQUIRED_HEADINGS = [
    "## Executive Summary",
    "## Project Structure",
    "## Technologies and Dependencies",
    "## Findings",
    "## Recommendations",
    "## Inspected Files",
]
CITATION_RE = re.compile(r"\[([^\[\]\n:]+):(\d+)(?:-(\d+))?\]")
CODE_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
NUMBERED_LINE_RE = re.compile(r"^(\d+):[ \t](.*)$")
ELLIPSIS_ONLY_RE = re.compile(r"^\.{3,}$")
LABEL_HEADING_RE = re.compile(
    r"^[ \t]*#{1,6}[ \t]*(Severity(?:/Priority)?|Priority|Explanation|Evidence|Citations)[ \t]*:?[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)


NO_ISSUES = "No issues found."


def _normalize_line(line: str) -> str:
    return " ".join(line.strip().split())


def _quoted_block_matches_snapshot(block: str, lines: list[str], first_line: int = 1) -> bool:
    raw = block.strip("\n").splitlines()
    while raw and not raw[0].strip():
        raw.pop(0)
    while raw and not raw[-1].strip():
        raw.pop()
    if not raw:
        return True
    numbered = [NUMBERED_LINE_RE.match(line.lstrip()) for line in raw]
    if any(numbered):
        if not all(numbered):
            return False
        numbers = [int(match.group(1)) for match in numbered]
        if numbers != list(range(numbers[0], numbers[0] + len(numbers))):
            return False
        snapshot = {first_line + offset: _normalize_line(line) for offset, line in enumerate(lines)}
        if any(number not in snapshot for number in numbers):
            return False
        quote = [_normalize_line(match.group(2)) for match in numbered]
        if any(ELLIPSIS_ONLY_RE.fullmatch(line) for line in quote):
            return False
        return [snapshot[number] for number in numbers] == quote
    quote = [_normalize_line(line) for line in raw]
    if any(ELLIPSIS_ONLY_RE.fullmatch(line) for line in quote):
        return False
    if not any(quote):
        return True
    snapshot = [_normalize_line(line) for line in lines]
    width = len(quote)
    for index in range(len(snapshot) - width + 1):
        if snapshot[index:index + width] == quote:
            return True
    return False


def _normalize_label_headings(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        colon = ":" if match.group(0).rstrip().endswith(":") else ""
        return f"**{match.group(1)}**{colon}"

    parts = re.split(r"(```[^\n]*\n.*?```)", text, flags=re.DOTALL)
    return "".join(
        part if part.lstrip().startswith("```") else LABEL_HEADING_RE.sub(replace, part)
        for part in parts
    )


def _check_findings(text: str, snapshot_dir: Path | None = None, manifest: dict | None = None) -> list[str]:
    """Each finding is a '###' block with its own citation, or there are none."""
    text = _normalize_label_headings(text)
    match = re.search(r"^## Findings[ \t]*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    if not match:
        return []  # The missing heading is reported separately.
    body = match.group(1).strip()
    if body == NO_ISSUES:
        return []
    intro, *findings = re.split(r"^### ", body, flags=re.MULTILINE)
    if intro.strip() or not findings:
        return [f"Findings must be '###' blocks, or exactly '{NO_ISSUES}'"]
    errors: list[str] = []
    for block in findings:
        title = block.splitlines()[0].strip()
        if title.startswith("### "):
            errors.append(f"Finding heading has duplicated markers: {title}")
        citations = list(CITATION_RE.finditer(block))
        if not citations:
            errors.append(f"Finding has no citation: {title}")
            continue
        if snapshot_dir is None or manifest is None:
            continue
        allowed = manifest.get("files", {})
        for code_match in CODE_BLOCK_RE.finditer(block):
            code = code_match.group(1)
            if not code.strip():
                continue
            matched = False
            for citation in citations:
                rel, start_s, end_s = citation.groups()
                start = int(start_s)
                end = int(end_s or start_s)
                path = Path(rel)
                if path.is_absolute() or ".." in path.parts or rel not in allowed:
                    continue
                snap_path = snapshot_dir / rel
                try:
                    lines = snap_path.read_text(encoding="utf-8").splitlines()
                except (OSError, UnicodeDecodeError):
                    continue
                cited = lines[start - 1:end]
                if cited and _quoted_block_matches_snapshot(code, cited, start):
                    matched = True
                    break
            if not matched:
                errors.append(f"Finding code block does not match cited snapshot lines: {title}")
    return errors


def _normalize_finding_headings(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        prefix, body = match.group(1), match.group(2)
        normalized = re.sub(r"^###\s+###\s+", "### ", body, flags=re.MULTILINE)
        return "## Findings" + prefix + normalized

    normalized = re.sub(r"^## Findings([ \t]*\n)(.*?)(?=^## |\Z)", replace, text, flags=re.MULTILINE | re.DOTALL)
    return _normalize_label_headings(normalized)


def append_inspected_files(report_body: str, read_ledger: dict[str, set[int]]) -> str:
    body = _normalize_finding_headings(report_body).strip()
    # Replace any model-written Inspected Files section with a Python-generated one.
    marker = "## Inspected Files"
    if marker in body:
        body = body.split(marker, 1)[0].rstrip()
    files_section = [marker, ""]
    if read_ledger:
        files_section.extend(f"- `{path}`" for path in sorted(read_ledger))
    else:
        files_section.append("- No project files were read through snapshot tools.")
    return body + "\n\n" + "\n".join(files_section) + "\n"


def verify_report(report_path: Path, snapshot_dir: Path, manifest: dict, read_ledger: dict[str, set[int]]) -> tuple[bool, list[str]]:
    errors: list[str] = []
    try:
        text = report_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False, ["Report is missing, unreadable, or not valid UTF-8."]

    text = _normalize_finding_headings(text)
    if not text.strip():
        errors.append("Report is empty.")
    for heading in REQUIRED_HEADINGS:
        if heading not in text.splitlines():
            errors.append(f"Missing required heading: {heading}")

    errors.extend(_check_findings(text, snapshot_dir, manifest))

    citations = list(CITATION_RE.finditer(text))
    # Remove valid citations and reject any remaining bracketed path-like citation.
    scrubbed = CITATION_RE.sub("", text)
    if re.search(r"\[[^\]\n]+:\d+[^\]\n]*\]", scrubbed):
        errors.append("One or more citations do not match the required syntax.")

    allowed = manifest.get("files", {})
    for match in citations:
        rel, start_s, end_s = match.groups()
        start = int(start_s)
        end = int(end_s or start_s)
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts or rel not in allowed:
            errors.append(f"Citation path is not in the task snapshot: {rel}")
            continue
        if start < 1 or end < start:
            errors.append(f"Invalid citation line range: {match.group(0)}")
            continue
        if rel not in read_ledger or not set(range(start, end + 1)).issubset(read_ledger[rel]):
            errors.append(f"Citation lines were not exposed to the model: {match.group(0)}")
            continue
        snap_path = snapshot_dir / rel
        try:
            snapshot_bytes = snap_path.read_bytes()
            line_count = len(snapshot_bytes.decode("utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            errors.append(f"Cited snapshot file is unreadable: {rel}")
            continue
        expected_hash = allowed[rel].get("sha256")
        if expected_hash and hashlib.sha256(snapshot_bytes).hexdigest() != expected_hash:
            errors.append(f"Snapshot integrity check failed for cited file: {rel}")
            continue
        if end > line_count:
            errors.append(f"Citation line range does not exist in snapshot: {match.group(0)}")

    # Verify the Python-generated Inspected Files list matches the read ledger.
    if "## Inspected Files" in text:
        section = text.split("## Inspected Files", 1)[1]
        listed = set(re.findall(r"^- `([^`]+)`\s*$", section, flags=re.MULTILINE))
        if listed != set(read_ledger):
            errors.append("Inspected Files section does not match the snapshot read ledger.")

    return not errors, errors
