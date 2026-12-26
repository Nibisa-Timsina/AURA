from pathlib import Path

import pytest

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


def _verify_code_block(tmp_path, code_block, citation="[main.py:1-2]", source="def add(a, b):\n    return a + b\n"):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir(exist_ok=True)
    (snapshot / "main.py").write_text(source, encoding="utf-8")
    line_count = len(source.splitlines())
    manifest = {"files": {"main.py": {"line_count": line_count}}}
    ledger = {"main.py": set(range(1, line_count + 1))}
    body = """## Executive Summary
Summary.
## Project Structure
One file.
## Technologies and Dependencies
Python.
## Findings
### Real quote
Evidence """ + citation + """
```python
""" + code_block + """
```
## Recommendations
None.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    return verify_report(path, snapshot, manifest, ledger)


def test_numbered_code_block_with_correct_prefixes_passes(tmp_path):
    passed, errors = _verify_code_block(tmp_path, "1: def add(a, b):\n2:     return a + b")
    assert passed, errors


def test_numbered_code_block_for_later_cited_range_passes(tmp_path):
    source = "x = 1\ny = 0\nprint(x / y)\n"
    passed, errors = _verify_code_block(
        tmp_path, "2: y = 0\n3: print(x / y)", citation="[main.py:2-3]", source=source
    )
    assert passed, errors


@pytest.mark.parametrize("code_block", [
    "1: def add(a, b):\n3:     return a + b",
    "2: def add(a, b):\n3:     return a + b",
    "10: def add(a, b):\n11:     return a + b",
])
def test_numbered_code_block_with_wrong_line_numbers_fails(tmp_path, code_block):
    passed, errors = _verify_code_block(tmp_path, code_block)
    assert not passed
    assert any("does not match cited snapshot lines" in error for error in errors)


def test_code_block_with_partial_number_prefixes_fails(tmp_path):
    passed, errors = _verify_code_block(tmp_path, "1: def add(a, b):\n    return a + b")
    assert not passed
    assert any("does not match cited snapshot lines" in error for error in errors)


@pytest.mark.parametrize("code_block", [
    "def add(a, b):\n...\nreturn a + b",
    "1: def add(a, b):\n...\n2:     return a + b",
    "1: def add(a, b):\n2: ...",
])
def test_code_block_with_ellipsis_fails(tmp_path, code_block):
    passed, errors = _verify_code_block(tmp_path, code_block)
    assert not passed
    assert any("does not match cited snapshot lines" in error for error in errors)


def test_label_headings_normalized_to_bold_labels_before_verification(tmp_path):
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
### Division by zero
### Severity
High
#### Priority
P1
### Severity/Priority:
High
### Explanation
Denominator y is zero.
### Evidence
```python
y = 0
print(x / y)
```
### Citations
[main.py:2-3]
## Recommendations
Guard against zero.
"""
    report = append_inspected_files(body, ledger)
    for heading in ("### Severity", "#### Priority", "### Severity/Priority:", "### Explanation", "### Evidence", "### Citations"):
        assert heading not in report
    for label in ("**Severity**", "**Priority**", "**Severity/Priority**:", "**Explanation**", "**Evidence**", "**Citations**"):
        assert label in report
    for text in ("High", "P1", "Denominator y is zero.", "[main.py:2-3]"):
        assert text in report

    path = tmp_path / "report.md"
    path.write_text(report, encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert passed, errors


def test_non_exact_label_heading_is_not_converted_and_requires_citation(tmp_path):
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
[main.py:1]
### Severity notes
Extra heading without citation.
## Recommendations
None.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert not passed
    assert any("Finding has no citation: Severity notes" in error for error in errors)


def test_label_heading_without_citation_still_fails_verification(tmp_path):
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
### Severity
High
### Citations
None provided.
## Recommendations
None.
"""
    path = tmp_path / "report.md"
    path.write_text(append_inspected_files(body, ledger), encoding="utf-8")
    passed, errors = verify_report(path, snapshot, manifest, ledger)
    assert not passed
    assert any("Finding has no citation: Finding" in error for error in errors)


def test_label_headings_inside_code_block_are_preserved(tmp_path):
    passed, errors = _verify_code_block(
        tmp_path,
        "# Evidence\nx = 1",
        citation="[main.py:1-2]",
        source="# Evidence\nx = 1\n",
    )
    assert passed, errors
