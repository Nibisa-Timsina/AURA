import pytest

from aura.prompts import SYSTEM_PROMPT
from aura.tools import scan_project
from aura.verification import REQUIRED_HEADINGS, _check_findings

FAKE = "sk-" + "a1" * 16


@pytest.mark.parametrize("name,text", [
    ("a.py", 'DB_PASSWORD = "hunter2hunter2"'),
    ("b.py", f'DEEPSEEK_API_KEY = "{FAKE}"'),
    ("c.py", f'KEY = "{FAKE}"'),
    ("d.py", 'cfg = {"password": "hunter2hunter2"}'),
    ("e.py", 'os.environ["API_KEY"] = "abcdefgh1234"'),
    ("f.yaml", "db_password: hunter2hunter2"),
])
def test_secret_content_excluded(tmp_path, name, text):
    (tmp_path / name).write_text(text + "\n")
    assert not scan_project(tmp_path).included


def test_safe_files_included(tmp_path):
    (tmp_path / "tokenizer.py").write_text("x = 1\n")
    (tmp_path / "config.py").write_text('api_key = os.environ.get("API_KEY")\n')
    assert len(scan_project(tmp_path).included) == 2


def test_symlink_to_env_excluded(tmp_path):
    (tmp_path / ".env").write_text("A=plainvalue123\n")
    (tmp_path / "notes.txt").symlink_to(tmp_path / ".env")
    assert not scan_project(tmp_path).included


@pytest.mark.parametrize("body,ok", [
    ("No issues found.", True),
    ("### Bug\nSee [a.py:1]", True),
    ("Critical SQL injection.", False),
    ("### One\n[a.py:1]\n### Two\nNo evidence", False),
    ("", False),
])
def test_findings_need_citations(body, ok):
    assert (not _check_findings(f"## Findings\n{body}\n## Recommendations\n")) == ok


def test_system_prompt_finding_template_and_realistic_edge_cases():
    assert 'use exactly one "###" heading per finding' in SYSTEM_PROMPT
    assert "**Severity**" in SYSTEM_PROMPT
    assert "**Explanation**" in SYSTEM_PROMPT
    assert "**Evidence**" in SYSTEM_PROMPT
    assert "**Citations**" in SYSTEM_PROMPT
    assert "### Short finding title" in SYSTEM_PROMPT
    assert "realistic" in SYSTEM_PROMPT
    assert "hypothetical wrong argument types" in SYSTEM_PROMPT
