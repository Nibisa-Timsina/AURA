"""Python-controlled, explicitly approved edits to existing confirmed files."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import stat
import unicodedata
import uuid
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from rich.markup import escape as escape_rich_markup

from . import settings
from .tools import _secret_content_reason, _secret_name_reason


class EditingError(RuntimeError):
    pass


MAX_DIFF_BYTES = 256 * 1024
MAX_CHANGED_LINES = 200

_FORBIDDEN_DIFF_MARKERS = (
    "--- /dev/null",
    "+++ /dev/null",
    "new file mode",
    "deleted file mode",
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "GIT binary patch",
)
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ISSUED_APPROVALS: set[EditApproval] = set()


@dataclass(frozen=True)
class EditProposal:
    path: str
    unified_diff: str


@dataclass(frozen=True)
class EditApproval:
    path: str
    base_sha256: str
    new_sha256: str
    diff_text: str
    diff_sha256: str
    new_bytes: bytes
    approved: bool = False


@dataclass(frozen=True)
class EditResult:
    path: str
    old_sha256: str
    new_sha256: str
    backup_path: Path


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _relative_path(rel: str) -> Path:
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/") or ":" in rel:
        raise EditingError(f"Invalid file path: {rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise EditingError(f"Invalid file path: {rel!r}")
    return Path(*parts)


def _refuse_symlinks(root: Path, rel: Path) -> None:
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise EditingError(f"Symlink refused: {rel.as_posix()}")


def _split_lf(text: str) -> list[str]:
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _unsafe_content_reason(text: str, original_text: str) -> str | None:
    original_lines = _split_lf(original_text)
    for idx, line in enumerate(_split_lf(text)):
        if line.endswith("\r\n"):
            body = line[:-2]
            if idx >= len(original_lines) or not original_lines[idx].endswith("\r\n"):
                return "new CRLF line ending"
        elif line.endswith("\n"):
            body = line[:-1]
        else:
            body = line
        if "\r" in body:
            return "stray carriage return"
        if _ANSI_RE.search(body) or _CONTROL_RE.search(body):
            return "terminal control code"
        if any(char in {"\u2028", "\u2029"} or unicodedata.category(char) == "Cf" for char in body):
            return "Unicode bidi, separator, or zero-width character"
    return None


def sanitize_display(text: str) -> str:
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _CONTROL_RE.sub("", cleaned)
    return escape_rich_markup(cleaned)


def parse_edit_proposal(model_message: dict) -> EditProposal:
    tool_calls = model_message.get("tool_calls") or []
    if len(tool_calls) != 1:
        raise EditingError("Expected exactly one propose_edit tool call.")
    function = tool_calls[0].get("function") or {}
    if function.get("name") != "propose_edit":
        raise EditingError("Only propose_edit tool calls are allowed.")
    try:
        args = json.loads(function.get("arguments"))
    except (TypeError, ValueError) as exc:
        raise EditingError("Malformed propose_edit arguments.") from exc
    if not isinstance(args, dict) or set(args) != {"path", "unified_diff"}:
        raise EditingError("propose_edit requires exactly path and unified_diff.")
    path, diff = args["path"], args["unified_diff"]
    if not isinstance(path, str) or not isinstance(diff, str):
        raise EditingError("propose_edit arguments must be strings.")
    _relative_path(path)
    return EditProposal(path=path, unified_diff=diff)


def _check_diff_shape(diff_text: str, rel: str) -> None:
    if not diff_text or len(diff_text.encode("utf-8")) > MAX_DIFF_BYTES:
        raise EditingError("Edit diff is empty or too large.")
    for marker in _FORBIDDEN_DIFF_MARKERS:
        if marker in diff_text:
            raise EditingError(f"Forbidden diff operation: {marker.strip()}")
    headers = [line for line in diff_text.splitlines() if line.startswith("--- ") or line.startswith("+++ ")]
    if len(headers) != 2 or headers[0].split("\t", 1)[0] != f"--- a/{rel}" or headers[1].split("\t", 1)[0] != f"+++ b/{rel}":
        raise EditingError("Diff must modify exactly one confirmed file.")
    if not any(line.startswith("@@ ") for line in diff_text.splitlines()):
        raise EditingError("Diff has no hunks.")


def _apply_unified_diff(original_text: str, diff_text: str) -> str:
    original_lines = _split_lf(original_text)
    diff_lines = _split_lf(diff_text)
    result: list[str] = []
    old_index = 0
    changed_lines = 0
    pos = 0
    while pos < len(diff_lines) and not diff_lines[pos].startswith("@@ "):
        pos += 1
    hunk_count = 0
    while pos < len(diff_lines):
        header = diff_lines[pos].rstrip("\n")
        match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", header)
        if match is None:
            raise EditingError("Malformed diff hunk header.")
        old_start = int(match.group(1))
        old_count = int(match.group(2) or 1)
        new_count = int(match.group(4) or 1)
        old_cursor = old_start if old_count == 0 else old_start - 1
        if old_cursor < old_index or old_cursor + old_count > len(original_lines):
            raise EditingError("Diff hunk does not fit the current file.")
        result.extend(original_lines[old_index:old_cursor])
        old_index = old_cursor
        consumed_old = 0
        consumed_new = 0
        pos += 1
        hunk_lines: list[str] = []
        while pos < len(diff_lines) and not diff_lines[pos].startswith("@@ "):
            hunk_lines.append(diff_lines[pos])
            pos += 1
        for idx, line in enumerate(hunk_lines):
            if line.startswith("\\"):
                continue
            prefix = line[:1]
            body = line[1:]
            if idx + 1 < len(hunk_lines) and hunk_lines[idx + 1].startswith("\\ No newline at end of file"):
                body = body.rstrip("\n")
            if prefix == " ":
                if old_index >= len(original_lines) or original_lines[old_index] != body:
                    raise EditingError("Diff context does not match the current file.")
                result.append(body)
                old_index += 1
                consumed_old += 1
                consumed_new += 1
            elif prefix == "-":
                if old_index >= len(original_lines) or original_lines[old_index] != body:
                    raise EditingError("Diff removal does not match the current file.")
                old_index += 1
                consumed_old += 1
                changed_lines += 1
            elif prefix == "+":
                result.append(body)
                consumed_new += 1
                changed_lines += 1
            else:
                raise EditingError("Malformed line inside diff hunk.")
        if consumed_old != old_count or consumed_new != new_count:
            raise EditingError("Diff hunk line counts do not match.")
        hunk_count += 1
    if hunk_count == 0 or changed_lines == 0 or changed_lines > MAX_CHANGED_LINES:
        raise EditingError("Edit has no changes or too many changed lines.")
    result.extend(original_lines[old_index:])
    return "".join(result)


def build_display_diff(original_bytes: bytes, new_bytes: bytes, rel: str) -> str:
    old_lines = original_bytes.decode("utf-8").splitlines(keepends=True)
    new_lines = new_bytes.decode("utf-8").splitlines(keepends=True)
    formatted: list[str] = []
    for line in difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}"):
        if line.startswith(("--- ", "+++ ", "@@ ")):
            formatted.append(line.rstrip("\n") + "\n")
        elif line[:1] in {"+", "-", " "} and not line.endswith("\n"):
            formatted.append(line + "\n")
            formatted.append("\\ No newline at end of file\n")
        else:
            formatted.append(line)
    return sanitize_display("".join(formatted))


def _validate_target(project_root: Path, manifest: dict, snapshot_dir: Path, rel_path: Path) -> Path:
    rel = rel_path.as_posix()
    if rel not in manifest.get("files", {}):
        raise EditingError(f"Path is not a confirmed snapshot file: {rel}")
    reason = _secret_name_reason(rel_path)
    if reason is not None:
        raise EditingError(f"Secret filename refused: {rel}: {reason}")
    root = Path(project_root).resolve(strict=True)
    snapshot = Path(snapshot_dir).resolve(strict=True)
    _refuse_symlinks(snapshot, rel_path)
    snap_file = snapshot / rel_path
    if not snap_file.is_file():
        raise EditingError(f"Confirmed snapshot file is missing: {rel}")
    snapshot_bytes = snap_file.read_bytes()
    if len(snapshot_bytes) > settings.MAX_FILE_BYTES:
        raise EditingError("Confirmed snapshot file exceeds the configured size limit.")
    target = root / rel_path
    if not _is_within(target, root):
        raise EditingError(f"Path is outside the project: {rel}")
    _refuse_symlinks(root, rel_path)
    if not target.is_file() or target.is_symlink():
        raise EditingError(f"Target is not an existing regular file: {rel}")
    if target.read_bytes() != snapshot_bytes:
        raise EditingError("File differs from its confirmed snapshot.")
    return target


def prepare_edit(project_root: Path, manifest: dict, snapshot_dir: Path, proposal: EditProposal) -> EditApproval:
    rel = _relative_path(proposal.path)
    _check_diff_shape(proposal.unified_diff, rel.as_posix())
    target = _validate_target(project_root, manifest, snapshot_dir, rel)
    original = target.read_bytes()
    if len(original) > settings.MAX_FILE_BYTES:
        raise EditingError("Existing file exceeds the configured size limit.")
    try:
        original_text = original.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EditingError("Only UTF-8 text files can be edited.") from exc
    reason = _secret_content_reason(original_text, rel.as_posix())
    if reason is not None:
        raise EditingError(f"Existing file contains secret-like content: {reason}")
    new_text = _apply_unified_diff(original_text, proposal.unified_diff)
    new_bytes = new_text.encode("utf-8")
    if len(new_bytes) > settings.MAX_FILE_BYTES:
        raise EditingError("Proposed file exceeds the configured size limit.")
    reason = _secret_content_reason(new_text, rel.as_posix())
    if reason is not None:
        raise EditingError(f"Proposed edit contains secret-like content: {reason}")
    reason = _unsafe_content_reason(new_text, original_text)
    if reason is not None:
        raise EditingError(f"Unsafe characters refused in proposed content: {reason}")
    diff_text = build_display_diff(original, new_bytes, rel.as_posix())
    return EditApproval(
        path=rel.as_posix(),
        base_sha256=_sha256(original),
        new_sha256=_sha256(new_bytes),
        diff_text=diff_text,
        diff_sha256=_sha256(diff_text.encode("utf-8")),
        new_bytes=new_bytes,
    )


def approve_edit(approval: EditApproval, typed_confirmation: str) -> EditApproval:
    if approval.approved or approval in _ISSUED_APPROVALS:
        raise EditingError("This exact diff has already been approved.")
    if typed_confirmation != "YES":
        raise EditingError("Edit not approved: exact YES confirmation required.")
    issued = replace(approval, approved=True)
    _ISSUED_APPROVALS.add(issued)
    return issued


def apply_edit(
    project_root: Path,
    manifest: dict,
    snapshot_dir: Path,
    approval: EditApproval,
    backup_dir: Path,
) -> EditResult:
    if not approval.approved or approval not in _ISSUED_APPROVALS:
        raise EditingError("Approval was not issued by approve_edit.")
    rel = _relative_path(approval.path)
    root = Path(project_root).resolve(strict=True)
    target = root / rel
    if not _is_within(target, root):
        raise EditingError(f"Path is outside the project: {rel}")
    _refuse_symlinks(root, rel)
    if not target.is_file() or target.is_symlink():
        raise EditingError(f"Target is not an existing regular file: {rel}")
    try:
        current = target.read_bytes()
    except OSError as exc:
        raise EditingError("File changed after approval.") from exc
    if _sha256(current) != approval.base_sha256:
        raise EditingError("File changed after approval.")
    target = _validate_target(project_root, manifest, snapshot_dir, rel)
    try:
        backup_root = Path(backup_dir).resolve()
    except OSError as exc:
        raise EditingError("Backup directory is invalid.") from exc
    if backup_root == root or _is_within(backup_root, root) or _is_within(root, backup_root):
        raise EditingError("Backup directory must be outside the project.")
    if len(current) > settings.MAX_FILE_BYTES or len(approval.new_bytes) > settings.MAX_FILE_BYTES:
        raise EditingError("File exceeds the configured size limit.")
    current_reason = _secret_content_reason(current.decode("utf-8", errors="replace"), rel.as_posix())
    new_reason = _secret_content_reason(approval.new_bytes.decode("utf-8", errors="replace"), rel.as_posix())
    if current_reason is not None or new_reason is not None:
        raise EditingError("Secret-like content refused before writing.")
    if _unsafe_content_reason(approval.new_bytes.decode("utf-8"), current.decode("utf-8")) is not None:
        raise EditingError("Unsafe characters refused before writing.")
    if build_display_diff(current, approval.new_bytes, rel.as_posix()) != approval.diff_text:
        raise EditingError("Approved diff no longer matches the file.")
    _ISSUED_APPROVALS.discard(approval)

    original_mode = stat.S_IMODE(target.stat().st_mode)
    backup_root.mkdir(parents=True, exist_ok=True)
    backup_path = backup_root / f"{uuid.uuid4().hex}-{rel.name}.bak"
    backup_path.write_bytes(current)
    os.chmod(backup_path, original_mode)

    temp_path = target.parent / f".aura-edit-{uuid.uuid4().hex}.tmp"
    try:
        temp_path.write_bytes(approval.new_bytes)
        os.chmod(temp_path, original_mode)
        os.replace(temp_path, target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return EditResult(
        path=rel.as_posix(),
        old_sha256=approval.base_sha256,
        new_sha256=_sha256(approval.new_bytes),
        backup_path=backup_path,
    )
