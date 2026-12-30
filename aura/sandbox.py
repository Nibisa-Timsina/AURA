"""Fail-closed bubblewrap sandbox over a temporary copy of confirmed files."""

from __future__ import annotations

import os
import selectors
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import settings
from .tools import _secret_content_reason, _secret_name_reason


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxLimits:
    timeout_seconds: float = 10.0
    memory_bytes: int = 128 * 1024 * 1024
    max_tasks: int = 16
    output_limit_bytes: int = 64 * 1024
    disk_bytes: int = 64 * 1024 * 1024
    max_entries: int = 2000
    file_size_bytes: int = 16 * 1024 * 1024


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    output: str
    timed_out: bool
    output_capped: bool
    redacted: bool
    unit_name: str
    disk_capped: bool = False


_CONFIRMED_COPIES: set[Path] = set()
_POPEN_ENV_KEYS = (
    "PATH",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
)

_STARTUP_ERROR_MARKERS = (
    "Failed to connect to bus",
    "Failed to create bus",
    "Failed to run",
    "bwrap:",
    "systemd-run:",
)


def _relative_path(rel: str) -> Path:
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/") or ":" in rel:
        raise SandboxError(f"Invalid confirmed file path: {rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise SandboxError(f"Invalid confirmed file path: {rel!r}")
    return Path(*parts)


def _refuse_symlink_components(root: Path, rel: Path) -> None:
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise SandboxError(f"Symlink refused in confirmed file: {rel.as_posix()}")


def copy_confirmed_files(project_root: Path, confirmed_files: Iterable[str], destination: Path) -> tuple[str, ...]:
    root = Path(project_root).resolve(strict=True)
    dest = Path(destination)
    if dest.exists():
        raise SandboxError("Sandbox copy destination must be fresh.")
    dest.mkdir(parents=True)
    try:
        copied: list[str] = []
        for raw_rel in confirmed_files:
            rel = _relative_path(raw_rel)
            name_reason = _secret_name_reason(rel)
            if name_reason is not None:
                raise SandboxError(f"Secret filename refused for {rel.as_posix()}: {name_reason}")
            _refuse_symlink_components(root, rel)
            source = root / rel
            if not source.is_file():
                raise SandboxError(f"Confirmed file is missing or not a regular file: {rel.as_posix()}")
            data = source.read_bytes()
            if len(data) > settings.MAX_FILE_BYTES:
                raise SandboxError(f"Confirmed file exceeds {settings.MAX_FILE_BYTES} bytes: {rel.as_posix()}")
            reason = _secret_content_reason(data.decode("utf-8", errors="replace"), "sandbox-file.ini")
            if reason is not None:
                raise SandboxError(f"Secret screening failed for {rel.as_posix()}: {reason}")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            copied.append(rel.as_posix())
        _CONFIRMED_COPIES.add(dest.resolve())
        return tuple(copied)
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def screen_sandbox_output(text: str) -> tuple[str, bool]:
    reason = _secret_content_reason(text, "sandbox-output.ini")
    if reason is not None:
        return "[SANDBOX OUTPUT REDACTED: secret-detection rule matched]", True
    return text, False


def _require_provenance(temp_copy: Path) -> Path:
    try:
        copy_dir = Path(temp_copy).resolve(strict=True)
    except OSError as exc:
        raise SandboxError("Refusing folder not created by copy_confirmed_files") from exc
    if not copy_dir.is_dir() or copy_dir not in _CONFIRMED_COPIES:
        raise SandboxError("Refusing folder not created by copy_confirmed_files")
    return copy_dir


def _require_tools() -> None:
    for name in ("systemd-run", "systemctl", "bwrap", "prlimit"):
        if shutil.which(name) is None:
            raise SandboxError(f"Required sandbox tool missing: {name}")


def _minimal_env() -> dict[str, str]:
    return {key: os.environ[key] for key in _POPEN_ENV_KEYS if key in os.environ}


def build_sandbox_argv(
    temp_copy: Path,
    argv: Sequence[str],
    unit_name: str,
    limits: SandboxLimits,
    testlib_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> list[str]:
    if not argv or not all(isinstance(arg, str) for arg in argv):
        raise SandboxError("Sandbox command must be a non-empty list of strings.")
    copy_dir = _require_provenance(temp_copy)
    extra: list[str] = []
    if testlib_dir is not None:
        try:
            lib_dir = Path(testlib_dir).resolve(strict=True)
        except OSError as exc:
            raise SandboxError("Test library directory is missing.") from exc
        if not lib_dir.is_dir():
            raise SandboxError("Test library directory is not a directory.")
        extra = ["--setenv", "PYTHONPATH", "/aura-testlib", "--ro-bind", str(lib_dir), "/aura-testlib"]
    if extra_env is not None:
        if not isinstance(extra_env, dict):
            raise SandboxError("Sandbox environment overrides must be a dict.")
        for key, value in sorted(extra_env.items()):
            if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                raise SandboxError(f"Invalid sandbox environment variable name: {key!r}")
            if not isinstance(value, str) or "\0" in value:
                raise SandboxError(f"Invalid sandbox environment variable value for: {key!r}")
            extra.extend(["--setenv", key, value])
    return [
        "systemd-run", "--user", "--scope", "--quiet", f"--unit={unit_name}",
        "-p", "MemoryAccounting=yes",
        "-p", f"MemoryMax={limits.memory_bytes}",
        "-p", "MemorySwapMax=0",
        "-p", f"TasksMax={limits.max_tasks}",
        "--", "prlimit", f"--fsize={limits.file_size_bytes}", "--", "bwrap",
        "--clearenv", "--unshare-user", "--unshare-pid", "--unshare-ipc",
        "--unshare-net", "--new-session", "--die-with-parent",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--ro-bind", "/bin", "/bin",
        "--dev", "/dev",
        "--proc", "/proc",
        "--size", str(limits.disk_bytes), "--tmpfs", "/tmp",
        *extra,
        "--bind", str(copy_dir), str(copy_dir),
        "--chdir", str(copy_dir),
        "--", *argv,
    ]


def _kill_scope(unit_name: str, proc: subprocess.Popen[bytes] | None) -> None:
    try:
        subprocess.run(
            ["systemctl", "--user", "kill", "--kill-who=all", "-s", "SIGKILL", unit_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        pass
    if proc is not None:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _over_disk_limit(root: Path, limits: SandboxLimits) -> bool:
    total = entries = 0
    pending = [str(root)]
    while pending:
        try:
            with os.scandir(pending.pop()) as found:
                for entry in found:
                    try:
                        info = entry.stat(follow_symlinks=False)
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    entries += 1
                    total += info.st_blocks * 512
                    if total > limits.disk_bytes or entries > limits.max_entries:
                        return True
                    if is_dir:
                        pending.append(entry.path)
        except FileNotFoundError:
            continue
        except OSError:
            return True  # cannot inspect: fail closed
    return False


def run_sandboxed(
    temp_copy: Path,
    argv: Sequence[str],
    *,
    limits: SandboxLimits | None = None,
    testlib_dir: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> SandboxResult:
    copy_dir = _require_provenance(temp_copy)
    _require_tools()
    limits = limits or SandboxLimits()
    unit_name = f"aura-sandbox-{uuid.uuid4().hex}.scope"
    cmd = build_sandbox_argv(copy_dir, argv, unit_name, limits, testlib_dir, extra_env)
    proc: subprocess.Popen[bytes] | None = None
    selector: selectors.DefaultSelector | None = None
    chunks: list[bytes] = []
    total = 0
    capped = False
    timed_out = False
    disk_capped = False
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                env=_minimal_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as exc:
            raise SandboxError(f"Sandbox launch failed: {exc}") from exc

        assert proc.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + limits.timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if _over_disk_limit(copy_dir, limits):
                disk_capped = True
                break
            for key, _ in selector.select(timeout=min(0.2, remaining)):
                data = key.fileobj.read1(4096)
                if not data:
                    selector.unregister(key.fileobj)
                    continue
                allowed = limits.output_limit_bytes - total
                if allowed <= 0:
                    capped = True
                    break
                if len(data) > allowed:
                    chunks.append(data[:allowed])
                    total += allowed
                    capped = True
                    break
                chunks.append(data)
                total += len(data)
            if capped:
                break
            if proc.poll() is not None and not selector.get_map():
                break
        if timed_out or capped or disk_capped:
            _kill_scope(unit_name, proc)
        else:
            proc.wait()

        disk_capped = disk_capped or _over_disk_limit(copy_dir, limits)
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        output, redacted = screen_sandbox_output(raw)
        exit_code = proc.returncode if proc.returncode is not None else -1
        if disk_capped and exit_code == 0:
            exit_code = -9
        if exit_code != 0 and not redacted and any(marker in output for marker in _STARTUP_ERROR_MARKERS):
            raise SandboxError(f"Sandbox failed to start: {output.strip()[:300]}")
        if timed_out or capped:
            output += f"\n[AURA SANDBOX STOPPED: timeout={timed_out} output_cap={capped}]"
        if disk_capped:
            output += "\n[AURA SANDBOX STOPPED: disk limit]"
        return SandboxResult(
            exit_code=exit_code,
            output=output,
            timed_out=timed_out,
            output_capped=capped or disk_capped,
            disk_capped=disk_capped,
            redacted=redacted,
            unit_name=unit_name,
        )
    finally:
        if selector is not None:
            selector.close()
        if proc is not None and proc.stdout is not None:
            proc.stdout.close()
        _kill_scope(unit_name, proc)
