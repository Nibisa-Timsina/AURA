"""Python-controlled project discovery, screening, snapshots, and tools.

This module deliberately never reads environment variables or API keys.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from . import settings

SECRET_CONTENT_PATTERNS = [
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    # A secret-like name (with any prefix or suffix, quoted or not) given a literal string.
    re.compile(r"""(?i)(?:api[_-]?key|secret|token|password|passwd|private[_-]?key)[A-Za-z0-9_-]*["']?\]?\s*(?::\s*str\s*)?[:=]\s*[rbf]?["'][^"'\n]{8,}["']"""),
    re.compile(r"(?i)\bpostgres(?:ql)?://[^\s:@]+:[^\s@]+@"),
    re.compile(r"(?i)\bmysql://[^\s:@]+:[^\s@]+@"),
]


@dataclass(frozen=True)
class FileCandidate:
    relative_path: str
    size_bytes: int
    included: bool
    reason: str
    sha256: str | None = None


@dataclass
class ScanResult:
    project_root: Path
    included: list[FileCandidate]
    excluded: list[FileCandidate]


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def authorize_project_path(path_text: str, approved_roots: Iterable[Path] | None = None) -> tuple[Path, bool]:
    """Resolve a project path and return (path, inside_configured_root).

    This function does not prompt. The CLI must obtain explicit confirmation
    when the returned boolean is False.
    """
    candidate = Path(path_text).expanduser().resolve(strict=True)
    if not candidate.is_dir():
        raise ValueError("The selected project path is not a directory.")
    roots = approved_roots if approved_roots is not None else settings.APPROVED_ROOTS
    resolved_roots = [Path(root).expanduser().resolve() for root in roots]
    return candidate, any(_is_within(candidate, root) for root in resolved_roots)


def _secret_name_reason(path: Path) -> str | None:
    lowered = path.name.lower()
    lowered_path = "/".join(part.lower() for part in path.parts)
    if lowered == ".env" or lowered.startswith(".env.") or any(part == ".env" or part.startswith(".env.") for part in path.parts):
        return "secret/configuration filename"
    # Match whole words, so tokenizer.py is not mistaken for a token file.
    words = set(re.split(r"[^a-z0-9]+", lowered_path))
    words |= {word[:-1] for word in words if word.endswith("s")}
    if words & settings.SECRET_NAME_PARTS or "id_rsa" in lowered or "id_ed25519" in lowered:
        return "filename suggests secret material"
    if path.suffix.lower() in {".pem", ".key", ".p12", ".pfx", ".keystore"}:
        return "key or certificate file"
    return None


def _looks_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


# In configuration-style files, values are often unquoted.
UNQUOTED_SECRET = re.compile(
    r"(?im)^\s*(?:export\s+)?[\w.-]*(?:api[_-]?key|secret|token|password|passwd)[\w.-]*\s*[:=]\s*[^\s\"']{8,}"
)
CONFIG_SUFFIXES = {".ini", ".cfg", ".toml", ".yaml", ".yml", ".sh", ".txt", ".md", ".rst"}


def _secret_content_reason(text: str, name: str = "") -> str | None:
    patterns = list(SECRET_CONTENT_PATTERNS)
    if Path(name).suffix.lower() in CONFIG_SUFFIXES:
        patterns.append(UNQUOTED_SECRET)
    for pattern in patterns:
        if pattern.search(text):
            return "content matched a secret-detection rule"
    return None


def scan_project(project_root: Path) -> ScanResult:
    """List and screen files locally; never sends names or contents to a model."""
    root = Path(project_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Project root must be a directory.")

    included: list[FileCandidate] = []
    excluded: list[FileCandidate] = []

    for path in sorted(root.rglob("*")):
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if any(part in settings.IGNORED_DIR_NAMES for part in rel.parts):
            continue
        if path.is_dir() and not path.is_symlink():
            continue
        rel_text = rel.as_posix()

        if path.is_symlink():
            try:
                resolved = path.resolve(strict=True)
            except (OSError, RuntimeError):
                excluded.append(FileCandidate(rel_text, 0, False, "broken or unresolvable symlink"))
                continue
            if not _is_within(resolved, root):
                excluded.append(FileCandidate(rel_text, 0, False, "symlink resolves outside project root"))
                continue
            if not resolved.is_file():
                excluded.append(FileCandidate(rel_text, 0, False, "symlink target is not a regular file"))
                continue
            file_to_read = resolved
        else:
            file_to_read = path

        if not file_to_read.is_file():
            continue
        name_reason = _secret_name_reason(rel)
        if path.is_symlink():
            name_reason = name_reason or _secret_name_reason(file_to_read.relative_to(root))
        if name_reason:
            try:
                size = file_to_read.stat().st_size
            except OSError:
                size = 0
            excluded.append(FileCandidate(rel_text, size, False, name_reason))
            continue

        if path.name not in settings.ALLOWED_SPECIAL_NAMES and path.suffix.lower() not in settings.ALLOWED_TEXT_SUFFIXES:
            excluded.append(FileCandidate(rel_text, 0, False, "file type not in text-inspection allowlist"))
            continue

        try:
            size_before_read = file_to_read.stat().st_size
        except OSError:
            excluded.append(FileCandidate(rel_text, 0, False, "file could not be inspected"))
            continue
        if size_before_read > settings.MAX_FILE_BYTES:
            excluded.append(FileCandidate(rel_text, size_before_read, False, "exceeds 100 KB per-file limit"))
            continue
        try:
            data = file_to_read.read_bytes()
        except OSError:
            excluded.append(FileCandidate(rel_text, 0, False, "file could not be read"))
            continue

        if len(data) > settings.MAX_FILE_BYTES:
            excluded.append(FileCandidate(rel_text, len(data), False, "exceeds 100 KB per-file limit"))
            continue
        if not _looks_text(data):
            excluded.append(FileCandidate(rel_text, len(data), False, "binary or non-UTF-8 content"))
            continue

        text = data.decode("utf-8")
        content_reason = _secret_content_reason(text, file_to_read.name)
        if content_reason:
            excluded.append(FileCandidate(rel_text, len(data), False, content_reason))
            continue

        digest = hashlib.sha256(data).hexdigest()
        included.append(FileCandidate(rel_text, len(data), True, "eligible text file", digest))

    return ScanResult(root, included, excluded)


def create_snapshot(scan: ScanResult, selected_paths: list[str]) -> tuple[str, Path, dict]:
    """Copy only user-confirmed files into a task-specific snapshot."""
    selected = set(selected_paths)
    available = {item.relative_path: item for item in scan.included}
    if not selected:
        raise ValueError("No files were selected for the snapshot.")
    unknown = selected - set(available)
    if unknown:
        raise ValueError("The selected file list changed or contains unapproved paths.")

    task_id = uuid.uuid4().hex
    snapshot_dir = settings.SNAPSHOTS_DIR / task_id
    snapshot_dir.mkdir(parents=True, exist_ok=False)
    manifest_files = {}

    try:
        for relative in sorted(selected):
            source = scan.project_root / relative
            resolved = source.resolve(strict=True)
            if not _is_within(resolved, scan.project_root) or not resolved.is_file():
                raise ValueError(f"Snapshot source is no longer within the project: {relative}")
            data = resolved.read_bytes()
            if len(data) > settings.MAX_FILE_BYTES or _secret_content_reason(data.decode("utf-8", errors="replace"), resolved.name):
                raise ValueError(f"A selected file changed or failed screening: {relative}")
            expected = available[relative].sha256
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError(f"A selected file changed after confirmation: {relative}")
            destination = snapshot_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            destination.chmod(0o444)
            manifest_files[relative] = {
                "sha256": expected,
                "size_bytes": len(data),
                "line_count": len(data.decode("utf-8").splitlines()),
            }
        manifest = {"task_id": task_id, "project_root_label": scan.project_root.name, "files": manifest_files}
        manifest_path = snapshot_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        manifest_path.chmod(0o444)
        return task_id, snapshot_dir, manifest
    except Exception:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        raise


def read_snapshot_files(snapshot_dir: Path, manifest: dict, paths: list[str]) -> tuple[str, dict[str, set[int]]]:
    """Read multiple confirmed snapshot files in one tool call, with line numbers."""
    if not paths:
        raise ValueError("At least one snapshot path is required.")
    chunks: list[str] = []
    ledger: dict[str, set[int]] = {}
    allowed = manifest["files"]
    for relative in paths:
        if relative not in allowed or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ValueError(f"Path is not in the confirmed snapshot: {relative}")
        file_path = snapshot_dir / relative
        resolved = file_path.resolve(strict=True)
        if not _is_within(resolved, snapshot_dir.resolve()):
            raise ValueError(f"Snapshot path escaped its root: {relative}")
        data = file_path.read_bytes()
        expected_hash = allowed[relative].get("sha256")
        if expected_hash and hashlib.sha256(data).hexdigest() != expected_hash:
            raise ValueError(f"Snapshot integrity check failed: {relative}")
        lines = data.decode("utf-8").splitlines()
        chunks.append(f"FILE: {relative}\n" + "\n".join(f"{i}: {line}" for i, line in enumerate(lines, 1)))
        ledger[relative] = set(range(1, len(lines) + 1))
    return "\n\n".join(chunks), ledger


def format_candidate_list(scan: ScanResult) -> str:
    lines = ["FILES PROPOSED FOR MODEL REVIEW:"]
    lines.extend(f"  [INCLUDE] {item.relative_path} ({item.size_bytes} bytes)" for item in scan.included)
    lines.append("\nFILES EXCLUDED:")
    lines.extend(f"  [EXCLUDE] {item.relative_path} — {item.reason}" for item in scan.excluded)
    if not scan.included:
        lines.append("  (no eligible files)")
    return "\n".join(lines)
