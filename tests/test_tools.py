from pathlib import Path

import pytest

from aura import settings
from aura.tools import (
    authorize_project_path,
    create_snapshot,
    read_snapshot_files,
    scan_project,
)


def test_path_outside_approved_roots_is_not_authorized(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    resolved, inside = authorize_project_path(str(project), [allowed])
    assert resolved == project.resolve()
    assert inside is False


def test_path_inside_approved_root_is_authorized(tmp_path):
    root = tmp_path / "root"
    project = root / "project"
    project.mkdir(parents=True)
    resolved, inside = authorize_project_path(str(project), [root])
    assert resolved == project.resolve()
    assert inside is True


def test_secret_filename_and_secret_content_are_excluded(tmp_path):
    (tmp_path / "main.py").write_text("print('safe')\n", encoding="utf-8")
    (tmp_path / ".env").write_text("API_KEY=not-for-model-123456\n", encoding="utf-8")
    (tmp_path / "settings.py").write_text("password = 'super-secret-value'\n", encoding="utf-8")
    result = scan_project(tmp_path)
    included = {x.relative_path for x in result.included}
    excluded = {x.relative_path for x in result.excluded}
    assert included == {"main.py"}
    assert {".env", "settings.py"}.issubset(excluded)


def test_external_symlink_is_skipped(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("print('outside')\n", encoding="utf-8")
    (project / "external.py").symlink_to(outside)
    result = scan_project(project)
    assert "external.py" not in {x.relative_path for x in result.included}
    assert any(x.relative_path == "external.py" and "outside" in x.reason for x in result.excluded)


def test_large_file_is_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MAX_FILE_BYTES", 10)
    (tmp_path / "large.py").write_text("#" * 11, encoding="utf-8")
    result = scan_project(tmp_path)
    assert not result.included
    assert "100 KB" in result.excluded[0].reason


def test_snapshot_only_reads_confirmed_files_in_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("z = 3\n", encoding="utf-8")
    scan = scan_project(tmp_path)
    task_id, snapshot, manifest = create_snapshot(scan, ["a.py", "b.py"])
    content, ledger = read_snapshot_files(snapshot, manifest, ["a.py", "b.py"])
    assert "1: x = 1" in content
    assert "1: z = 3" in content
    assert ledger == {"a.py": {1, 2}, "b.py": {1}}
    with pytest.raises(ValueError):
        read_snapshot_files(snapshot, manifest, ["../outside.py"])


def test_file_tools_do_not_read_environment_or_gateway_key():
    import inspect
    import aura.tools as tools_module

    source = inspect.getsource(tools_module)
    assert "os.environ" not in source
    assert "os.getenv" not in source
    assert "DEEPSEEK_API_KEY" not in source


def test_snapshot_rejects_file_changed_after_user_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    source = tmp_path / "main.py"
    source.write_text("print('safe')\n", encoding="utf-8")
    scan = scan_project(tmp_path)
    source.write_text("password = 'changed-secret-value'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="changed after confirmation|failed screening"):
        create_snapshot(scan, ["main.py"])


def test_actual_100kb_limit_excludes_larger_file(tmp_path):
    (tmp_path / "oversized.py").write_bytes(b"x" * (100 * 1024 + 1))
    result = scan_project(tmp_path)
    assert not result.included
    assert result.excluded[0].size_bytes == 100 * 1024 + 1
    assert "100 KB" in result.excluded[0].reason


def test_secret_directory_name_is_excluded(tmp_path):
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / "config.py").write_text("VALUE = 'private'\n", encoding="utf-8")
    result = scan_project(tmp_path)
    assert not result.included
    assert any("secrets/config.py" == item.relative_path for item in result.excluded)


def test_snapshot_reader_detects_snapshot_tampering(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SNAPSHOTS_DIR", tmp_path / "snapshots")
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    scan = scan_project(tmp_path)
    _, snapshot, manifest = create_snapshot(scan, ["main.py"])
    target = snapshot / "main.py"
    target.chmod(0o644)
    target.write_text("x = 2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity check failed"):
        read_snapshot_files(snapshot, manifest, ["main.py"])
