import pytest

from aura.sandbox import SandboxLimits, copy_confirmed_files, run_sandboxed

MB = 1024 * 1024
MANY = "for i in range(40): open(f'f{i}', 'wb').write(b'x' * 100_000)"


def run(tmp_path, code, **limits):
    project = tmp_path / "project"
    project.mkdir()
    (project / "a.py").write_text("x = 1\n")
    copy = tmp_path / "copy"
    copy_confirmed_files(project, ["a.py"], copy)
    return run_sandboxed(copy, ["python3", "-c", code], limits=SandboxLimits(**limits))


@pytest.mark.parametrize("tail", ["", "\nimport time; time.sleep(5)"])
def test_many_files_hit_disk_limit(tmp_path, tail):
    result = run(tmp_path, MANY + tail, disk_bytes=MB)
    assert result.disk_capped and result.output_capped
    assert result.exit_code != 0


def test_single_file_size_is_capped(tmp_path):
    result = run(tmp_path, "open('big', 'wb').write(b'x' * 2_000_000)", file_size_bytes=MB)
    assert result.exit_code != 0
    assert (tmp_path / "copy" / "big").stat().st_size <= MB


def test_small_run_is_not_capped(tmp_path):
    result = run(tmp_path, "open('ok', 'w').write('ok')")
    assert result.exit_code == 0 and not result.disk_capped
