from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aura import settings, state, tools
from aura.gateway import GatewayResult


class ScriptedGateway:
    def __init__(self, messages: list[dict] | None = None):
        self.messages = list(messages or [])
        self.calls: list[tuple] = []

    def complete(self, messages, tools_spec, max_output_tokens):
        self.calls.append((list(messages), list(tools_spec), max_output_tokens))
        return GatewayResult(
            message=self.messages.pop(0),
            usage={"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
            model="mock-model",
        )

    def close(self):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "BACKUPS_DIR", backups)
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("value = 1\n", encoding="utf-8")
    state.init_state()
    return SimpleNamespace(
        project=project,
        backups=backups,
        db=settings.STATE_DB_PATH,
        lock=settings.STATE_LOCK_PATH,
        gateway=ScriptedGateway([]),
    )


def confirmed(env: SimpleNamespace) -> state.ConfirmedState:
    scan = tools.scan_project(env.project)
    return state.ConfirmedState(
        env.project,
        {item.relative_path: item.sha256 for item in scan.included},
        tuple(sorted(item.relative_path for item in scan.excluded)),
    )


def make_task(env: SimpleNamespace, task_id: str = "a" * 32, mode: str = "edit") -> None:
    with state.lock_scope("resume"):
        state.create_task(task_id, mode, "check app.py", confirmed(env))


def sha(data: bytes) -> str:
    return state._sha256(data)


def make_journal(
    env: SimpleNamespace,
    *,
    task_id: str = "a" * 32,
    kind: str = "edit",
    old_bytes: bytes = b"value = 1\n",
    new_bytes: bytes = b"value = 2\n",
    journal_state: str = "target_replaced",
    sidecar: bool = True,
    backup_name: str | None = None,
) -> tuple[str, Path]:
    base = sha(old_bytes)
    new = sha(new_bytes)
    backup_bytes = old_bytes if kind == "edit" else new_bytes
    backup_path = env.backups / (backup_name or f"01{ {'edit': 'ab', 'undo': 'cd'}[kind] }-app.py.bak")
    backup_path.write_bytes(backup_bytes)
    if sidecar:
        backup_path.with_name(backup_path.name + ".undo.json").write_text(
            json.dumps({"old_sha256": base, "new_sha256": new}), encoding="utf-8"
        )
    if journal_state in {"target_replaced", "undo_recorded"}:
        (env.project / "app.py").write_bytes(new_bytes if kind == "edit" else new_bytes)
    else:
        (env.project / "app.py").write_bytes(old_bytes)

    journal_id = "b" * 32
    with state.lock_scope("edit"):
        approval_id = state.issue_approval(task_id, kind, sha(b"exact-action"))
        state.consume_approval(approval_id)
        state.start_write_journal(
            journal_id, approval_id, task_id, kind, "app.py", backup_path, base, new, 0o644
        )
        if journal_state != "planned":
            state.set_journal_state(journal_id, "backup_written")
        if journal_state in {"target_replaced", "undo_recorded"}:
            state.set_journal_state(journal_id, "target_replaced")
        if journal_state == "undo_recorded":
            state.set_journal_state(journal_id, "undo_recorded")
    return journal_id, backup_path


def patch_journal(env: SimpleNamespace, journal_id: str, **columns) -> None:
    with sqlite3.connect(env.db) as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE write_journal SET {column}=? WHERE journal_id=?", (value, journal_id))


def test_sqlite3_owner_only_workspace_gitignored_and_no_new_dependencies(env):
    root = Path(__file__).resolve().parent.parent
    assert env.db.suffix == ".sqlite3"
    assert env.db.parent == settings.STATE_DIR
    assert settings.STATE_DIR.name == "state"
    assert 'STATE_DIR = WORKSPACE_DIR / "state"' in (root / "aura" / "settings.py").read_text(encoding="utf-8")
    assert (stat_mode(env.db) & 0o077) == 0
    assert (stat_mode(env.lock) & 0o077) == 0
    assert (stat_mode(settings.STATE_DIR) & 0o077) == 0
    gitignore = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "workspace/state/" in gitignore
    deps = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert "sqlite" not in deps.lower()
    assert env.gateway.calls == []

    env.db.chmod(0o644)
    with pytest.raises(state.StateValidationError, match="owner"):
        state.get_task("a" * 32)
    env.db.chmod(0o600)
    link = settings.STATE_DIR / "link.sqlite3"
    link.symlink_to(env.db)
    with pytest.raises(state.StateValidationError, match="Symlink refused"):
        with state.lock_scope("resume"):
            state.create_task("a" * 32, "edit", "x", confirmed(env), db_path=link)
    assert env.gateway.calls == []


def stat_mode(path: Path) -> int:
    return path.stat().st_mode


def test_no_api_keys_or_full_file_copies_and_saved_text_is_screened(env):
    fake_key = "token = 'sk-abcdefghijklmnopqrstuvwxyz123456'"
    env.gateway.messages = [
        {"role": "assistant", "content": f"Report says value = 1\nGEMINI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz123456\n{fake_key}\n"},
    ]
    result = env.gateway.complete([], [], 100)
    raw_db = env.db.read_bytes()
    assert b"value = 1" not in raw_db
    assert b"sk-abcdefghijklmnopqrstuvwxyz123456" not in raw_db
    assert result.message["content"]

    make_task(env)
    with state.lock_scope("resume"):
        with pytest.raises(state.StateValidationError, match="Secret-like"):
            state.create_task("c" * 32, "edit", fake_key, confirmed(env))
        with pytest.raises(state.StateValidationError, match="Credential reference"):
            state.create_task("d" * 32, "edit", "GEMINI_API_KEY", confirmed(env))
        with pytest.raises(state.StateValidationError, match="Control characters"):
            state.create_task("e" * 32, "edit", "check \x1b[31mred", confirmed(env))
        with pytest.raises(state.StateValidationError, match="oversized"):
            state.create_task("f" * 32, "edit", "x" * (state.MAX_TEXT_CHARS + 1), confirmed(env))
    raw_db = env.db.read_bytes()
    assert b"value = 1" not in raw_db
    assert b"sk-abcdefghijklmnopqrstuvwxyz123456" not in raw_db
    assert len(env.gateway.calls) == 1


def test_journal_checked_before_changed_files_and_own_write_temp_accounted(env):
    make_task(env)
    old = b"value = 1\n"
    own = b"value = 2\n"
    make_journal(env, old_bytes=old, new_bytes=own, journal_state="target_replaced", sidecar=False)
    temp = env.project / f".aura-edit-{'1' * 32}.tmp"
    temp.write_bytes(b"partial")
    current = confirmed(env)
    assert temp.name in current.excluded_paths

    with state.lock_scope("resume"):
        plan = state.resume_plan("a" * 32, confirmed=current, backups_dir=env.backups)
        assert plan.effective_included_hashes["app.py"] == sha(own)
        assert plan.leftover_temp_files == (temp.name,)
        assert plan.excluded_paths == ()

        (env.project / "extra.py").write_text("external = 1\n", encoding="utf-8")
        with pytest.raises(state.ConfirmationChangedError, match="changed"):
            state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)

    rows = sqlite3.connect(env.db).execute("SELECT target_path, base_sha256, new_sha256 FROM write_journal").fetchall()
    patch_journal(env, "b" * 32, backup_path=str(env.backups / "missing.bak"))
    with state.lock_scope("resume"):
        with pytest.raises(state.JournalError):
            state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
    assert rows
    assert env.gateway.calls == []


@pytest.mark.parametrize("kind", ["edit", "undo"])
def test_edit_and_undo_have_separate_recovery_rules(env, kind):
    make_task(env)
    old = b"value = 1\n"
    new = b"value = 2\n"
    journal_id, backup = make_journal(
        env, kind=kind, old_bytes=old, new_bytes=new, journal_state="backup_written", sidecar=False
    )
    sidecar = backup.with_name(backup.name + ".undo.json")
    with state.lock_scope("resume"):
        if kind == "edit":
            inspection = state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            assert inspection.applied is False
            assert inspection.expected_target_sha256 == sha(old)
            assert backup.read_bytes() == old
            with pytest.raises(state.StateError, match="transition"):
                state.set_journal_state(journal_id, "undo_recorded")
            sidecar.write_text("{}", encoding="utf-8")
            with pytest.raises(state.JournalError, match="undo record"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            sidecar.unlink()
            state.set_journal_state(journal_id, "target_replaced")
            with pytest.raises(state.JournalError, match="says applied"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            (env.project / "app.py").write_bytes(new)
            inspection = state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            assert inspection.applied is True
            assert inspection.needs_undo_record is True
            assert inspection.expected_target_sha256 == sha(new)
            sidecar.write_text("{}", encoding="utf-8")
            assert state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups).needs_undo_record is False
            sidecar.unlink()
            backup.write_bytes(b"tampered\n")
            with pytest.raises(state.JournalError, match="backup hash"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        else:
            with pytest.raises(state.JournalError, match="undo record"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            sidecar.write_text("{}", encoding="utf-8")
            inspection = state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            assert inspection.applied is False
            assert inspection.expected_target_sha256 == sha(old)
            assert backup.read_bytes() == new
            state.set_journal_state(journal_id, "target_replaced")
            with pytest.raises(state.JournalError, match="says applied"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            (env.project / "app.py").write_bytes(new)
            sidecar.unlink()
            with pytest.raises(state.JournalError, match="missing its undo record"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            sidecar.write_text("{}", encoding="utf-8")
            inspection = state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
            assert inspection.applied is True
            assert inspection.needs_undo_record is False
            assert inspection.expected_target_sha256 == sha(new)
            backup.write_bytes(old)
            with pytest.raises(state.JournalError, match="backup hash"):
                state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
    assert env.gateway.calls == []


@pytest.mark.parametrize(
    "mutation",
    ["unconfirmed", "traversal", "symlink", "secret_name", "outside_backup", "backup_symlink", "backup_hash", "backup_ext"],
)
def test_journal_paths_and_hashes_are_untrusted(env, mutation):
    make_task(env)
    journal_id, backup = make_journal(env, journal_state="target_replaced")
    if mutation == "unconfirmed":
        (env.project / "other.py").write_text("other = 1\n", encoding="utf-8")
        patch_journal(env, journal_id, target_path="other.py")
    elif mutation == "traversal":
        patch_journal(env, journal_id, target_path="../outside.py")
    elif mutation == "symlink":
        link = env.project / "link.py"
        link.symlink_to(env.project / "app.py")
        patch_journal(env, journal_id, target_path="link.py")
    elif mutation == "secret_name":
        (env.project / ".env").write_text("x = 1\n", encoding="utf-8")
        patch_journal(env, journal_id, target_path=".env")
    elif mutation == "outside_backup":
        outside = env.project.parent / "outside.bak"
        outside.write_bytes(b"value = 1\n")
        patch_journal(env, journal_id, backup_path=str(outside))
    elif mutation == "backup_symlink":
        link = env.backups / "link.bak"
        link.symlink_to(backup)
        patch_journal(env, journal_id, backup_path=str(link))
    elif mutation == "backup_hash":
        backup.write_bytes(b"tampered\n")
    elif mutation == "backup_ext":
        renamed = backup.with_name("01ab-app.py.txt")
        backup.rename(renamed)
        patch_journal(env, journal_id, backup_path=str(renamed))

    with state.lock_scope("resume"):
        with pytest.raises((state.JournalError, state.StateValidationError)):
            state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
    assert env.gateway.calls == []


@pytest.mark.parametrize("scope", ["edit", "test", "undo", "resume"])
def test_flock_blocks_second_process_for_all_scopes(env, scope):
    code = "\n".join([
        "import sys, time",
        "from pathlib import Path",
        "from aura import state, settings",
        f"settings.STATE_DIR = Path({str(settings.STATE_DIR)!r})",
        f"settings.STATE_DB_PATH = Path({str(settings.STATE_DB_PATH)!r})",
        f"settings.STATE_LOCK_PATH = Path({str(settings.STATE_LOCK_PATH)!r})",
        f"with state.lock_scope({scope!r}):",
        "    sys.stdout.write('locked\\n')",
        "    sys.stdout.flush()",
        "    time.sleep(10)",
    ])
    holder = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(state.StateLockBusy, match="Another AURA process"):
            with state.lock_scope(scope, timeout=0.0):
                pass
    finally:
        holder.kill()
        holder.wait(timeout=5)
    with state.lock_scope(scope, timeout=0.0):
        pass
    assert env.gateway.calls == []


def test_memories_and_leases_tables_are_dropped(env):
    tables = {
        row[0]
        for row in sqlite3.connect(env.db).execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert tables == {"tasks", "steps", "approvals", "write_journal", "sqlite_sequence"}
    columns = {row[1] for row in sqlite3.connect(env.db).execute("PRAGMA table_info(tasks)")}
    assert "heartbeat_at" not in columns
    assert "owner_token" not in columns
    assert env.gateway.calls == []


def test_token_reservation_precedes_model_request_and_survives_crash_and_resume(env, monkeypatch):
    monkeypatch.setattr(settings, "MAX_TASK_TOKENS", 100)
    monkeypatch.setattr(settings, "MAX_TOOL_CALLS", 1)
    make_task(env)
    with state.lock_scope("resume"):
        reservation = state.reserve_tokens("a" * 32, 60)
        assert state.get_task("a" * 32).tokens_used == 60
        assert env.gateway.calls == []

        class CrashingGateway(ScriptedGateway):
            def complete(self, messages, tools_spec, max_output_tokens):
                self.calls.append((list(messages), list(tools_spec), max_output_tokens))
                raise RuntimeError("crash before response")

        crashing = CrashingGateway([])
        with pytest.raises(RuntimeError, match="crash before response"):
            crashing.complete([], [], 100)
        assert len(crashing.calls) == 1
        assert env.gateway.calls == []
        assert state.get_task("a" * 32).tokens_used == 60

        plan = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan.tokens_used == 60
        assert plan.pending_reservations == 1
        state.confirm_resume("a" * 32, "YES")
        with pytest.raises(state.StateLimitError, match="Token budget"):
            state.reserve_tokens("a" * 32, 50)
        settled = state.reserve_tokens("a" * 32, 40)
        state.settle_reservation(settled.reservation_id, 20)
        assert state.get_task("a" * 32).tokens_used == 80
        assert state.record_tool_call("a" * 32) == 1
        with pytest.raises(state.StateLimitError, match="Tool-call limit"):
            state.record_tool_call("a" * 32)
        plan2 = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan2.tokens_used == 80
        assert plan2.tool_calls_used == 1
    assert env.gateway.calls == []


@pytest.mark.parametrize(
    "mutation",
    ["version", "extra_column", "bad_hash", "traversal", "secret_text", "oversized", "dangling_fk", "counter_mismatch", "bad_seq"],
)
def test_untrusted_database_is_refused(env, mutation):
    make_task(env)
    with sqlite3.connect(env.db) as conn:
        if mutation == "version":
            conn.execute("PRAGMA user_version = 99")
        elif mutation == "extra_column":
            conn.execute("ALTER TABLE tasks ADD COLUMN injected TEXT")
        elif mutation == "bad_hash":
            conn.execute("UPDATE tasks SET included_hashes_json=?", (json.dumps({"app.py": "not-a-hash"}),))
        elif mutation == "traversal":
            conn.execute("UPDATE tasks SET included_hashes_json=?", (json.dumps({"../escape.py": "a" * 64}),))
        elif mutation == "secret_text":
            conn.execute("UPDATE tasks SET task_label='sk-abcdefghijklmnopqrstuvwxyz123456'")
        elif mutation == "oversized":
            conn.execute("UPDATE tasks SET task_label=?", ("x" * (state.MAX_TEXT_CHARS + 1),))
        elif mutation == "dangling_fk":
            conn.execute("INSERT INTO steps (task_id, seq, kind, label, detail_json, tokens_delta, tool_call_delta, created_at) VALUES ('z'*32, 1, 'note', 'x', '{}', 0, 0, '2026-01-01T00:00:00Z')")
        elif mutation == "counter_mismatch":
            conn.execute("UPDATE tasks SET tokens_used=500")
        elif mutation == "bad_seq":
            conn.execute("UPDATE steps SET seq=7")

    with state.lock_scope("resume"):
        with pytest.raises(state.StateValidationError):
            state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
    assert env.gateway.calls == []


def test_approvals_are_one_time_and_resume_revokes_them(env):
    make_task(env)
    with state.lock_scope("edit"):
        approval_id = state.issue_approval("a" * 32, "edit", sha(b"exact-action"))
        state.consume_approval(approval_id, expected_action_hash=sha(b"exact-action"))
        with pytest.raises(state.StateError, match="already used or revoked"):
            state.consume_approval(approval_id)
        future = state.issue_approval("a" * 32, "test", sha(b"exact-test"))
        plan = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan.needs_fresh_confirmation is True
        assert plan.ask_model_again is True
        with pytest.raises(state.StateError, match="already used or revoked"):
            state.consume_approval(future)
        with pytest.raises(state.StateError, match="exact YES"):
            state.confirm_resume("a" * 32, "yes")
        assert state.get_task("a" * 32).status == "confirmed"
        state.confirm_resume("a" * 32, "YES")
        assert state.get_task("a" * 32).status == "running"
        with pytest.raises(state.StateError, match="No verified resume plan"):
            state.confirm_resume("a" * 32, "YES")
    assert env.gateway.calls == []


@pytest.mark.parametrize("kind", ["edit", "undo"])
def test_crash_after_file_replace_before_journal_state_is_applied(env, kind):
    make_task(env)
    old = b"value = 1\n"
    new = b"value = 2\n"
    _, backup = make_journal(
        env, kind=kind, old_bytes=old, new_bytes=new, journal_state="backup_written", sidecar=True
    )
    (env.project / "app.py").write_bytes(new)

    with state.lock_scope("resume"):
        inspection = state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert inspection.applied is True
        assert inspection.expected_target_sha256 == sha(new)
        assert inspection.needs_undo_record is False
        plan = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan.effective_included_hashes["app.py"] == sha(new)

        (env.project / "app.py").write_bytes(b"value = 999\n")
        with pytest.raises(state.JournalError):
            state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        with pytest.raises(state.JournalError):
            state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)

        (env.project / "app.py").write_bytes(new)
        backup.write_bytes(b"tampered\n")
        with pytest.raises(state.JournalError, match="backup hash"):
            state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
    assert env.gateway.calls == []


@pytest.mark.parametrize("kind", ["edit", "undo"])
def test_planned_journal_without_backup_and_unchanged_file_is_not_applied(env, kind):
    make_task(env)
    old = b"value = 1\n"
    new = b"value = 2\n"
    with state.lock_scope(kind):
        approval_id = state.issue_approval("a" * 32, kind, sha(b"exact-action"))
        state.consume_approval(approval_id)
        state.start_write_journal(
            "b" * 32, approval_id, "a" * 32, kind, "app.py",
            env.backups / "planned-app.py.bak", sha(old), sha(new), 0o644,
        )
    if kind == "undo":
        (env.backups / "planned-app.py.bak.undo.json").write_text(
            json.dumps({"old_sha256": sha(new), "new_sha256": sha(old)}), encoding="utf-8"
        )
    assert not (env.backups / "planned-app.py.bak").exists()
    with state.lock_scope("resume"):
        inspection = state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert inspection.applied is False
        assert inspection.expected_target_sha256 == sha(old)
        plan = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan.effective_included_hashes["app.py"] == sha(old)

        (env.project / "app.py").write_bytes(b"unexpected = 3\n")
        with pytest.raises(state.JournalError):
            state.inspect_journal("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
    assert env.gateway.calls == []


def test_init_state_twice_preserves_existing_data(env):
    make_task(env)
    with state.lock_scope("resume"):
        state.reserve_tokens("a" * 32, 25)
    before = state.get_task("a" * 32)
    assert before.tokens_used == 25
    assert state.init_state() == env.db
    assert state.init_state() == env.db
    after = state.get_task("a" * 32)
    assert after == before
    with state.lock_scope("resume"):
        plan = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan.tokens_used == 25
        assert plan.pending_reservations == 1
    assert env.gateway.calls == []


def test_hundred_confirmed_files_including_auth_token_py_with_screened_json(env, tmp_path):
    project = tmp_path / "many"
    project.mkdir()
    names = ["auth_token.py"] + [f"file_{i:03d}.py" for i in range(99)]
    hashes = {}
    for name in names:
        data = f"# {name}\n".encode("utf-8")
        (project / name).write_bytes(data)
        hashes[name] = sha(data)
    current = state.ConfirmedState(project, hashes, ())
    with state.lock_scope("resume"):
        state.create_task("a" * 32, "edit", "many files", current)
        loaded = state.get_task("a" * 32)
        assert loaded.included_hashes == hashes
        assert "auth_token.py" in loaded.included_hashes
        plan = state.resume_plan("a" * 32, confirmed=current, backups_dir=env.backups)
        assert plan.effective_included_hashes == hashes
        assert len(plan.effective_included_hashes) == 100

        big_json = json.dumps(hashes, separators=(",", ":"))
        assert len(big_json) > state.MAX_TEXT_CHARS
        assert state._validate_detail_json(big_json, "big_json") == hashes
        secret_json = json.dumps({"auth_token.py": "sk-abcdefghijklmnopqrstuvwxyz123456"})
        with pytest.raises(state.StateValidationError, match="Secret-like"):
            state._validate_detail_json(secret_json, "secret_json")
        oversized_json = json.dumps({"x": "a" * (state.MAX_JSON_CHARS + 1)})
        with pytest.raises(state.StateValidationError, match="oversized"):
            state._validate_detail_json(oversized_json, "oversized_json")
    assert env.gateway.calls == []


def test_add_active_seconds_enforces_time_limit(env, monkeypatch):
    monkeypatch.setattr(settings, "MAX_TASK_SECONDS", 10)
    make_task(env)
    with state.lock_scope("resume"):
        assert state.add_active_seconds("a" * 32, 4) == 4
        assert state.add_active_seconds("a" * 32, 6) == 10
        with pytest.raises(state.StateLimitError, match="time limit"):
            state.add_active_seconds("a" * 32, 1)
        assert state.get_task("a" * 32).active_seconds == 10
        plan = state.resume_plan("a" * 32, confirmed=confirmed(env), backups_dir=env.backups)
        assert plan.active_seconds == 10
    assert env.gateway.calls == []


def test_add_active_seconds_overflow_caps_and_raises(env, monkeypatch):
    monkeypatch.setattr(settings, "MAX_TASK_SECONDS", 10)
    make_task(env)
    with state.lock_scope("resume"):
        assert state.add_active_seconds("a" * 32, 6) == 6
        with pytest.raises(state.StateLimitError, match="time limit"):
            state.add_active_seconds("a" * 32, 7)
        assert state.get_task("a" * 32).active_seconds == 10
        with state._db() as conn:
            notes = conn.execute(
                "SELECT detail_json FROM steps WHERE task_id=? AND kind='note'", ("a" * 32,)
            ).fetchall()
            assert json.loads(notes[-1][0])["total_seconds"] == 10
    make_task(env, task_id="c" * 32)
    with state.lock_scope("resume"):
        with pytest.raises(state.StateLimitError, match="time limit"):
            state.add_active_seconds("c" * 32, 999)
        assert state.get_task("c" * 32).active_seconds == 10
    assert env.gateway.calls == []


@pytest.mark.parametrize("estimate,actual", [(50, 70), (10, 150)])
def test_settle_reservation_overflow_caps_and_raises(env, monkeypatch, estimate, actual):
    monkeypatch.setattr(settings, "MAX_TASK_TOKENS", 100)
    make_task(env)
    with state.lock_scope("resume"):
        first = state.reserve_tokens("a" * 32, 40)
        state.settle_reservation(first.reservation_id, 40)
        reservation = state.reserve_tokens("a" * 32, estimate)
        with pytest.raises(state.StateLimitError, match="budget"):
            state.settle_reservation(reservation.reservation_id, actual)
        task = state.get_task("a" * 32)
        assert task.tokens_used == 100
        with state._db() as conn:
            state.validate_db(conn)
            total = conn.execute(
                "SELECT COALESCE(SUM(tokens_delta), 0) FROM steps WHERE task_id=?", ("a" * 32,)
            ).fetchone()[0]
            assert total == task.tokens_used
            row = conn.execute(
                "SELECT detail_json FROM steps WHERE kind='reservation' AND detail_json LIKE ?",
                (f"%{reservation.reservation_id}%",),
            ).fetchone()
            detail = json.loads(row[0])
            assert detail["status"] == "settled"
            assert detail["capped"] is True
    assert env.gateway.calls == []


def test_check_limits_refuses_at_active_seconds_limit(env, monkeypatch):
    monkeypatch.setattr(settings, "MAX_TASK_SECONDS", 10)
    make_task(env)
    with state.lock_scope("resume"):
        assert state.add_active_seconds("a" * 32, 10) == 10
        with pytest.raises(state.StateLimitError, match="Time limit already reached"):
            state.check_limits(state.get_task("a" * 32))
    assert env.gateway.calls == []
