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
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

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


@dataclass(frozen=True)
class UndoResult:
    target_path: Path
    backup_path: Path
    restored_sha256: str


@dataclass(frozen=True)
class UndoPreview:
    target_path: Path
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
    return _CONTROL_RE.sub("", cleaned)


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
        # The @@ counts (and start) are advisory only: counts are recomputed
        # from the hunk body below, and the hunk is located by exact,
        # unique matching of its context/removed lines.
        header_old_start = int(match.group(1))
        header_old_count = int(match.group(2) or 1)
        pos += 1
        hunk_lines: list[str] = []
        while pos < len(diff_lines) and not diff_lines[pos].startswith("@@ "):
            hunk_lines.append(diff_lines[pos])
            pos += 1

        old_sequence: list[str] = []
        new_sequence: list[str] = []
        hunk_changed = 0
        for idx, line in enumerate(hunk_lines):
            if line.startswith("\\"):
                continue
            prefix = line[:1]
            body = line[1:]
            if idx + 1 < len(hunk_lines) and hunk_lines[idx + 1].startswith("\\ No newline at end of file"):
                body = body.rstrip("\n")
            if prefix == " ":
                old_sequence.append(body)
                new_sequence.append(body)
            elif prefix == "-":
                old_sequence.append(body)
                hunk_changed += 1
            elif prefix == "+":
                new_sequence.append(body)
                hunk_changed += 1
            else:
                raise EditingError("Malformed line inside diff hunk.")
        changed_lines += hunk_changed

        if old_sequence:
            matches = [
                start
                for start in range(old_index, len(original_lines) - len(old_sequence) + 1)
                if original_lines[start:start + len(old_sequence)] == old_sequence
            ]
            if not matches:
                raise EditingError("Diff context or removed lines do not match the current file exactly.")
            if len(matches) > 1:
                raise EditingError("Diff hunk is ambiguous: context matches multiple places in the current file.")
            match_index = matches[0]
        else:
            # Pure insertion (no context/removed lines to match): fall back
            # to the header's insertion point, bounds-checked.
            match_index = header_old_start if header_old_count == 0 else header_old_start - 1
            if match_index < old_index or match_index > len(original_lines):
                raise EditingError("Diff hunk does not fit the current file.")

        result.extend(original_lines[old_index:match_index])
        result.extend(new_sequence)
        old_index = match_index + len(old_sequence)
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
    *,
    backup_path: Path | None = None,
    on_journal: Callable[[str], None] | None = None,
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
    chosen_backup = Path(backup_path) if backup_path is not None else backup_root / f"{uuid.uuid4().hex}-{rel.name}.bak"
    if not chosen_backup.is_absolute() or not _is_within(chosen_backup, backup_root) or not chosen_backup.name.endswith(".bak"):
        raise EditingError("Backup path must be an absolute .bak inside BACKUPS_DIR.")
    chosen_backup.write_bytes(current)
    os.chmod(chosen_backup, original_mode)
    if on_journal is not None:
        on_journal("backup_written")

    temp_path = target.parent / f".aura-edit-{uuid.uuid4().hex}.tmp"
    try:
        temp_path.write_bytes(approval.new_bytes)
        os.chmod(temp_path, original_mode)
        os.replace(temp_path, target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    if on_journal is not None:
        on_journal("target_replaced")
    return EditResult(
        path=rel.as_posix(),
        old_sha256=approval.base_sha256,
        new_sha256=_sha256(approval.new_bytes),
        backup_path=chosen_backup,
    )


def _resolve_backup_in_dir(backup_path: Path | str, backups_dir: Path | None = None) -> tuple[Path, Path]:
    text = str(backup_path)
    if not text:
        raise EditingError("Backup path is empty.")
    backups_base = Path(backups_dir) if backups_dir is not None else settings.BACKUPS_DIR
    if not backups_base.is_dir():
        raise EditingError("Backups directory does not exist.")
    backups_root = backups_base.resolve(strict=True)
    raw_backup = Path(text)
    if raw_backup.is_symlink():
        raise EditingError("Symlink backup refused.")
    if raw_backup.is_absolute():
        if _is_within(raw_backup, backups_base):
            _refuse_symlinks(backups_base, raw_backup.relative_to(backups_base))
        elif _is_within(raw_backup, backups_root):
            _refuse_symlinks(backups_root, raw_backup.relative_to(backups_root))
        else:
            raise EditingError("Backup must be inside BACKUPS_DIR.")
    else:
        if any(part == ".." for part in raw_backup.parts):
            raise EditingError("Backup must be inside BACKUPS_DIR.")
        _refuse_symlinks(backups_root, raw_backup)
        raw_backup = backups_root / raw_backup
    try:
        resolved_backup = raw_backup.resolve(strict=True)
    except OSError as exc:
        raise EditingError("Backup file does not exist.") from exc
    if resolved_backup == backups_root or not _is_within(resolved_backup, backups_root):
        raise EditingError("Backup must be inside BACKUPS_DIR.")
    if not resolved_backup.is_file():
        raise EditingError("Backup is not a regular file.")
    return backups_root, resolved_backup


def record_undo(edit_result: EditResult, target_path: Path, *, backups_dir: Path | None = None) -> Path:
    backups_root, resolved_backup = _resolve_backup_in_dir(edit_result.backup_path, backups_dir=backups_dir)
    raw_target = Path(target_path)
    if raw_target.is_symlink():
        raise EditingError("Target path cannot be a symlink.")
    resolved_target = raw_target.resolve(strict=True)
    if not resolved_target.is_file():
        raise EditingError("Target path is not a regular file.")
    original_mode = stat.S_IMODE(resolved_backup.stat().st_mode)
    sidecar = resolved_backup.with_name(resolved_backup.name + ".undo.json")
    if sidecar.is_symlink() or not _is_within(sidecar, backups_root):
        raise EditingError("Undo record path is invalid.")
    payload = {
        "target_path": str(resolved_target),
        "backup_path": str(resolved_backup),
        "old_sha256": edit_result.old_sha256,
        "new_sha256": edit_result.new_sha256,
        "mode": original_mode,
    }
    temp_path = sidecar.parent / f".aura-undo-meta-{uuid.uuid4().hex}.tmp"
    try:
        temp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, sidecar)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return sidecar


def list_backups(*, backups_dir: Path | None = None) -> set[Path]:
    base = Path(backups_dir) if backups_dir is not None else settings.BACKUPS_DIR
    if not base.is_dir():
        return set()
    root = base.resolve(strict=True)
    return {
        path
        for path in root.iterdir()
        if path.is_file() and not path.is_symlink() and path.name.endswith(".bak")
    }


def _read_undo_record(resolved_backup: Path, backups_root: Path) -> dict:
    sidecar = resolved_backup.with_name(resolved_backup.name + ".undo.json")
    if sidecar.is_symlink() or not sidecar.is_file():
        raise EditingError("Undo record is missing or is a symlink.")
    resolved_sidecar = sidecar.resolve(strict=True)
    if not _is_within(resolved_sidecar, backups_root):
        raise EditingError("Undo record must be inside BACKUPS_DIR.")
    try:
        record = json.loads(resolved_sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EditingError("Undo record is unreadable or malformed.") from exc
    expected_keys = {"target_path", "backup_path", "old_sha256", "new_sha256", "mode"}
    if not isinstance(record, dict) or set(record) != expected_keys:
        raise EditingError("Undo record schema is invalid.")
    if (
        not all(isinstance(record[k], str) for k in ("target_path", "backup_path", "old_sha256", "new_sha256"))
        or not isinstance(record["mode"], int)
        or not (0 <= record["mode"] <= 0o777)
    ):
        raise EditingError("Undo record field types are invalid.")
    if Path(record["backup_path"]) != resolved_backup:
        raise EditingError("Undo record does not match the backup path.")
    return {
        "target_path": Path(record["target_path"]),
        "old_sha256": record["old_sha256"],
        "new_sha256": record["new_sha256"],
        "mode": record["mode"],
    }


def preview_undo(backup_path: Path | str, *, backups_dir: Path | None = None) -> UndoPreview:
    backups_root, resolved_backup = _resolve_backup_in_dir(backup_path, backups_dir=backups_dir)
    record = _read_undo_record(resolved_backup, backups_root)
    return UndoPreview(target_path=record["target_path"], backup_path=resolved_backup)


def undo_edit(
    backup_path: Path | str,
    typed_confirmation: str,
    *,
    backups_dir: Path | None = None,
    on_journal: Callable[[str], None] | None = None,
) -> UndoResult:
    if typed_confirmation != "YES":
        raise EditingError("Undo not approved: exact YES confirmation required.")
    backups_root, resolved_backup = _resolve_backup_in_dir(backup_path, backups_dir=backups_dir)
    record = _read_undo_record(resolved_backup, backups_root)
    backup_bytes = resolved_backup.read_bytes()
    if len(backup_bytes) > settings.MAX_FILE_BYTES:
        raise EditingError("Backup file exceeds the configured size limit.")
    if _sha256(backup_bytes) != record["old_sha256"]:
        raise EditingError("Backup hash does not match the recorded old hash.")

    raw_target = record["target_path"]
    if not raw_target.is_absolute() or raw_target.is_symlink():
        raise EditingError("Undo target path is invalid or is a symlink.")
    try:
        resolved_target = raw_target.resolve(strict=True)
    except OSError as exc:
        raise EditingError("Undo target file does not exist.") from exc
    if resolved_target != raw_target or not resolved_target.is_file():
        raise EditingError("Undo target is not the original regular file.")
    if _is_within(resolved_target, backups_root) or _is_within(backups_root, resolved_target):
        raise EditingError("Undo target overlaps BACKUPS_DIR.")
    current = resolved_target.read_bytes()
    if _sha256(current) != record["new_sha256"]:
        raise EditingError("File changed since the edit; undo refused.")

    temp_path = resolved_target.parent / f".aura-undo-{uuid.uuid4().hex}.tmp"
    try:
        temp_path.write_bytes(backup_bytes)
        os.chmod(temp_path, record["mode"])
        os.replace(temp_path, resolved_target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    if on_journal is not None:
        on_journal("target_replaced")
    return UndoResult(
        target_path=resolved_target,
        backup_path=resolved_backup,
        restored_sha256=record["old_sha256"],
    )
