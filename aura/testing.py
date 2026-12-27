"""Fixed-command pytest execution inside the existing bwrap sandbox."""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from dataclasses import dataclass
from enum import Enum
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

from packaging.requirements import Requirement

from . import sandbox
from .editing import sanitize_display
from .sandbox import _refuse_symlink_components


class TestRunError(RuntimeError):
    pass


class TestRunStatus(str, Enum):
    __test__ = False

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    COULD_NOT_RUN = "could-not-run"


FIXED_COMMAND = ("python3", "-m", "pytest")
FIXED_TESTLIB_PACKAGES = ("pytest", "pluggy", "iniconfig", "packaging", "pygments")
MAX_TESTLIB_FILE_BYTES = 2 * 1024 * 1024
MAX_TESTLIB_TOTAL_BYTES = 32 * 1024 * 1024

_COULD_NOT_RUN_MARKERS = (
    "ERROR collecting",
    "ERROR: file or directory not found",
    "ImportError while importing test module",
    "No module named pytest",
    "No module named pluggy",
    "No module named iniconfig",
    "No module named packaging",
    "No module named pygments",
    "INTERNALERROR>",
    "no tests ran",
)


@dataclass(frozen=True)
class TestRunResult:
    status: TestRunStatus
    exit_code: int
    output: str
    redacted: bool
    timed_out: bool
    output_capped: bool
    passed: int
    failed: int
    skipped: int
    errors: int
    reason: str
    unit_name: str


def _safe_output(text: str) -> str:
    screened, _ = sandbox.screen_sandbox_output(text)
    return sanitize_display(screened)


def verify_testlib_metadata() -> tuple[str, ...]:
    requirements = metadata.requires("pytest") or []
    required: set[str] = set()
    for raw in requirements:
        req = Requirement(raw)
        if req.marker is not None and not req.marker.evaluate():
            continue
        if req.name.lower() != "pytest":
            required.add(req.name.lower())
    expected = set(FIXED_TESTLIB_PACKAGES) - {"pytest"}
    if required != expected:
        raise TestRunError(
            f"pytest dependency metadata changed: expected {sorted(expected)}, found {sorted(required)}"
        )
    return FIXED_TESTLIB_PACKAGES


def create_testlib(destination: Path) -> Path:
    dest = Path(destination)
    if dest.exists():
        raise TestRunError("Test library destination must be fresh.")
    dest.mkdir(parents=True)
    total = 0
    try:
        for package in FIXED_TESTLIB_PACKAGES:
            dist = metadata.distribution(package)
            lib_root = Path(dist.locate_file("")).resolve(strict=True)
            for rel_file in dist.files or []:
                if ".." in rel_file.parts or "__pycache__" in rel_file.parts or rel_file.suffix == ".pyc":
                    continue
                rel = PurePosixPath(rel_file.as_posix())
                if not rel.parts or any(part in {"", ".", ".."} for part in rel.parts):
                    raise TestRunError(f"Invalid library file path: {rel_file}")
                _refuse_symlink_components(lib_root, Path(*rel.parts))
                source = lib_root / Path(*rel.parts)
                if source.is_symlink() or not source.is_file():
                    raise TestRunError(f"Symlink or non-regular file refused in {package}: {rel.as_posix()}")
                data = source.read_bytes()
                if len(data) > MAX_TESTLIB_FILE_BYTES or total + len(data) > MAX_TESTLIB_TOTAL_BYTES:
                    raise TestRunError(f"Test library file exceeds its size limit: {package}/{rel.as_posix()}")
                target = dest / Path(*rel.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                total += len(data)
        return dest
    except (metadata.PackageNotFoundError, sandbox.SandboxError, OSError, ValueError) as exc:
        shutil.rmtree(dest, ignore_errors=True)
        raise TestRunError(f"Could not prepare pytest libraries: {exc}") from exc
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _summary_counts(output: str) -> tuple[int, int, int, int]:
    lines = [line for line in output.splitlines() if re.search(r"\b\d+ (?:passed|failed|skipped|errors?)\b", line)]
    summary = lines[-1] if lines else ""

    def count(word: str) -> int:
        match = re.search(rf"\b(\d+) {word}\b", summary)
        return int(match.group(1)) if match else 0

    return count("passed"), count("failed"), count("skipped"), count(r"errors?")


def _classify(result: sandbox.SandboxResult) -> TestRunResult:
    passed, failed, skipped, errors = _summary_counts(result.output)
    if result.output_capped:
        status, reason = TestRunStatus.COULD_NOT_RUN, "sandbox output cap stopped the run"
    elif result.redacted:
        status, reason = TestRunStatus.COULD_NOT_RUN, "output redacted; result cannot be determined"
    elif result.timed_out:
        status, reason = TestRunStatus.TIMED_OUT, "sandbox timeout stopped the run"
    elif (
        result.exit_code not in {0, 1}
        or any(marker in result.output for marker in _COULD_NOT_RUN_MARKERS)
    ):
        status, reason = TestRunStatus.COULD_NOT_RUN, "pytest could not be started, was killed, or tests could not be collected"
    elif result.exit_code == 0 and passed > 0 and failed == 0 and errors == 0:
        status, reason = TestRunStatus.PASSED, "pytest passed"
    elif result.exit_code == 0:
        status, reason = TestRunStatus.COULD_NOT_RUN, "no tests passed; skipped tests are not a pass"
    else:
        status, reason = TestRunStatus.FAILED, "one or more tests failed"
    return TestRunResult(
        status=status,
        exit_code=result.exit_code,
        output=_safe_output(result.output),
        redacted=result.redacted,
        timed_out=result.timed_out,
        output_capped=result.output_capped,
        passed=passed,
        failed=failed,
        skipped=skipped,
        errors=errors,
        reason=reason,
        unit_name=result.unit_name,
    )


def _could_not_run(reason: str) -> TestRunResult:
    return TestRunResult(
        status=TestRunStatus.COULD_NOT_RUN,
        exit_code=-1,
        output=_safe_output(reason),
        redacted=False,
        timed_out=False,
        output_capped=False,
        passed=0,
        failed=0,
        skipped=0,
        errors=0,
        reason="pytest could not be started or libraries are missing",
        unit_name="",
    )


def run_pytest(
    project_root: Path,
    confirmed_files: Sequence[str],
    typed_confirmation: str,
    *,
    limits: sandbox.SandboxLimits | None = None,
    expected_hashes: Mapping[str, str] | None = None,
) -> TestRunResult:
    if typed_confirmation != "YES":
        raise TestRunError("Exact YES confirmation required before each pytest run.")
    parent = Path(tempfile.mkdtemp(prefix="aura-pytest-"))
    project_copy = parent / "project"
    testlib_dir = parent / "testlib"
    try:
        sandbox.copy_confirmed_files(project_root, confirmed_files, project_copy)
        if expected_hashes is not None:
            copied_hashes = {
                path.relative_to(project_copy).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(project_copy.rglob("*"))
                if path.is_file()
            }
            expected = {relative: expected_hashes[relative] for relative in confirmed_files}
            if copied_hashes != expected:
                raise TestRunError("Confirmed file hashes changed before sandbox copy; pytest was not run.")
        verify_testlib_metadata()
        create_testlib(testlib_dir)
        result = sandbox.run_sandboxed(
            project_copy,
            FIXED_COMMAND,
            limits=limits,
            testlib_dir=testlib_dir,
            extra_env={"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
        return _classify(result)
    except (sandbox.SandboxError, TestRunError) as exc:
        return _could_not_run(str(exc))
    finally:
        shutil.rmtree(parent, ignore_errors=True)
