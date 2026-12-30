"""Mocked-model tests for Python-controlled safe file editing."""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import stat
from pathlib import Path

import pytest

from aura import editing, settings


class FakeModel:
    def __init__(self, tool_calls: list[dict]):
        self.tool_calls = tool_calls

    def complete(self, *args, **kwargs):
        return {"content": "YES", "tool_calls": self.tool_calls}


def proposal_call(path: str, diff: str) -> dict:
    return {
        "id": "edit-1",
        "function": {
            "name": "propose_edit",
            "arguments": json.dumps({"path": path, "unified_diff": diff}),
        },
    }


def _lf_lines(text: str) -> list[str]:
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def make_diff(old_text: str, new_text: str, rel: str = "app.py") -> str:
    formatted: list[str] = []
    for line in difflib.unified_diff(
        _lf_lines(old_text),
        _lf_lines(new_text),
        fromfile=f"a/{rel}",
        tofile=f"b/{rel}",
    ):
        if line.startswith(("--- ", "+++ ", "@@ ")):
            formatted.append(line.rstrip("\n") + "\n")
        elif line[:1] in {"+", "-", " "} and not line.endswith("\n"):
            formatted.append(line + "\n")
            formatted.append("\\ No newline at end of file\n")
        else:
            formatted.append(line)
    return "".join(formatted)


def parse(model: FakeModel) -> editing.EditProposal:
    return editing.parse_edit_proposal(model.complete())


def setup_project(tmp_path: Path, rel: str = "app.py", text: str = "def count(items):\n    return len(items)\n"):
    project = tmp_path / "project"
    snapshot = tmp_path / "snapshot"
    backups = tmp_path / "backups"
    for path in (project, snapshot, backups):
        path.mkdir()
    target = project / rel
    target.write_text(text, encoding="utf-8")
    snap = snapshot / rel
    snap.parent.mkdir(parents=True, exist_ok=True)
    snap.write_text(text, encoding="utf-8")
    manifest = {"files": {rel: {"sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}}}
    return project, snapshot, backups, manifest, target


def test_approved_edit_writes_atomically_keeps_mode_and_backs_up_outside_project(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_bytes()
    target.chmod(0o640)
    new = "def count(items):\n    return sum(1 for _ in items)\n"
    model = FakeModel([proposal_call("app.py", make_diff(old.decode(), new))])

    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert approval.approved is False
    assert approval.base_sha256 == hashlib.sha256(old).hexdigest()
    assert "+    return sum(1 for _ in items)" in approval.diff_text
    approved = editing.approve_edit(approval, "YES")
    result = editing.apply_edit(project, manifest, snapshot, approved, backups)

    assert target.read_text(encoding="utf-8") == new
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert list(project.glob(".aura-edit-*.tmp")) == []
    assert not str(result.backup_path.resolve()).startswith(str(project.resolve()))
    assert result.backup_path.read_bytes() == old
    assert stat.S_IMODE(result.backup_path.stat().st_mode) == 0o640
    target.write_bytes(result.backup_path.read_bytes())
    assert hashlib.sha256(target.read_bytes()).hexdigest() == approval.base_sha256


@pytest.mark.parametrize(
    ("path", "diff"),
    [
        ("new.py", "--- a/new.py\n+++ b/new.py\n@@ -1,1 +1,1 @@\n-old\n+new\n"),
        ("app.py", "--- /dev/null\n+++ b/app.py\n@@ -0,0 +1 @@\n+new\n"),
        ("app.py", "--- a/app.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-old\n"),
        ("app.py", "rename from app.py\nrename to renamed.py\n--- a/app.py\n+++ b/renamed.py\n@@ -1,1 +1,1 @@\n-old\n+new\n"),
        ("app.py", "--- a/app.py\n+++ b/renamed.py\n@@ -1,1 +1,1 @@\n-old\n+new\n"),
        ("app.py", "diff --git a/app.py b/app.py\nnew file mode 100644\n--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-old\n+new\n"),
    ],
)
def test_model_cannot_create_delete_or_rename_files(tmp_path, path, diff):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_bytes()
    model = FakeModel([proposal_call(path, diff)])
    with pytest.raises(editing.EditingError):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_bytes() == old
    assert list(backups.iterdir()) == []


@pytest.mark.parametrize("rel", ["../outside.py", "/tmp/outside.py", "sub\\outside.py", "a:b.py"])
def test_rejects_paths_outside_project(tmp_path, rel):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    model = FakeModel([proposal_call(rel, "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,1 @@\n-a\n+b\n")])
    with pytest.raises(editing.EditingError):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.is_file()
    assert list(backups.iterdir()) == []


def test_rejects_symlink_and_secret_filename(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("secret_data = 1\n", encoding="utf-8")
    link = project / "link.py"
    link.symlink_to(outside)
    (snapshot / "link.py").write_text("secret_data = 1\n", encoding="utf-8")
    manifest["files"]["link.py"] = {"sha256": "x"}
    model = FakeModel([proposal_call("link.py", make_diff("secret_data = 1\n", "secret_data = 2\n", "link.py"))])
    with pytest.raises(editing.EditingError, match="Symlink refused"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))

    env = project / ".env"
    env.write_text("DEBUG=0\n", encoding="utf-8")
    (snapshot / ".env").write_text("DEBUG=0\n", encoding="utf-8")
    manifest["files"][".env"] = {"sha256": "x"}
    model = FakeModel([proposal_call(".env", make_diff("DEBUG=0\n", "DEBUG=1\n", ".env"))])
    with pytest.raises(editing.EditingError, match="Secret filename refused"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert outside.read_text(encoding="utf-8") == "secret_data = 1\n"
    assert env.read_text(encoding="utf-8") == "DEBUG=0\n"
    assert list(backups.iterdir()) == []


@pytest.mark.parametrize(
    ("rel", "old_text", "added_line"),
    [
        ("app.py", "VALUE = 1\n", "KEY = 'sk-abcdefghijklmnopqrstuvwxyz'\n"),
        ("config.ini", "[main]\nmode = safe\n", "api_token = unquotedsecretvalue123\n"),
    ],
)
def test_rejects_secret_content_in_proposal(tmp_path, rel, old_text, added_line):
    project, snapshot, backups, manifest, target = setup_project(tmp_path, rel, old_text)
    model = FakeModel([proposal_call(rel, make_diff(old_text, old_text + added_line, rel))])
    with pytest.raises(editing.EditingError, match="secret-like content"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_text(encoding="utf-8") == old_text
    assert list(backups.iterdir()) == []


def test_rejects_oversized_edit_and_oversized_diff(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    huge_line = "x" * (settings.MAX_FILE_BYTES - len(old) + 1) + "\n"
    model = FakeModel([proposal_call("app.py", make_diff(old, old + huge_line))])
    with pytest.raises(editing.EditingError, match="size limit"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))

    huge_diff = make_diff(old, old + "y\n") + (" " * (editing.MAX_DIFF_BYTES + 10)) + "\n"
    model = FakeModel([proposal_call("app.py", huge_diff)])
    with pytest.raises(editing.EditingError, match="too large"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_text(encoding="utf-8") == old
    assert list(backups.iterdir()) == []


def test_full_diff_preserves_brackets_and_colons_while_removing_control_codes(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    added = "".join(f"print(items[i], '[bold]line-{idx}', ':smile:')\n" for idx in range(25))
    model = FakeModel([proposal_call("app.py", make_diff(old, old + added))])
    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))
    diff = approval.diff_text

    assert "[bold]" in diff
    assert "\\[bold]" not in diff
    assert "items[i]" in diff
    assert ":smile:" in diff
    assert "\x1b" not in diff
    assert all(ord(char) >= 32 or char in "\n\t" for char in diff)
    for idx in range(25):
        assert f"+print(items[i], '[bold]line-{idx}', ':smile:')" in diff
    assert "..." not in diff

    cleaned = editing.sanitize_display("items[i] [bold] :smile: \x1b[31mred\x1b[0m\x07")
    assert cleaned == "items[i] [bold] :smile: red"


def test_only_exact_typed_yes_approves_once(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "VALUE = 2\n"))])
    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))

    assert model.complete()["content"] == "YES"
    for typed in ("NO", "yes", " YES ", "", "YES\n", json.dumps({"confirmation": "YES"})):
        with pytest.raises(editing.EditingError, match="YES"):
            editing.approve_edit(approval, typed)
    approved = editing.approve_edit(approval, "YES")
    with pytest.raises(editing.EditingError, match="already been approved"):
        editing.approve_edit(approved, "YES")
    with pytest.raises(editing.EditingError, match="not issued by approve_edit"):
        editing.apply_edit(project, manifest, snapshot, approval, backups)
    assert target.read_text(encoding="utf-8") == old


def test_refuses_if_file_changed_after_approval(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "VALUE = 2\n"))])
    approved = editing.approve_edit(editing.prepare_edit(project, manifest, snapshot, parse(model)), "YES")
    target.write_text("def edited_elsewhere():\n    pass\n", encoding="utf-8")
    external = target.read_bytes()

    with pytest.raises(editing.EditingError, match="File changed after approval"):
        editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_bytes() == external
    assert list(backups.iterdir()) == []


def test_requires_existing_confirmed_snapshot_file_and_external_backup(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "VALUE = 2\n"))])
    proposal = parse(model)

    (snapshot / "app.py").unlink()
    with pytest.raises(editing.EditingError, match="snapshot file is missing"):
        editing.prepare_edit(project, manifest, snapshot, proposal)
    (snapshot / "app.py").write_text(old, encoding="utf-8")
    approval = editing.approve_edit(editing.prepare_edit(project, manifest, snapshot, proposal), "YES")

    target.unlink()
    with pytest.raises(editing.EditingError, match="regular file"):
        editing.apply_edit(project, manifest, snapshot, approval, backups)
    target.write_text(old, encoding="utf-8")

    with pytest.raises(editing.EditingError, match="outside the project"):
        editing.apply_edit(project, manifest, snapshot, approval, project / "backups")
    assert target.read_text(encoding="utf-8") == old
    assert list(backups.iterdir()) == []


@pytest.mark.parametrize(
    "added_line",
    [
        "value = 1\r\n",
        "value = 1\x00\n",
        "value = 1\x7f\n",
        "\x1b[31mred\x1b[0m\n",
        "text = '\u202e'\n",
        "text = '\u200b'\n",
        "text = '\ufeff'\n",
    ],
)
def test_refuses_unsafe_characters_in_proposed_content(tmp_path, added_line):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + added_line))])
    with pytest.raises(editing.EditingError):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_bytes() == old.encode("utf-8")
    assert list(backups.iterdir()) == []


def test_allows_unchanged_crlf_line_endings(tmp_path):
    old = "def count(items):\r\n    return len(items)\r\n"
    new = "def count(items):\r\n    return sum(1 for _ in items)\r\n"
    project, snapshot, backups, manifest, target = setup_project(tmp_path, text=old)
    model = FakeModel([proposal_call("app.py", make_diff(old, new))])
    approved = editing.approve_edit(editing.prepare_edit(project, manifest, snapshot, parse(model)), "YES")
    editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_bytes() == new.encode("utf-8")


def test_displayed_diff_handles_missing_final_newline(tmp_path):
    old = "def count(items):\n    return len(items)"
    new = "def count(items):\n    return sum(1 for _ in items)"
    project, snapshot, backups, manifest, target = setup_project(tmp_path, text=old)
    model = FakeModel([proposal_call("app.py", make_diff(old, new))])
    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert "\\ No newline at end of file" in approval.diff_text
    approved = editing.approve_edit(approval, "YES")
    result = editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_bytes() == new.encode("utf-8")

    target.write_bytes(result.backup_path.read_bytes())
    roundtrip = FakeModel([proposal_call("app.py", approval.diff_text)])
    assert editing.prepare_edit(project, manifest, snapshot, parse(roundtrip)).new_bytes == new.encode("utf-8")


def test_approval_works_once_even_if_file_is_restored(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "VALUE = 2\n"))])
    approved = editing.approve_edit(editing.prepare_edit(project, manifest, snapshot, parse(model)), "YES")
    result = editing.apply_edit(project, manifest, snapshot, approved, backups)
    target.write_bytes(result.backup_path.read_bytes())

    with pytest.raises(editing.EditingError, match="not issued by approve_edit"):
        editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_bytes() == old.encode("utf-8")


def test_forged_approval_object_is_refused(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "VALUE = 2\n"))])
    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))
    forged = dataclasses.replace(approval, approved=True)
    with pytest.raises(editing.EditingError, match="not issued by approve_edit"):
        editing.apply_edit(project, manifest, snapshot, forged, backups)
    assert target.read_bytes() == old.encode("utf-8")


def test_zero_old_count_hunk_inserts_after_given_line(tmp_path):
    old = "one\ntwo\nthree\n"
    new = "one\ntwo\ninserted\nthree\n"
    project, snapshot, backups, manifest, target = setup_project(tmp_path, text=old)
    diff = "--- a/app.py\n+++ b/app.py\n@@ -2,0 +3,1 @@\n+inserted\n"
    model = FakeModel([proposal_call("app.py", diff)])
    approved = editing.approve_edit(editing.prepare_edit(project, manifest, snapshot, parse(model)), "YES")
    editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_text(encoding="utf-8") == new


def test_prepare_edit_refuses_when_real_file_differs_from_snapshot(tmp_path):
    old = "def count(items):\n    return len(items)\n"
    local = old + "# local change\n"
    project, snapshot, backups, manifest, target = setup_project(tmp_path, text=old)
    target.write_text(local, encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(local, local + "VALUE = 2\n"))])
    with pytest.raises(editing.EditingError, match="snapshot"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_text(encoding="utf-8") == local
    assert list(backups.iterdir()) == []


def test_two_hunks_of_different_sizes_all_apply(tmp_path):
    old = "".join(f"line-{idx:02d}\n" for idx in range(1, 21))
    expected = "".join(
        [
            "line-01\n",
            "alpha\n",
            *(f"line-{idx:02d}\n" for idx in range(3, 15)),
            "beta-1\n",
            "beta-2\n",
            "line-19\n",
            "line-20\n",
        ]
    )
    project, snapshot, backups, manifest, target = setup_project(tmp_path, text=old)
    model = FakeModel([proposal_call("app.py", make_diff(old, expected))])
    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert approval.diff_text.count("@@ ") == 2
    approved = editing.approve_edit(approval, "YES")
    editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_text(encoding="utf-8") == expected


def test_three_hunks_of_different_sizes_all_apply(tmp_path):
    old = "".join(f"line-{idx:02d}\n" for idx in range(1, 31))
    expected = "".join(
        [
            "line-01\n",
            "a1\n",
            "a2\n",
            "a3\n",
            *(f"line-{idx:02d}\n" for idx in range(3, 12)),
            "b1\n",
            *(f"line-{idx:02d}\n" for idx in range(16, 24)),
            "c1\n",
            "c2\n",
            *(f"line-{idx:02d}\n" for idx in range(25, 31)),
        ]
    )
    project, snapshot, backups, manifest, target = setup_project(tmp_path, text=old)
    model = FakeModel([proposal_call("app.py", make_diff(old, expected))])
    approval = editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert approval.diff_text.count("@@ ") == 3
    approved = editing.approve_edit(approval, "YES")
    editing.apply_edit(project, manifest, snapshot, approved, backups)
    assert target.read_text(encoding="utf-8") == expected


def test_refuses_u2028_line_separator(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "value = \u2028\n"))])
    with pytest.raises(editing.EditingError, match="Unsafe characters"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_bytes() == old.encode("utf-8")


def test_refuses_u2029_paragraph_separator(tmp_path):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_text(encoding="utf-8")
    model = FakeModel([proposal_call("app.py", make_diff(old, old + "value = \u2029\n"))])
    with pytest.raises(editing.EditingError, match="Unsafe characters"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_bytes() == old.encode("utf-8")


def test_prepare_edit_accepts_wrong_hunk_counts_and_start(tmp_path):
    import re

    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old_text = target.read_text(encoding="utf-8")
    new_text = "def count(items):\n    return sum(1 for _ in items)\n"
    diff = make_diff(old_text, new_text)
    mangled, count = re.subn(r"^@@ .* @@$", "@@ -99,99 +42,77 @@", diff, count=1, flags=re.MULTILINE)
    assert count == 1

    approval = editing.prepare_edit(
        project, manifest, snapshot, parse(FakeModel([proposal_call("app.py", mangled)]))
    )
    assert approval.new_bytes == new_text.encode("utf-8")
    # The user sees (and approves) the exact recomputed final diff.
    assert approval.diff_text == editing.build_display_diff(
        old_text.encode("utf-8"), new_text.encode("utf-8"), "app.py"
    )


@pytest.mark.parametrize(
    "bad_diff",
    [
        # Wrong context line.
        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def wrong(items):\n-    return len(items)\n+    return sum(1 for _ in items)\n",
        # Wrong removed line.
        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def count(items):\n-    return 999\n+    return sum(1 for _ in items)\n",
    ],
)
def test_prepare_edit_rejects_wrong_context_or_removed_line_exactly(tmp_path, bad_diff):
    project, snapshot, backups, manifest, target = setup_project(tmp_path)
    old = target.read_bytes()
    model = FakeModel([proposal_call("app.py", bad_diff)])
    with pytest.raises(editing.EditingError, match="do not match the current file exactly"):
        editing.prepare_edit(project, manifest, snapshot, parse(model))
    assert target.read_bytes() == old
    assert list(backups.iterdir()) == []
