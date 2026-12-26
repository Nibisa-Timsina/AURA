import pytest

from aura import settings


@pytest.fixture(autouse=True)
def temporary_workspace(tmp_path_factory, monkeypatch):
    """Keep every test out of the real workspace."""
    root = tmp_path_factory.mktemp("workspace")
    for name in ("REPORTS_DIR", "SNAPSHOTS_DIR", "TASK_LOGS_DIR"):
        monkeypatch.setattr(settings, name, root / name.lower())
