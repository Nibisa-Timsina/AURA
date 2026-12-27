"""Real-bwrap tests for fixed-command pytest execution."""

from __future__ import annotations

import inspect
import shutil
from importlib import metadata
from pathlib import Path

import pytest

from aura import sandbox, testing
from aura.testing import TestRunStatus

FAST_LIMITS = sandbox.SandboxLimits(
    timeout_seconds=20.0,
    memory_bytes=256 * 1024 * 1024,
    max_tasks=16,
    output_limit_bytes=32 * 1024,
)


def setup_fixture(tmp_path: Path, test_text: str):
    project = tmp_path / "project"
    project.mkdir(parents=True)
    (project / "test_sample.py").write_text(test_text, encoding="utf-8")
    return project, ["test_sample.py"]


def test_metadata_matches_fixed_testlib_packages():
    assert testing.verify_testlib_metadata() == testing.FIXED_TESTLIB_PACKAGES
    assert "pygments" in testing.FIXED_TESTLIB_PACKAGES


def test_fixed_command_has_no_model_arguments():
    assert testing.FIXED_COMMAND == ("python3", "-m", "pytest")
    assert set(inspect.signature(testing.run_pytest).parameters) == {
        "project_root", "confirmed_files", "typed_confirmation", "limits", "expected_hashes"
    }


def test_outside_pytest_plugins_cannot_load(tmp_path, monkeypatch):
    project, files = setup_fixture(tmp_path, "def test_ok():\n    assert True\n")
    real_create_testlib = testing.create_testlib

    def create_with_fake_plugin(dest):
        lib_dir = real_create_testlib(dest)
        (lib_dir / "outside_probe.py").write_text(
            "def pytest_configure(config):\n"
            "    raise RuntimeError('OUTSIDE PLUGIN LOADED')\n",
            encoding="utf-8",
        )
        dist = lib_dir / "outside_probe-0.1.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: outside-probe\nVersion: 0.1\n",
            encoding="utf-8",
        )
        (dist / "entry_points.txt").write_text(
            "[pytest11]\noutside_probe = outside_probe\n",
            encoding="utf-8",
        )
        return lib_dir

    monkeypatch.setattr(testing, "create_testlib", create_with_fake_plugin)
    seen_argv = []
    real_build = sandbox.build_sandbox_argv

    def recording_build(*args, **kwargs):
        argv = real_build(*args, **kwargs)
        seen_argv.append(argv)
        return argv

    monkeypatch.setattr(sandbox, "build_sandbox_argv", recording_build)
    result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    assert seen_argv
    argv = seen_argv[0]
    assert any(argv[i:i + 3] == ["--setenv", "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1"] for i in range(len(argv) - 2))
    assert result.status == TestRunStatus.PASSED, result.output
    assert "OUTSIDE PLUGIN LOADED" not in result.output


def test_passed_failed_and_skipped_are_distinct(tmp_path):
    passing, files = setup_fixture(tmp_path, "def test_ok():\n    assert 1 + 1 == 2\n")
    ok = testing.run_pytest(passing, files, "YES", limits=FAST_LIMITS)
    assert ok.status == TestRunStatus.PASSED
    assert ok.passed == 1 and ok.failed == 0 and ok.skipped == 0

    failing, files = setup_fixture(tmp_path / "fail", "def test_bad():\n    assert 1 == 2\n")
    bad = testing.run_pytest(failing, files, "YES", limits=FAST_LIMITS)
    assert bad.status == TestRunStatus.FAILED
    assert bad.failed == 1 and bad.status != TestRunStatus.PASSED

    skipped, files = setup_fixture(
        tmp_path / "skip",
        'import pytest\n@pytest.mark.skip(reason="later")\ndef test_skip():\n    assert True\n',
    )
    skipped_result = testing.run_pytest(skipped, files, "YES", limits=FAST_LIMITS)
    assert skipped_result.status == TestRunStatus.COULD_NOT_RUN
    assert skipped_result.skipped == 1 and skipped_result.passed == 0
    assert skipped_result.status != TestRunStatus.PASSED


def test_timed_out_is_distinct(tmp_path):
    project, files = setup_fixture(tmp_path, "import time\ndef test_sleep():\n    time.sleep(30)\n")
    short = sandbox.SandboxLimits(timeout_seconds=2.0, memory_bytes=256 * 1024 * 1024, max_tasks=16, output_limit_bytes=8192)
    result = testing.run_pytest(project, files, "YES", limits=short)
    assert result.status == TestRunStatus.TIMED_OUT
    assert result.timed_out is True


def test_could_not_run_on_collection_error(tmp_path):
    project, files = setup_fixture(tmp_path, "import nonexistent_aura_module_xyz\ndef test_x():\n    pass\n")
    result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert result.status != TestRunStatus.FAILED


def test_could_not_run_when_dependency_missing(tmp_path, monkeypatch):
    project, files = setup_fixture(tmp_path, "def test_ok():\n    assert True\n")
    real_distribution = metadata.distribution

    def missing(name):
        if name == "pygments":
            raise metadata.PackageNotFoundError(name)
        return real_distribution(name)

    monkeypatch.setattr(testing.metadata, "distribution", missing)
    result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert "pygments" in result.output


@pytest.mark.parametrize("typed", ["NO", "yes", " YES ", "", "YES\n"])
def test_exact_yes_required_before_each_run(tmp_path, monkeypatch, typed):
    project, files = setup_fixture(tmp_path, "def test_ok():\n    assert True\n")
    called = []
    monkeypatch.setattr(testing.sandbox, "copy_confirmed_files", lambda *args: called.append(args))
    with pytest.raises(testing.TestRunError, match="YES"):
        testing.run_pytest(project, files, typed, limits=FAST_LIMITS)
    assert called == []


@pytest.mark.parametrize("error", [KeyboardInterrupt, sandbox.SandboxError("boom")])
def test_fresh_copy_and_testlib_deleted_on_error_and_ctrl_c(tmp_path, monkeypatch, error):
    project, files = setup_fixture(tmp_path, "def test_ok():\n    assert True\n")
    seen = {}

    def fail_run(temp_copy, argv, *, limits=None, testlib_dir=None, extra_env=None):
        seen["project_copy"] = Path(temp_copy)
        seen["testlib_dir"] = Path(testlib_dir)
        raise error

    monkeypatch.setattr(testing.sandbox, "run_sandboxed", fail_run)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    else:
        result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
        assert result.status == TestRunStatus.COULD_NOT_RUN
    assert seen["project_copy"].exists() is False
    assert seen["testlib_dir"].exists() is False
    assert seen["project_copy"].parent.exists() is False


def test_setenv_and_readonly_mount_without_libraries_in_project_copy(tmp_path):
    project, files = setup_fixture(
        tmp_path,
        "import os\n\ndef test_pythonpath():\n    assert os.environ.get('PYTHONPATH') == '/aura-testlib'\n",
    )
    lib_dir = tmp_path / "testlib"
    testing.create_testlib(lib_dir)
    copy_dir = tmp_path / "copy"
    sandbox.copy_confirmed_files(project, files, copy_dir)
    argv = sandbox.build_sandbox_argv(copy_dir, testing.FIXED_COMMAND, "aura-unit.scope", FAST_LIMITS, lib_dir)
    assert ["--setenv", "PYTHONPATH", "/aura-testlib"] == argv[argv.index("--setenv"):argv.index("--setenv") + 3]
    assert ["--ro-bind", str(lib_dir), "/aura-testlib"] == argv[argv.index("--ro-bind", argv.index("--setenv")):argv.index("--ro-bind", argv.index("--setenv")) + 3]
    assert list(copy_dir.rglob("pytest")) == []
    shutil.rmtree(copy_dir, ignore_errors=True)
    shutil.rmtree(lib_dir, ignore_errors=True)


def test_sandboxed_code_cannot_modify_aura_testlib(tmp_path):
    project, files = setup_fixture(
        tmp_path,
        "import pytest\nfrom pathlib import Path\n\n"
        "def test_read_only():\n"
        "    target = Path('/aura-testlib/pytest/__init__.py')\n"
        "    assert target.is_file()\n"
        "    with pytest.raises(OSError):\n"
        "        target.write_text('corrupted')\n",
    )
    result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    assert result.status == TestRunStatus.PASSED
    assert result.passed == 1

    lib_dir = tmp_path / "testlib-direct"
    testing.create_testlib(lib_dir)
    copy_dir = tmp_path / "copy-direct"
    sandbox.copy_confirmed_files(project, files, copy_dir)
    before = (lib_dir / "pytest" / "__init__.py").read_bytes()
    write = sandbox.run_sandboxed(
        copy_dir,
        ["/usr/bin/python3", "-c", "open('/aura-testlib/pytest/__init__.py', 'w').write('x')"],
        limits=FAST_LIMITS,
        testlib_dir=lib_dir,
    )
    assert write.exit_code != 0
    assert "Read-only file system" in write.output or "Permission denied" in write.output
    assert (lib_dir / "pytest" / "__init__.py").read_bytes() == before
    shutil.rmtree(copy_dir, ignore_errors=True)
    shutil.rmtree(lib_dir, ignore_errors=True)


def test_output_screened_and_can_never_approve(tmp_path):
    project, files = setup_fixture(
        tmp_path,
        'def test_secret():\n    print("sk-" + "abcdefghijklmnopqrstuvwxyz")\n    assert False\n',
    )
    result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    assert result.redacted is True
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in result.output
    assert "[SANDBOX OUTPUT REDACTED" in result.output
    assert not hasattr(result, "approved")


def test_library_refuses_symlinks(tmp_path, monkeypatch):
    fake_root = tmp_path / "fake-site-packages"
    pkg = fake_root / "pkg"
    pkg.mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    (pkg / "link.py").symlink_to(outside)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    symlinked = Path(pkg / "link.py")

    class FakeFile:
        def __init__(self, rel):
            self._rel = rel
            self.parts = Path(rel).parts
        def as_posix(self):
            return self._rel
        @property
        def suffix(self):
            return Path(self._rel).suffix

    class FakeDist:
        files = [FakeFile("pkg/__init__.py"), FakeFile("pkg/link.py")]
        def locate_file(self, _path=""):
            return fake_root

    monkeypatch.setattr(testing.metadata, "distribution", lambda _name: FakeDist())
    with pytest.raises(testing.TestRunError, match="Symlink"):
        testing.create_testlib(tmp_path / "badlib")
    assert symlinked.is_symlink()
    assert not (tmp_path / "badlib").exists()


def test_project_screening_rules_are_unchanged(tmp_path):
    project, files = setup_fixture(tmp_path, "def test_ok():\n    assert True\n")
    (project / ".env").write_text("A=1\n", encoding="utf-8")
    result = testing.run_pytest(project, [*files, ".env"], "YES", limits=FAST_LIMITS)
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert "Secret filename refused" in result.output

    secret_project, secret_files = setup_fixture(
        tmp_path / "secret", 'KEY = "sk-abcdefghijklmnopqrstuvwxyz"\ndef test_ok():\n    assert True\n'
    )
    result = testing.run_pytest(secret_project, secret_files, "YES", limits=FAST_LIMITS)
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert "Secret screening failed" in result.output


def fake_result(exit_code=0, output="", *, timed_out=False, output_capped=False, redacted=False):
    return sandbox.SandboxResult(
        exit_code=exit_code,
        output=output,
        timed_out=timed_out,
        output_capped=output_capped,
        redacted=redacted,
        unit_name="unit.scope",
    )


def test_memory_limit_kill_is_could_not_run(tmp_path):
    project, files = setup_fixture(
        tmp_path,
        "def test_alloc():\n"
        "    data = bytearray(100 * 1024 * 1024)\n"
        "    for idx in range(0, len(data), 4096):\n"
        "        data[idx] = 1\n",
    )
    limits = sandbox.SandboxLimits(
        timeout_seconds=20.0,
        memory_bytes=32 * 1024 * 1024,
        max_tasks=16,
        output_limit_bytes=32 * 1024,
    )
    result = testing.run_pytest(project, files, "YES", limits=limits)
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert result.status != TestRunStatus.FAILED

    classified = testing._classify(fake_result(exit_code=137, output="Killed"))
    assert classified.status == TestRunStatus.COULD_NOT_RUN


def test_output_cap_is_could_not_run(tmp_path):
    project, files = setup_fixture(tmp_path, "def test_noisy():\n    print('x' * 50000)\n    assert False\n")
    limits = sandbox.SandboxLimits(
        timeout_seconds=20.0,
        memory_bytes=256 * 1024 * 1024,
        max_tasks=16,
        output_limit_bytes=2048,
    )
    result = testing.run_pytest(project, files, "YES", limits=limits)
    assert result.output_capped is True
    assert result.status == TestRunStatus.COULD_NOT_RUN
    assert result.status != TestRunStatus.TIMED_OUT

    classified = testing._classify(fake_result(exit_code=-1, output_capped=True, timed_out=False))
    assert classified.status == TestRunStatus.COULD_NOT_RUN
    assert testing._classify(fake_result(exit_code=-1, output_capped=True, timed_out=True)).status == TestRunStatus.COULD_NOT_RUN


def test_summary_two_errors_counted(tmp_path):
    project, files = setup_fixture(
        tmp_path,
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def broken():\n"
        "    raise RuntimeError('boom')\n\n"
        "def test_one(broken):\n"
        "    pass\n\n"
        "def test_two(broken):\n"
        "    pass\n",
    )
    result = testing.run_pytest(project, files, "YES", limits=FAST_LIMITS)
    assert result.errors == 2

    classified = testing._classify(fake_result(exit_code=1, output="== 2 errors in 0.10s =="))
    assert classified.errors == 2
