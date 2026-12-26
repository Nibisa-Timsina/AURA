from pathlib import Path

from aura.verification import append_inspected_files, verify_report


def test_valid_report_and_line_citation_pass(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\ny = 0\nprint(x / y)\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 3}}}
    ledger = {"main.py": {1, 2, 3}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Finding
    Potential division by zero [main.py:2-3].
## Recommendations
Validate denominator.
"""
    report = append_inspected_files(body, ledger)
    path = tmp_path / "report.md"
    path.write_text(report, encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert passed, errors


def test_citation_to_unread_line_fails(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    ledger = {"main.py": {1}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Finding
    Issue [main.py:2].
## Recommendations
Fix it.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert not passed
    assert any("not exposed" in error for error in errors)


def test_missing_required_section_fails(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    manifest = {"files": {}}
    report = tmp_path / "report.md"
    report.write_text("## Executive Summary\n", encoding="utf-8")
    passed, errors = verify_report(report, snapshot, manifest, {})
    assert not passed
    assert any("Missing required heading" in error for error in errors)


def test_citation_range_beyond_snapshot_line_count_fails(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    ledger = {"main.py": {1, 2}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Finding
    Issue [main.py:2].
## Recommendations
Fix it.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert not passed
    assert any("does not exist" in error for error in errors)


def test_finding_code_block_matching_cited_lines_passes(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 2}}}
    ledger = {"main.py": {1, 2}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Real quote
Evidence [main.py:1-2]
```python
def add(a, b):
return a + b
```
## Recommendations
None.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert passed, errors


def test_indented_fenced_code_block_matching_cited_lines_passes(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 2}}}
    ledger = {"main.py": {1, 2}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Indented real quote
Evidence [main.py:1-2]
    ```python
    def add(a, b):
    return a + b
    ```
## Recommendations
None.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert passed, errors


def test_finding_code_block_not_matching_cited_lines_fails(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 2}}}
    ledger = {"main.py": {1, 2}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Made up quote
Evidence [main.py:1-2]
```python
return a - b
```
## Recommendations
None.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert not passed
    assert any("does not match cited snapshot lines" in error for error in errors)


def test_doubled_finding_heading_is_normalized_before_verification(tmp_path):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "main.py").write_text("x = 1\n", encoding="utf-8")
    manifest = {"files": {"main.py": {"line_count": 1}}}
    ledger = {"main.py": {1}}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### ### Doubled heading
Evidence [main.py:1]
## Recommendations
None.
"""
    report = append_inspected_files(body, ledger)
    path = tmp_path / "report.md"
    path.write_text(report, encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert passed, errors
    assert "### Doubled heading" in report
    assert "### ### Doubled heading" not in report
