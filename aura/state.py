"""Owner-only SQLite task state and crash-safe resume invariants for AURA."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import settings
from .editing import sanitize_display
from .tools import _secret_content_reason, _secret_name_reason

SCHEMA_VERSION = 1
LOCK_SCOPES = frozenset({"edit", "test", "undo", "resume"})

_TASK_MODES = frozenset({"analyze", "edit", "test"})
_TASK_STATUSES = frozenset({"confirmed", "running", "paused", "completed", "failed", "aborted"})
_UNFINISHED_STATUSES = frozenset({"confirmed", "running", "paused"})
_STEP_KINDS = frozenset({
    "confirmation", "resume_confirmation", "reservation", "tool_call",
    "approval_issued", "approval_consumed", "approval_revoked",
    "write_journal", "write_resolved", "test_outcome", "note",
})
_APPROVAL_KINDS = frozenset({"edit", "test", "undo"})
_APPROVAL_STATUSES = frozenset({"issued", "consumed", "revoked"})
_JOURNAL_KINDS = frozenset({"edit", "undo"})
_JOURNAL_STATES = frozenset({"planned", "backup_written", "target_replaced", "undo_recorded", "resolved"})
_ACTIVE_JOURNAL_STATES = frozenset({"planned", "backup_written", "target_replaced", "undo_recorded"})
_JOURNAL_TRANSITIONS = {
    "planned": frozenset({"backup_written", "resolved"}),
    "backup_written": frozenset({"target_replaced", "resolved"}),
    "target_replaced": frozenset({"undo_recorded", "resolved"}),
    "undo_recorded": frozenset({"resolved"}),
    "resolved": frozenset(),
}

_TABLE_COLUMNS = {
    "tasks": (
        "task_id", "mode", "task_label", "project_root", "status",
        "included_hashes_json", "excluded_paths_json", "tool_calls_used",
        "tokens_used", "active_seconds", "created_at", "updated_at", "schema_version",
    ),
    "steps": (
        "step_id", "task_id", "seq", "kind", "label", "detail_json",
        "tokens_delta", "tool_call_delta", "created_at",
    ),
    "approvals": (
        "approval_id", "task_id", "kind", "action_hash", "status", "created_at", "consumed_at",
    ),
    "write_journal": (
        "journal_id", "task_id", "approval_id", "kind", "target_path", "backup_path",
        "base_sha256", "new_sha256", "mode", "state", "created_at", "updated_at",
    ),
}
_MAX_ROWS = {"tasks": 1000, "steps": 100_000, "approvals": 10_000, "write_journal": 10_000}
MAX_TEXT_CHARS = 2_000
MAX_JSON_CHARS = 64 * 1024
MAX_JSON_ENTRIES = 2_000
MAX_CONFIRMED_FILES = 2_000
MAX_JSON_NODES = 2 * MAX_CONFIRMED_FILES + 100
MAX_TEMP_FILES = 100

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_TEMP_NAME = re.compile(r"^\.aura-(edit|undo)-[0-9a-f]{32}\.tmp$")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    task_label TEXT NOT NULL,
    project_root TEXT NOT NULL,
    status TEXT NOT NULL,
    included_hashes_json TEXT NOT NULL,
    excluded_paths_json TEXT NOT NULL,
    tool_calls_used INTEGER NOT NULL,
    tokens_used INTEGER NOT NULL,
    active_seconds INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    schema_version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    step_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    tokens_delta INTEGER NOT NULL,
    tool_call_delta INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(task_id, seq)
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    kind TEXT NOT NULL,
    action_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS approvals_one_issued_per_kind
    ON approvals(task_id, kind) WHERE status = 'issued';
CREATE TABLE IF NOT EXISTS write_journal (
    journal_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    approval_id TEXT NOT NULL UNIQUE REFERENCES approvals(approval_id),
    kind TEXT NOT NULL,
    target_path TEXT NOT NULL,
    backup_path TEXT NOT NULL,
    base_sha256 TEXT NOT NULL,
    new_sha256 TEXT NOT NULL,
    mode INTEGER NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_ACTIVE_LOCK: dict[str, str] = {}
_RESUME_PLANNED: set[str] = set()


class StateError(RuntimeError):
    pass


class StateValidationError(StateError):
    pass


class StateLockBusy(StateError):
    pass


class StateLimitError(StateError):
    pass


class ConfirmationChangedError(StateError):
    pass


class JournalError(StateError):
    pass


@dataclass(frozen=True)
class ConfirmedState:
    project_root: Path
    included_hashes: dict[str, str]
    excluded_paths: tuple[str, ...]


@dataclass(frozen=True)
class TaskState:
    task_id: str
    mode: str
    task_label: str
    project_root: str
    status: str
    included_hashes: dict[str, str]
    excluded_paths: tuple[str, ...]
    tool_calls_used: int
    tokens_used: int
    active_seconds: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    task_id: str
    estimated_tokens: int
    tokens_used_after: int
    tool_calls_used: int


@dataclass(frozen=True)
class JournalInspection:
    journal_id: str
    kind: str
    target_path: str
    backup_path: Path
    base_sha256: str
    new_sha256: str
    applied: bool
    expected_target_sha256: str
    needs_undo_record: bool
    leftover_temp_files: tuple[str, ...]


@dataclass(frozen=True)
class ResumePlan:
    task_id: str
    mode: str
    needs_fresh_confirmation: bool
    ask_model_again: bool
    effective_included_hashes: dict[str, str]
    excluded_paths: tuple[str, ...]
    journal: JournalInspection | None
    leftover_temp_files: tuple[str, ...]
    tokens_used: int
    tool_calls_used: int
    active_seconds: int
    pending_reservations: int


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _screen_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT_CHARS:
        raise StateValidationError(f"Invalid or oversized state text: {label}")
    if sanitize_display(value) != value:
        raise StateValidationError(f"Control characters refused in state text: {label}")
    if settings.API_KEY_ENV in value:
        raise StateValidationError(f"Credential reference refused in state text: {label}")
    reason = _secret_content_reason(value, "state.txt")
    if reason is not None:
        raise StateValidationError(f"Secret-like content refused in state text: {label}: {reason}")
    return value


def _validate_sha(value: object, label: str) -> str:
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        raise StateValidationError(f"Invalid SHA-256 in {label}.")
    return value


def _validate_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not _HEX32.fullmatch(value):
        raise StateValidationError(f"Invalid identifier in {label}.")
    return value


def _validate_timestamp(value: object, label: str) -> str:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise StateValidationError(f"Invalid timestamp in {label}.")
    return value


def _validate_int(value: object, label: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > maximum:
        raise StateValidationError(f"Invalid integer in {label}.")
    return value


def _validate_relative(rel: object, label: str) -> Path:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or rel.startswith("/") or ":" in rel:
        raise StateValidationError(f"Invalid relative path in {label}: {rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise StateValidationError(f"Invalid relative path in {label}: {rel!r}")
    rel_path = Path(*parts)
    reason = _secret_name_reason(rel_path)
    if reason == "filename suggests secret material" and rel_path.suffix.lower() in {".py", ".pyi"}:
        reason = None
    if reason is not None:
        raise StateValidationError(f"Secret filename refused in {label}: {rel}")
    return rel_path


def _check_json_node(node: object, label: str, counter: list[int]) -> None:
    counter[0] += 1
    if counter[0] > MAX_JSON_NODES:
        raise StateValidationError(f"State detail has too many entries: {label}")
    if isinstance(node, dict):
        if len(node) > MAX_JSON_ENTRIES:
            raise StateValidationError(f"State detail has too many entries: {label}")
        for key, value in node.items():
            _screen_text(key, label)
            _check_json_node(value, label, counter)
    elif isinstance(node, list):
        if len(node) > MAX_JSON_ENTRIES:
            raise StateValidationError(f"State detail has too many entries: {label}")
        for value in node:
            _check_json_node(value, label, counter)
    elif isinstance(node, str):
        _screen_text(node, label)
    elif node is None or isinstance(node, (int, bool)):
        return
    else:
        raise StateValidationError(f"Unsupported JSON value in {label}.")


def _validate_detail_json(text: object, label: str) -> dict:
    if not isinstance(text, str) or not text or len(text) > MAX_JSON_CHARS:
        raise StateValidationError(f"Invalid or oversized JSON in {label}.")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise StateValidationError(f"Malformed JSON in {label}.") from exc
    if not isinstance(data, dict):
        raise StateValidationError(f"State detail must be a JSON object: {label}")
    _check_json_node(data, label, [0])
    return data


def _encode_json(data: dict, label: str) -> str:
    text = json.dumps(data, separators=(",", ":"), sort_keys=True)
    _validate_detail_json(text, label)
    return text


def _validate_included_hashes(text: object) -> dict[str, str]:
    data = _validate_detail_json(text, "included_hashes_json")
    if len(data) > MAX_CONFIRMED_FILES:
        raise StateValidationError("Too many confirmed files in task state.")
    for rel, digest in data.items():
        _validate_relative(rel, "included_hashes_json")
        _validate_sha(digest, "included_hashes_json")
    return dict(data)


def _validate_excluded_paths(text: object) -> tuple[str, ...]:
    if not isinstance(text, str) or not text or len(text) > MAX_JSON_CHARS:
        raise StateValidationError("Invalid excluded_paths_json.")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise StateValidationError("Malformed excluded_paths_json.") from exc
    if not isinstance(data, list) or len(data) > MAX_CONFIRMED_FILES or len(set(data)) != len(data):
        raise StateValidationError("Invalid excluded_paths_json list.")
    for rel in data:
        _validate_relative(rel, "excluded_paths_json")
    return tuple(sorted(data))


def _validate_task_row(row: sqlite3.Row) -> TaskState:
    task_id = _validate_id(row["task_id"], "task_id")
    mode = row["mode"]
    status = row["status"]
    if mode not in _TASK_MODES or status not in _TASK_STATUSES:
        raise StateValidationError("Invalid task mode or status.")
    if row["schema_version"] != SCHEMA_VERSION:
        raise StateValidationError("Unsupported task schema version.")
    project_root = _screen_text(row["project_root"], "project_root")
    if not Path(project_root).is_absolute():
        raise StateValidationError("Task project_root must be absolute.")
    return TaskState(
        task_id=task_id,
        mode=mode,
        task_label=_screen_text(row["task_label"], "task_label"),
        project_root=project_root,
        status=status,
        included_hashes=_validate_included_hashes(row["included_hashes_json"]),
        excluded_paths=_validate_excluded_paths(row["excluded_paths_json"]),
        tool_calls_used=_validate_int(row["tool_calls_used"], "tool_calls_used", settings.MAX_TOOL_CALLS),
        tokens_used=_validate_int(row["tokens_used"], "tokens_used", settings.MAX_TASK_TOKENS),
        active_seconds=_validate_int(row["active_seconds"], "active_seconds", settings.MAX_TASK_SECONDS),
        created_at=_validate_timestamp(row["created_at"], "created_at"),
        updated_at=_validate_timestamp(row["updated_at"], "updated_at"),
    )


def _validate_step_row(row: sqlite3.Row) -> None:
    _validate_int(row["step_id"], "step_id", 2**62)
    _validate_id(row["task_id"], "task_id")
    _validate_int(row["seq"], "seq", 1_000_000)
    if row["kind"] not in _STEP_KINDS:
        raise StateValidationError("Invalid step kind.")
    _screen_text(row["label"], "step.label")
    _validate_detail_json(row["detail_json"], "step.detail_json")
    _validate_int(row["tokens_delta"], "step.tokens_delta", settings.MAX_TASK_TOKENS)
    _validate_int(row["tool_call_delta"], "step.tool_call_delta", settings.MAX_TOOL_CALLS)
    _validate_timestamp(row["created_at"], "step.created_at")


def _validate_approval_row(row: sqlite3.Row) -> None:
    _validate_id(row["approval_id"], "approval_id")
    _validate_id(row["task_id"], "task_id")
    if row["kind"] not in _APPROVAL_KINDS or row["status"] not in _APPROVAL_STATUSES:
        raise StateValidationError("Invalid approval kind or status.")
    _validate_sha(row["action_hash"], "approval.action_hash")
    _validate_timestamp(row["created_at"], "approval.created_at")
    if row["consumed_at"] is not None:
        _validate_timestamp(row["consumed_at"], "approval.consumed_at")


def _validate_journal_row(row: sqlite3.Row) -> None:
    _validate_id(row["journal_id"], "journal_id")
    _validate_id(row["task_id"], "task_id")
    _validate_id(row["approval_id"], "approval_id")
    if row["kind"] not in _JOURNAL_KINDS or row["state"] not in _JOURNAL_STATES:
        raise StateValidationError("Invalid journal kind or state.")
    _validate_relative(row["target_path"], "journal.target_path")
    backup = row["backup_path"]
    if not isinstance(backup, str) or not backup or "\x00" in backup or not Path(backup).is_absolute():
        raise StateValidationError("Invalid journal backup_path.")
    _screen_text(backup, "journal.backup_path")
    base = _validate_sha(row["base_sha256"], "journal.base_sha256")
    new = _validate_sha(row["new_sha256"], "journal.new_sha256")
    if base == new:
        raise StateValidationError("Journal hashes must differ.")
    _validate_int(row["mode"], "journal.mode", 0o777)
    _validate_timestamp(row["created_at"], "journal.created_at")
    _validate_timestamp(row["updated_at"], "journal.updated_at")


def validate_db(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise StateValidationError("Unsupported state database version.")
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise StateValidationError("State database failed quick_check.")
    if conn.execute("PRAGMA foreign_key_check").fetchall():
        raise StateValidationError("State database has broken references.")
    tables = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if tables != set(_TABLE_COLUMNS) | {"sqlite_sequence"}:
        raise StateValidationError("State database tables do not match the expected schema.")
    for table, expected in _TABLE_COLUMNS.items():
        actual = tuple(row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall())
        if actual != expected:
            raise StateValidationError(f"State database columns mismatch in {table}.")
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if count > _MAX_ROWS[table]:
            raise StateValidationError(f"State database has too many rows in {table}.")

    tasks: dict[str, TaskState] = {}
    for row in conn.execute("SELECT * FROM tasks").fetchall():
        task = _validate_task_row(row)
        tasks[task.task_id] = task
    for row in conn.execute("SELECT * FROM steps").fetchall():
        _validate_step_row(row)
    for row in conn.execute("SELECT * FROM approvals").fetchall():
        _validate_approval_row(row)
    for row in conn.execute("SELECT * FROM write_journal").fetchall():
        _validate_journal_row(row)

    for task_id, task in tasks.items():
        seqs = [
            row[0] for row in conn.execute("SELECT seq FROM steps WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
        ]
        if seqs != list(range(1, len(seqs) + 1)):
            raise StateValidationError("Step sequence is not contiguous.")
        totals = conn.execute(
            "SELECT COALESCE(SUM(tokens_delta), 0), COALESCE(SUM(tool_call_delta), 0) "
            "FROM steps WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if task.tokens_used != totals[0] or task.tool_calls_used != totals[1]:
            raise StateValidationError("Task counters do not match step totals.")


def _refuse_symlink_components(root: Path, relative: Path) -> None:
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise StateValidationError(f"Symlink refused in state path: {current}")


def _private_state_dir(state_dir: Path | None) -> Path:
    base = Path(state_dir) if state_dir is not None else Path(settings.STATE_DIR)
    if base.is_symlink() or "\x00" in str(base):
        raise StateValidationError("State directory cannot be a symlink.")
    if not base.exists():
        base.mkdir(parents=True, exist_ok=False, mode=0o700)
        os.chmod(base, 0o700)
    if not base.is_dir() or base.is_symlink():
        raise StateValidationError("State directory is invalid.")
    if stat.S_IMODE(base.stat().st_mode) & 0o077:
        raise StateValidationError("State directory must be readable only by its owner.")
    return base.resolve(strict=True)


def _private_file(path: Path, *, create: bool) -> Path:
    if path.is_symlink():
        raise StateValidationError(f"Symlink refused for state file: {path}")
    if create:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
    if not path.is_file() or path.is_symlink():
        raise StateValidationError(f"State file is missing or not a regular file: {path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise StateValidationError(f"State file must be readable only by its owner: {path}")
    return path.resolve(strict=True)


def _state_paths(state_dir: Path | None, db_path: Path | None, lock_path: Path | None) -> tuple[Path, Path, Path]:
    root = _private_state_dir(state_dir)
    db = Path(db_path) if db_path is not None else Path(settings.STATE_DB_PATH)
    lock = Path(lock_path) if lock_path is not None else Path(settings.STATE_LOCK_PATH)
    if not _is_within(db, root) or not _is_within(lock, root):
        raise StateValidationError("State database and lock must be inside STATE_DIR.")
    return root, db, lock


def _require_lock() -> None:
    if not _ACTIVE_LOCK:
        raise StateError("State changes and resume require an active fcntl.flock lock.")


@contextmanager
def lock_scope(scope: str, *, lock_path: Path | None = None, timeout: float = 0.0):
    allowed = LOCK_SCOPES | {"init"}
    if scope not in allowed:
        raise StateError(f"Invalid lock scope: {scope}")
    root = _private_state_dir(lock_path.parent if lock_path is not None else None)
    lock_file = lock_path if lock_path is not None else root / settings.STATE_LOCK_PATH.name
    if not _is_within(lock_file, root):
        raise StateValidationError("State lock must be inside STATE_DIR.")
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        _private_file(lock_file, create=False)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise StateLockBusy(f"Another AURA process holds the state lock for {scope}.") from None
                time.sleep(0.02)
        token = secrets.token_hex(16)
        _ACTIVE_LOCK[scope] = token
        try:
            yield token
        finally:
            _ACTIVE_LOCK.pop(scope, None)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class _Conn:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.row_factory = conn.row_factory

    def execute(self, *args, **kwargs):
        try:
            return self._conn.execute(*args, **kwargs)
        except sqlite3.Error as exc:
            raise StateError(f"State database error: {exc}") from exc

    def executescript(self, *args, **kwargs):
        try:
            return self._conn.executescript(*args, **kwargs)
        except sqlite3.Error as exc:
            raise StateError(f"State database error: {exc}") from exc

    def executemany(self, *args, **kwargs):
        try:
            return self._conn.executemany(*args, **kwargs)
        except sqlite3.Error as exc:
            raise StateError(f"State database error: {exc}") from exc

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def enable_load_extension(self, *args, **kwargs):
        try:
            return self._conn.enable_load_extension(*args, **kwargs)
        except sqlite3.Error as exc:
            raise StateError(f"State database error: {exc}") from exc

    def close(self):
        self._conn.close()


@contextmanager
def _db(create: bool = False, *, state_dir: Path | None = None, db_path: Path | None = None):
    _, db_file, _ = _state_paths(state_dir, db_path, None)
    _private_file(db_file, create=create)
    try:
        raw = sqlite3.connect(str(db_file), timeout=5.0, isolation_level=None)
    except sqlite3.Error as exc:
        raise StateError(f"State database error: {exc}") from exc
    raw.row_factory = sqlite3.Row
    conn = _Conn(raw)
    try:
        conn.enable_load_extension(False)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 1000")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA temp_store = MEMORY")
        if create:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        validate_db(conn)
        yield conn
    except StateError:
        raise
    except sqlite3.Error as exc:
        raise StateError(f"State database error: {exc}") from exc
    finally:
        conn.close()


@contextmanager
def _tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        validate_db(conn)
        conn.execute("COMMIT")


def _next_seq(conn: sqlite3.Connection, task_id: str) -> int:
    return conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM steps WHERE task_id=?", (task_id,)).fetchone()[0]


def _add_step(
    conn: sqlite3.Connection,
    task_id: str,
    kind: str,
    label: str,
    detail: dict,
    *,
    tokens_delta: int = 0,
    tool_call_delta: int = 0,
) -> int:
    now = _utc_now()
    seq = _next_seq(conn, task_id)
    conn.execute(
        "INSERT INTO steps (task_id, seq, kind, label, detail_json, tokens_delta, tool_call_delta, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id,
            seq,
            kind,
            _screen_text(label, "step.label"),
            _encode_json(detail, "step.detail_json"),
            tokens_delta,
            tool_call_delta,
            now,
        ),
    )
    conn.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (now, task_id))
    return seq


def _load_task(conn: sqlite3.Connection, task_id: str) -> TaskState:
    validate_db(conn)
    row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise StateError(f"Unknown task: {task_id}")
    return _validate_task_row(row)


def init_state(*, state_dir: Path | None = None, db_path: Path | None = None, lock_path: Path | None = None) -> Path:
    root, db_file, lock_file = _state_paths(state_dir, db_path, lock_path)
    with lock_scope("init", lock_path=lock_file):
        with _db(create=not db_file.exists(), state_dir=root, db_path=db_file):
            pass
    return db_file


def get_task(task_id: str, *, state_dir: Path | None = None, db_path: Path | None = None) -> TaskState:
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        return _load_task(conn, task_id)


def create_task(
    task_id: str,
    mode: str,
    task_label: str,
    confirmed: ConfirmedState,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    _validate_id(task_id, "task_id")
    if mode not in _TASK_MODES:
        raise StateError(f"Invalid task mode: {mode}")
    _screen_text(task_label, "task_label")
    root = Path(confirmed.project_root).resolve(strict=True)
    if not root.is_dir():
        raise StateError("Confirmed project root must be a directory.")
    included_text = _encode_json(_validate_included_hashes(json.dumps(confirmed.included_hashes, sort_keys=True)), "included_hashes_json")
    excluded_text = json.dumps(sorted(set(confirmed.excluded_paths)), separators=(",", ":"), sort_keys=True)
    _validate_excluded_paths(excluded_text)
    now = _utc_now()
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            if conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
                raise StateError("Task already exists.")
            conn.execute(
                "INSERT INTO tasks (task_id, mode, task_label, project_root, status, included_hashes_json, "
                "excluded_paths_json, tool_calls_used, tokens_used, active_seconds, created_at, updated_at, "
                "schema_version) VALUES (?, ?, ?, ?, 'confirmed', ?, ?, 0, 0, 0, ?, ?, ?)",
                (
                    task_id, mode, _screen_text(task_label, "task_label"), str(root),
                    included_text, excluded_text, now, now, SCHEMA_VERSION,
                ),
            )
            _add_step(conn, task_id, "confirmation", "Initial file list confirmation", {"mode": mode})


def set_task_status(
    task_id: str,
    status: str,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> TaskState:
    _require_lock()
    if status not in _TASK_STATUSES:
        raise StateError(f"Invalid task status: {status}")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            _load_task(conn, task_id)
            now = _utc_now()
            conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (status, now, task_id))
            _add_step(conn, task_id, "note", "Task status changed", {"status": status})
            return _load_task(conn, task_id)


def list_unfinished_tasks(*, state_dir: Path | None = None, db_path: Path | None = None) -> list[TaskState]:
    _require_lock()
    placeholders = ",".join("?" for _ in _UNFINISHED_STATUSES)
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY created_at DESC, task_id",
            tuple(sorted(_UNFINISHED_STATUSES)),
        ).fetchall()
        return [_validate_task_row(row) for row in rows]


def check_limits(task: TaskState) -> None:
    if task.tool_calls_used >= settings.MAX_TOOL_CALLS:
        raise StateLimitError("Tool-call limit already reached in persisted task state.")
    if task.tokens_used >= settings.MAX_TASK_TOKENS:
        raise StateLimitError("Token limit already reached in persisted task state.")
    if task.active_seconds >= settings.MAX_TASK_SECONDS:
        raise StateLimitError("Time limit already reached in persisted task state.")


def reserve_tokens(
    task_id: str,
    estimated_tokens: int,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> Reservation:
    _require_lock()
    _validate_int(estimated_tokens, "estimated_tokens", settings.MAX_TASK_TOKENS)
    if estimated_tokens <= 0:
        raise StateError("Token reservation must be positive.")
    reservation_id = secrets.token_hex(16)
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            task = _load_task(conn, task_id)
            check_limits(task)
            if task.tokens_used + estimated_tokens > settings.MAX_TASK_TOKENS:
                raise StateLimitError("Token budget would be exceeded before the model request.")
            total = task.tokens_used + estimated_tokens
            conn.execute("UPDATE tasks SET tokens_used=?, updated_at=? WHERE task_id=?", (total, _utc_now(), task_id))
            _add_step(
                conn, task_id, "reservation", "Token reservation before model request",
                {"reservation_id": reservation_id, "estimated_tokens": estimated_tokens, "status": "pending"},
                tokens_delta=estimated_tokens,
            )
    return Reservation(reservation_id, task_id, estimated_tokens, total, task.tool_calls_used)


def settle_reservation(
    reservation_id: str,
    actual_tokens: int,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    _validate_id(reservation_id, "reservation_id")
    _validate_int(actual_tokens, "actual_tokens", settings.MAX_TASK_TOKENS * 10)
    exceeded = False
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            row = conn.execute(
                "SELECT * FROM steps WHERE kind='reservation' AND detail_json LIKE ?",
                (f"%{reservation_id}%",),
            ).fetchall()
            matches = [
                item for item in row
                if _validate_detail_json(item["detail_json"], "reservation.detail_json").get("reservation_id") == reservation_id
            ]
            if len(matches) != 1:
                raise StateError("Reservation was not found.")
            step = matches[0]
            detail = _validate_detail_json(step["detail_json"], "reservation.detail_json")
            if detail.get("status") != "pending":
                raise StateError("Reservation was already settled.")
            estimate = _validate_int(step["tokens_delta"], "reservation.tokens_delta", settings.MAX_TASK_TOKENS)
            task_id = step["task_id"]
            task = _load_task(conn, task_id)
            base_total = task.tokens_used - estimate
            uncapped_total = base_total + actual_tokens
            exceeded = uncapped_total > settings.MAX_TASK_TOKENS
            delta = min(actual_tokens, settings.MAX_TASK_TOKENS - base_total)
            total = base_total + delta
            now = _utc_now()
            conn.execute("UPDATE tasks SET tokens_used=?, updated_at=? WHERE task_id=?", (total, now, task_id))
            detail.update({"status": "settled", "actual_tokens": delta, "capped": exceeded})
            if exceeded:
                detail["requested_actual_tokens"] = actual_tokens
            conn.execute(
                "UPDATE steps SET tokens_delta=?, detail_json=? WHERE step_id=?",
                (delta, _encode_json(detail, "reservation.detail_json"), step["step_id"]),
            )
        if exceeded:
            raise StateLimitError("Actual token usage exceeds the task budget.")


def record_tool_call(task_id: str, *, state_dir: Path | None = None, db_path: Path | None = None) -> int:
    _require_lock()
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            task = _load_task(conn, task_id)
            check_limits(task)
            total = task.tool_calls_used + 1
            conn.execute("UPDATE tasks SET tool_calls_used=?, updated_at=? WHERE task_id=?", (total, _utc_now(), task_id))
            _add_step(conn, task_id, "tool_call", "Tool call recorded", {}, tool_call_delta=1)
    return total


def add_active_seconds(
    task_id: str,
    seconds: int,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> int:
    _require_lock()
    _validate_int(seconds, "seconds", settings.MAX_TASK_SECONDS * 100)
    exceeded = False
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            task = _load_task(conn, task_id)
            uncapped_total = task.active_seconds + seconds
            exceeded = uncapped_total > settings.MAX_TASK_SECONDS
            total = min(uncapped_total, settings.MAX_TASK_SECONDS)
            conn.execute("UPDATE tasks SET active_seconds=?, updated_at=? WHERE task_id=?", (total, _utc_now(), task_id))
            _add_step(
                conn, task_id, "note", "Active seconds recorded",
                {"seconds": seconds, "total_seconds": total, "capped": exceeded},
            )
        if exceeded:
            raise StateLimitError("Active time limit would be exceeded.")
    return total


def issue_approval(
    task_id: str,
    kind: str,
    action_hash: str,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> str:
    _require_lock()
    if kind not in _APPROVAL_KINDS:
        raise StateError(f"Invalid approval kind: {kind}")
    _validate_sha(action_hash, "action_hash")
    approval_id = secrets.token_hex(16)
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            _load_task(conn, task_id)
            conn.execute(
                "INSERT INTO approvals (approval_id, task_id, kind, action_hash, status, created_at, consumed_at) "
                "VALUES (?, ?, ?, ?, 'issued', ?, NULL)",
                (approval_id, task_id, kind, action_hash, _utc_now()),
            )
            _add_step(conn, task_id, "approval_issued", "Exact action approval issued", {"approval_id": approval_id, "kind": kind})
    return approval_id


def consume_approval(
    approval_id: str,
    *,
    expected_action_hash: str | None = None,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    _validate_id(approval_id, "approval_id")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            row = conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if row is None:
                raise StateError("Approval was not found.")
            _validate_approval_row(row)
            if row["status"] != "issued":
                raise StateError("Approval was already used or revoked.")
            if expected_action_hash is not None and row["action_hash"] != _validate_sha(expected_action_hash, "expected_action_hash"):
                raise StateError("Approval action hash does not match.")
            now = _utc_now()
            conn.execute("UPDATE approvals SET status='consumed', consumed_at=? WHERE approval_id=?", (now, approval_id))
            _add_step(conn, row["task_id"], "approval_consumed", "Exact action approval consumed", {"approval_id": approval_id})


def _revoke_in_conn(conn: sqlite3.Connection, task_id: str) -> int:
    rows = conn.execute("SELECT approval_id FROM approvals WHERE task_id=? AND status='issued'", (task_id,)).fetchall()
    if not rows:
        return 0
    conn.execute("UPDATE approvals SET status='revoked' WHERE task_id=? AND status='issued'", (task_id,))
    _add_step(conn, task_id, "approval_revoked", "Prior approvals revoked for safe resume", {"count": len(rows)})
    return len(rows)


def revoke_approvals(task_id: str, *, state_dir: Path | None = None, db_path: Path | None = None) -> int:
    _require_lock()
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            _load_task(conn, task_id)
            return _revoke_in_conn(conn, task_id)


def start_write_journal(
    journal_id: str,
    approval_id: str,
    task_id: str,
    kind: str,
    target_path: str,
    backup_path: Path,
    base_sha256: str,
    new_sha256: str,
    mode: int,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    _validate_id(journal_id, "journal_id")
    _validate_id(approval_id, "approval_id")
    if kind not in _JOURNAL_KINDS:
        raise StateError(f"Invalid journal kind: {kind}")
    _validate_relative(target_path, "journal.target_path")
    backup_text = str(Path(backup_path))
    _validate_int(mode, "journal.mode", 0o777)
    base = _validate_sha(base_sha256, "journal.base_sha256")
    new = _validate_sha(new_sha256, "journal.new_sha256")
    if base == new:
        raise StateError("Journal base and new hashes must differ.")
    now = _utc_now()
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            task = _load_task(conn, task_id)
            if target_path not in task.included_hashes:
                raise StateError("Journal target is not a confirmed file.")
            approval = conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if approval is None or approval["task_id"] != task_id or approval["kind"] != kind or approval["status"] != "consumed":
                raise StateError("Journal requires a consumed approval for the same task and action.")
            conn.execute(
                "INSERT INTO write_journal (journal_id, task_id, approval_id, kind, target_path, backup_path, "
                "base_sha256, new_sha256, mode, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?, ?)",
                (journal_id, task_id, approval_id, kind, target_path, backup_text, base, new, mode, now, now),
            )
            _add_step(conn, task_id, "write_journal", "Write journal planned", {"journal_id": journal_id, "kind": kind})


def set_journal_state(
    journal_id: str,
    new_state: str,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    if new_state not in _JOURNAL_STATES:
        raise StateError(f"Invalid journal state: {new_state}")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            row = conn.execute("SELECT * FROM write_journal WHERE journal_id=?", (journal_id,)).fetchone()
            if row is None:
                raise StateError("Journal was not found.")
            _validate_journal_row(row)
            if new_state not in _JOURNAL_TRANSITIONS[row["state"]]:
                raise StateError(f"Invalid journal transition: {row['state']} -> {new_state}")
            now = _utc_now()
            conn.execute("UPDATE write_journal SET state=?, updated_at=? WHERE journal_id=?", (new_state, now, journal_id))
            _add_step(
                conn, row["task_id"], "write_resolved" if new_state == "resolved" else "write_journal",
                "Write journal state updated", {"journal_id": journal_id, "state": new_state},
            )


def inspect_journal(
    task_id: str,
    *,
    confirmed: ConfirmedState,
    backups_dir: Path | None = None,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> JournalInspection | None:
    _require_lock()
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        task = _load_task(conn, task_id)
        rows = conn.execute(
            "SELECT * FROM write_journal WHERE task_id=? AND state != 'resolved' ORDER BY updated_at DESC",
            (task_id,),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            raise JournalError("Multiple unresolved write journals for one task.")
        row = rows[0]
        _validate_journal_row(row)
        journal_id, kind, state = row["journal_id"], row["kind"], row["state"]
        target_rel = _validate_relative(row["target_path"], "journal.target_path")
        target_posix = target_rel.as_posix()
        if target_posix not in task.included_hashes:
            raise JournalError(f"Journal target is not a confirmed file: {target_posix}")

        try:
            root = Path(confirmed.project_root).resolve(strict=True)
            if root != Path(task.project_root).resolve(strict=True):
                raise JournalError("Journal project root does not match the confirmed project.")
            _refuse_symlink_components(root, target_rel)
            target = root / target_rel
            if not _is_within(target.resolve(strict=True), root) or not target.is_file() or target.is_symlink():
                raise JournalError("Journal target is not a confirmed regular file inside the project.")

            backup_root = Path(backups_dir) if backups_dir is not None else Path(settings.BACKUPS_DIR)
            backup_root = backup_root.resolve(strict=True)
            if backup_root == root or _is_within(backup_root, root) or _is_within(root, backup_root):
                raise JournalError("Backup directory must be outside the project.")
            raw_backup = Path(row["backup_path"])
            if not raw_backup.is_absolute():
                raise JournalError("Journal backup path must be absolute.")
            if not _is_within(raw_backup, backup_root):
                raise JournalError("Journal backup must be inside BACKUPS_DIR.")
            _refuse_symlink_components(backup_root, raw_backup.relative_to(backup_root))
            if not raw_backup.name.endswith(".bak"):
                raise JournalError("Journal backup filename must end with .bak.")
            backup = raw_backup
            base = row["base_sha256"]
            new = row["new_sha256"]
            target_bytes = target.read_bytes()
            if len(target_bytes) > settings.MAX_FILE_BYTES:
                raise JournalError("Journal target exceeds the file size limit.")
            target_hash = _sha256(target_bytes)
            backup_hash = None
            missing_backup = state == "planned" and not raw_backup.exists() and not raw_backup.is_symlink()
            if not missing_backup:
                backup = raw_backup.resolve(strict=True)
                if not _is_within(backup, backup_root) or backup.is_symlink() or not backup.is_file():
                    raise JournalError("Journal backup must be a regular file inside BACKUPS_DIR.")
                backup_bytes = backup.read_bytes()
                if len(backup_bytes) > settings.MAX_FILE_BYTES:
                    raise JournalError("Journal backup exceeds the file size limit.")
                backup_hash = _sha256(backup_bytes)
        except OSError as exc:
            raise JournalError(f"Journal paths could not be verified: {exc}") from exc

        expected_backup = base if kind == "edit" else new
        if backup_hash is not None and backup_hash != expected_backup:
            raise JournalError("Journal backup hash does not match the expected hash for this action.")
        if backup_hash is None and state != "planned":
            raise JournalError("Journal backup is missing.")

        sidecar = backup.with_name(backup.name + ".undo.json")
        if sidecar.is_symlink():
            raise JournalError("Journal undo record cannot be a symlink.")
        has_undo_record = sidecar.is_file()

        temp_files: list[str] = []
        for candidate in sorted(target.parent.iterdir()):
            if len(temp_files) >= MAX_TEMP_FILES:
                raise JournalError("Too many leftover AURA temp files.")
            if _TEMP_NAME.fullmatch(candidate.name):
                if candidate.is_symlink():
                    raise JournalError("Leftover AURA temp file cannot be a symlink.")
                temp_files.append(candidate.name)

        if target_hash == new and (target_hash != base or state in {"target_replaced", "undo_recorded"}):
            applied = True
        elif target_hash == base:
            applied = False
        else:
            raise JournalError("Journal target hash matches neither the base nor the new hash.")
        if state in {"target_replaced", "undo_recorded"} and not applied:
            raise JournalError(f"{kind.capitalize()} journal says applied, but the target hash does not match.")
        if applied and backup_hash is None:
            raise JournalError("Applied journal is missing its backup.")
        if applied:
            if kind == "edit":
                needs_undo_record = not has_undo_record
            else:
                if not has_undo_record:
                    raise JournalError("Applied undo is missing its undo record; cannot recover safely.")
                needs_undo_record = False
        else:
            if kind == "edit":
                if has_undo_record:
                    raise JournalError("Unapplied edit has an undo record.")
                needs_undo_record = False
            else:
                if not has_undo_record:
                    raise JournalError("Unapplied undo is missing its undo record.")
                needs_undo_record = False

        return JournalInspection(
            journal_id=journal_id,
            kind=kind,
            target_path=target_posix,
            backup_path=backup,
            base_sha256=base,
            new_sha256=new,
            applied=applied,
            expected_target_sha256=new if applied else base,
            needs_undo_record=needs_undo_record,
            leftover_temp_files=tuple(temp_files),
        )


def _effective_confirmed(
    task_id: str,
    confirmed: ConfirmedState,
    *,
    backups_dir: Path | None,
    state_dir: Path | None,
    db_path: Path | None,
) -> tuple[JournalInspection | None, dict[str, str]]:
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        task = _load_task(conn, task_id)
    journal = inspect_journal(
        task_id,
        confirmed=confirmed,
        backups_dir=backups_dir,
        state_dir=state_dir,
        db_path=db_path,
    )
    temp_names = set(journal.leftover_temp_files) if journal is not None else set()
    current_excluded = tuple(
        sorted({rel for rel in confirmed.excluded_paths if Path(rel).name not in temp_names})
    )
    expected_included = dict(task.included_hashes)
    if journal is not None:
        expected_included[journal.target_path] = journal.expected_target_sha256
    if dict(confirmed.included_hashes) != expected_included or current_excluded != task.excluded_paths:
        raise ConfirmationChangedError("Confirmed file list or file contents changed; new confirmation required.")
    return journal, expected_included


def resolve_journal(
    journal_id: str,
    *,
    confirmed: ConfirmedState,
    backups_dir: Path | None = None,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    _validate_id(journal_id, "journal_id")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        row = conn.execute("SELECT task_id FROM write_journal WHERE journal_id=?", (journal_id,)).fetchone()
        if row is None:
            raise StateError("Journal was not found.")
        task_id = row["task_id"]
    inspection = inspect_journal(
        task_id,
        confirmed=confirmed,
        backups_dir=backups_dir,
        state_dir=state_dir,
        db_path=db_path,
    )
    if inspection is None or inspection.journal_id != journal_id:
        raise JournalError("Journal is not an active unresolved journal.")
    if inspection.applied and inspection.needs_undo_record:
        raise JournalError("Applied edit is missing its undo record.")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            row = conn.execute("SELECT * FROM write_journal WHERE journal_id=?", (journal_id,)).fetchone()
            if row is None or row["state"] not in _ACTIVE_JOURNAL_STATES:
                raise JournalError("Journal state changed before resolution.")
            _validate_journal_row(row)
            now = _utc_now()
            conn.execute("UPDATE write_journal SET state='resolved', updated_at=? WHERE journal_id=?", (now, journal_id))
            task = _load_task(conn, task_id)
            hashes = dict(task.included_hashes)
            hashes[inspection.target_path] = inspection.expected_target_sha256
            conn.execute(
                "UPDATE tasks SET included_hashes_json=?, updated_at=? WHERE task_id=?",
                (_encode_json(hashes, "included_hashes_json"), now, task_id),
            )
            _add_step(
                conn, task_id, "write_resolved", "Write journal resolved",
                {"journal_id": journal_id, "target_path": inspection.target_path, "sha256": inspection.expected_target_sha256},
            )


def recover_journal(
    task_id: str,
    *,
    confirmed: ConfirmedState,
    backups_dir: Path | None = None,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> JournalInspection | None:
    _require_lock()
    journal, _ = _effective_confirmed(task_id, confirmed, backups_dir=backups_dir, state_dir=state_dir, db_path=db_path)
    if journal is None:
        return None
    root = Path(confirmed.project_root).resolve(strict=True)
    target = root / Path(journal.target_path)
    backup_root = Path(backups_dir) if backups_dir is not None else Path(settings.BACKUPS_DIR)
    backup_root = backup_root.resolve(strict=True)
    backup = journal.backup_path
    if journal.needs_undo_record:
        if journal.kind != "edit" or not backup.is_file() or backup.is_symlink():
            raise JournalError("Cannot rebuild undo record for this journal.")
        sidecar = backup.with_name(backup.name + ".undo.json")
        if sidecar.is_symlink() or not _is_within(sidecar, backup_root):
            raise JournalError("Undo record path is invalid.")
        payload = {
            "target_path": str(target.resolve(strict=True)),
            "backup_path": str(backup.resolve(strict=True)),
            "old_sha256": journal.base_sha256,
            "new_sha256": journal.new_sha256,
            "mode": stat.S_IMODE(target.stat().st_mode),
        }
        temp_path = sidecar.parent / f".aura-undo-meta-{secrets.token_hex(16)}.tmp"
        try:
            fd = os.open(temp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2))
            os.replace(temp_path, sidecar)
        except OSError as exc:
            temp_path.unlink(missing_ok=True)
            raise JournalError(f"Could not rebuild undo record: {exc}") from exc
    for name in journal.leftover_temp_files:
        if not _TEMP_NAME.fullmatch(name):
            raise JournalError(f"Refusing to remove unexpected temp file: {name}")
        temp_candidate = target.parent / name
        if temp_candidate.is_symlink():
            raise JournalError(f"Refusing to remove symlinked temp file: {name}")
        temp_candidate.unlink(missing_ok=True)
    resolve_journal(
        journal.journal_id,
        confirmed=confirmed,
        backups_dir=backups_dir,
        state_dir=state_dir,
        db_path=db_path,
    )
    return journal


def find_task_for_backup(
    backup_path: Path | str,
    *,
    backups_dir: Path | None = None,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> str | None:
    _require_lock()
    backup_root = Path(backups_dir) if backups_dir is not None else Path(settings.BACKUPS_DIR)
    backup_root = backup_root.resolve(strict=True)
    raw = Path(backup_path)
    if raw.is_symlink():
        raise StateError("Backup symlink refused.")
    candidate = raw.resolve(strict=True)
    if not _is_within(candidate, backup_root):
        raise StateError("Backup must be inside BACKUPS_DIR.")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        rows = conn.execute(
            "SELECT task_id, backup_path FROM write_journal WHERE kind='edit' ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        for row in rows:
            _validate_id(row["task_id"], "journal.task_id")
            stored = Path(row["backup_path"])
            try:
                if stored.resolve(strict=True) == candidate:
                    return row["task_id"]
            except OSError:
                if stored == candidate:
                    return row["task_id"]
    return None


def resume_plan(
    task_id: str,
    *,
    confirmed: ConfirmedState,
    backups_dir: Path | None = None,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> ResumePlan:
    _require_lock()
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        task = _load_task(conn, task_id)
        with _tx(conn):
            _revoke_in_conn(conn, task_id)
        journal = inspect_journal(
            task_id,
            confirmed=confirmed,
            backups_dir=backups_dir,
            state_dir=state_dir,
            db_path=db_path,
        )
        temp_names = set(journal.leftover_temp_files) if journal is not None else set()
        current_included = dict(confirmed.included_hashes)
        current_excluded = tuple(
            sorted({
                rel for rel in confirmed.excluded_paths
                if Path(rel).name not in temp_names
            })
        )
        expected_included = dict(task.included_hashes)
        if journal is not None:
            expected_included[journal.target_path] = journal.expected_target_sha256
        if current_included != expected_included or current_excluded != task.excluded_paths:
            raise ConfirmationChangedError("Confirmed file list or file contents changed; new confirmation required.")
        pending = conn.execute(
            "SELECT COUNT(*) FROM steps WHERE task_id=? AND kind='reservation' AND detail_json LIKE '%\"status\":\"pending\"%'",
            (task_id,),
        ).fetchone()[0]
        _RESUME_PLANNED.add(task_id)
        return ResumePlan(
            task_id=task_id,
            mode=task.mode,
            needs_fresh_confirmation=True,
            ask_model_again=True,
            effective_included_hashes=expected_included,
            excluded_paths=current_excluded,
            journal=journal,
            leftover_temp_files=journal.leftover_temp_files if journal is not None else (),
            tokens_used=task.tokens_used,
            tool_calls_used=task.tool_calls_used,
            active_seconds=task.active_seconds,
            pending_reservations=pending,
        )


def confirm_resume(
    task_id: str,
    typed_confirmation: str,
    *,
    state_dir: Path | None = None,
    db_path: Path | None = None,
) -> None:
    _require_lock()
    if typed_confirmation != "YES":
        raise StateError("Resume requires exact YES confirmation.")
    if task_id not in _RESUME_PLANNED:
        raise StateError("No verified resume plan for this task.")
    with _db(state_dir=state_dir, db_path=db_path) as conn:
        with _tx(conn):
            _load_task(conn, task_id)
            _revoke_in_conn(conn, task_id)
            _add_step(conn, task_id, "resume_confirmation", "Fresh resume confirmation", {"ask_model_again": True})
            conn.execute("UPDATE tasks SET status='running', updated_at=? WHERE task_id=?", (_utc_now(), task_id))
    _RESUME_PLANNED.discard(task_id)
