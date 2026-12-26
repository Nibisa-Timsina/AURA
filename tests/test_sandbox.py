import os
import subprocess
import time

import pytest

from aura import sandbox, settings


SMALL_LIMITS = sandbox.SandboxLimits(
    timeout_seconds=5.0,
    memory_bytes=64 * 1024 * 1024,
    max_tasks=8,
    output_limit_bytes=4096,
)


def _make_work(tmp_path, files=("main.py",)):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    for name in files:
        (project / name).write_text("x = 1\n", encoding="utf-8")
    work = tmp_path / "work"
    sandbox.copy_confirmed_files(project, files, work)
    return project, work


def _scope_active(unit_name):
    result = subprocess.run(
        ["systemctl", "--user", "is-active", unit_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() == "active"


def test_copy_confirmed_files_screens_content_and_refuses_symlinks(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("y = 2\n", encoding="utf-8")
    (project / "link.py").symlink_to(outside)
    (project / "config_values.py").write_text('API_KEY = "sk-abcdefghijklmnopqrstuvwxyz"\n', encoding="utf-8")
    (project / ".env").write_text("GEMINI_API_KEY=fake-value-123456\n", encoding="utf-8")
    (project / "big.py").write_text("x = '" + "a" * (settings.MAX_FILE_BYTES + 1) + "'\n", encoding="utf-8")

    with pytest.raises(sandbox.SandboxError, match="Symlink refused"):
        sandbox.copy_confirmed_files(project, ["main.py", "link.py"], tmp_path / "work1")
    with pytest.raises(sandbox.SandboxError, match="Secret filename refused"):
        sandbox.copy_confirmed_files(project, [".env"], tmp_path / "work0")
    with pytest.raises(sandbox.SandboxError, match="Secret screening failed"):
        sandbox.copy_confirmed_files(project, ["config_values.py"], tmp_path / "work2")
    with pytest.raises(sandbox.SandboxError, match="exceeds"):
        sandbox.copy_confirmed_files(project, ["big.py"], tmp_path / "work3")
    with pytest.raises(sandbox.SandboxError, match="Invalid confirmed file path"):
        sandbox.copy_confirmed_files(project, ["../outside.py"], tmp_path / "work4")
    assert not (tmp_path / "work1").exists()
    assert not (tmp_path / "work2").exists()

    work = tmp_path / "work_ok"
    assert sandbox.copy_confirmed_files(project, ["main.py"], work) == ("main.py",)
    assert (work / "main.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (work / "link.py").exists()


def test_sandbox_runs_real_bwrap_with_only_temp_copy(tmp_path):
    project, work = _make_work(tmp_path)
    script = (
        "import os, socket\n"
        "from pathlib import Path\n"
        f"original = Path({str(project)!r})\n"
        f"copy = Path({str(work)!r})\n"
        "assert os.environ.get('GEMINI_API_KEY') is None\n"
        "assert not Path('/home').exists()\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), 0.2)\n"
        "except OSError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('network reachable')\n"
        "assert not original.exists()\n"
        "try:\n"
        "    Path('/etc/aura_escape').write_text('x')\n"
        "except OSError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('system path writable')\n"
        "(copy / 'probe.txt').write_text('ok')\n"
        "print('SANDBOX-CHECK-OK')\n"
    )
    result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=SMALL_LIMITS)
    assert result.exit_code == 0, result.output
    assert "SANDBOX-CHECK-OK" in result.output
    assert not result.redacted and not result.timed_out and not result.output_capped
    assert (work / "probe.txt").read_text(encoding="utf-8") == "ok"
    assert (project / "main.py").read_text(encoding="utf-8") == "x = 1\n"


def test_sandbox_memory_limit_kills_run(tmp_path):
    _, work = _make_work(tmp_path)
    script = (
        "blocks = []\n"
        "for i in range(100):\n"
        "    b = bytearray(1024 * 1024)\n"
        "    for j in range(0, len(b), 4096): b[j] = 1\n"
        "    blocks.append(b)\n"
        "print('blocks', len(blocks))\n"
    )
    limits = sandbox.SandboxLimits(
        timeout_seconds=8.0,
        memory_bytes=32 * 1024 * 1024,
        max_tasks=8,
        output_limit_bytes=4096,
    )
    result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=limits)
    assert result.exit_code != 0
    assert "blocks 100" not in result.output
    assert not result.timed_out


def test_sandbox_process_limit_blocks_excess_threads(tmp_path):
    _, work = _make_work(tmp_path)
    script = (
        "import threading, time\n"
        "threads = []\n"
        "for _ in range(20):\n"
        "    t = threading.Thread(target=time.sleep, args=(2,))\n"
        "    t.start()\n"
        "    threads.append(t)\n"
        "print('threads', len(threads))\n"
    )
    limits = sandbox.SandboxLimits(
        timeout_seconds=8.0,
        memory_bytes=64 * 1024 * 1024,
        max_tasks=4,
        output_limit_bytes=4096,
    )
    result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=limits)
    assert result.exit_code != 0
    assert "can't start new thread" in result.output


def test_sandbox_timeout_kills_whole_scope(tmp_path):
    _, work = _make_work(tmp_path)
    limits = sandbox.SandboxLimits(
        timeout_seconds=1.0,
        memory_bytes=64 * 1024 * 1024,
        max_tasks=8,
        output_limit_bytes=4096,
    )
    started = time.monotonic()
    result = sandbox.run_sandboxed(
        work,
        ["/usr/bin/python3", "-c", "import time; time.sleep(30); print('SLEPT')"],
        limits=limits,
    )
    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert "SLEPT" not in result.output
    assert elapsed < 5.0
    assert not _scope_active(result.unit_name)


def test_sandbox_streamed_output_cap_kills_whole_scope(tmp_path):
    _, work = _make_work(tmp_path)
    limits = sandbox.SandboxLimits(
        timeout_seconds=8.0,
        memory_bytes=64 * 1024 * 1024,
        max_tasks=8,
        output_limit_bytes=256,
    )
    result = sandbox.run_sandboxed(
        work,
        ["/usr/bin/python3", "-c", "print('A' * 100000)"],
        limits=limits,
    )
    assert result.output_capped is True
    assert len(result.output.encode("utf-8")) <= 256 + 80
    assert result.exit_code != 0
    assert not _scope_active(result.unit_name)


def test_sandbox_output_is_screened_for_secrets(tmp_path):
    _, work = _make_work(tmp_path)
    script = (
        "print('API_KEY = \"sk-abcdefghijklmnopqrstuvwxyz\"')\n"
        "print('export GEMINI_API_KEY=supersecretvalue123')\n"
    )
    result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=SMALL_LIMITS)
    assert result.redacted is True
    assert "REDACTED" in result.output
    assert "sk-abcdefghijklmnop" not in result.output
    assert "supersecretvalue123" not in result.output


def test_sandbox_fails_closed_when_bwrap_missing(tmp_path, monkeypatch):
    _, work = _make_work(tmp_path)
    monkeypatch.setattr(
        sandbox.shutil,
        "which",
        lambda name: None if name == "bwrap" else f"/usr/bin/{name}",
    )
    with pytest.raises(sandbox.SandboxError, match="Required sandbox tool missing: bwrap"):
        sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", "print('x')"], limits=SMALL_LIMITS)


def test_sandbox_fails_closed_when_launch_fails(tmp_path, monkeypatch):
    _, work = _make_work(tmp_path)
    seen = []

    def fail_popen(cmd, **kwargs):
        seen.append(cmd)
        raise OSError("simulated bwrap failure")

    monkeypatch.setattr(sandbox.subprocess, "Popen", fail_popen)
    with pytest.raises(sandbox.SandboxError, match="Sandbox launch failed"):
        sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", "print('x')"], limits=SMALL_LIMITS)
    assert seen and seen[0][0] == "systemd-run" and "bwrap" in seen[0]


def test_sandboxed_code_cannot_see_or_signal_host_sleep(tmp_path):
    _, work = _make_work(tmp_path)
    host = subprocess.Popen(["/bin/sleep", "30"])
    try:
        script = (
            "import os, signal\n"
            f"pid = {host.pid}\n"
            "try:\n"
            "    os.kill(pid, 0)\n"
            "except ProcessLookupError:\n"
            "    print('HOST-PID-HIDDEN')\n"
            "else:\n"
            "    os.kill(pid, signal.SIGKILL)\n"
            "    print('HOST-PID-VISIBLE')\n"
        )
        result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=SMALL_LIMITS)
        assert "HOST-PID-HIDDEN" in result.output
        assert "HOST-PID-VISIBLE" not in result.output
        assert host.poll() is None
    finally:
        host.terminate()
        host.wait()


def test_sigterm_ignoring_code_stopped_on_timeout(tmp_path):
    _, work = _make_work(tmp_path)
    script = (
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(30)\n"
        "print('SURVIVED')\n"
    )
    limits = sandbox.SandboxLimits(
        timeout_seconds=1.0,
        memory_bytes=64 * 1024 * 1024,
        max_tasks=8,
        output_limit_bytes=4096,
    )
    result = None
    try:
        result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=limits)
        assert result.timed_out is True
        assert "SURVIVED" not in result.output
        assert not _scope_active(result.unit_name)
    finally:
        if result is not None:
            subprocess.run(
                ["systemctl", "--user", "kill", "--kill-who=all", "-s", "SIGKILL", result.unit_name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def test_background_child_with_closed_output_does_not_survive(tmp_path):
    _, work = _make_work(tmp_path)
    heartbeat = work / "survivor"
    child_script = (
        "import time, pathlib\n"
        "time.sleep(0.4)\n"
        f"pathlib.Path({str(heartbeat)!r}).write_text('alive')\n"
        "time.sleep(30)\n"
    )
    script = (
        "import subprocess, sys\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_script!r}],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        "    start_new_session=True)\n"
        "print('PARENT-DONE')\n"
    )
    result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=SMALL_LIMITS)
    assert result.exit_code == 0, result.output
    assert "PARENT-DONE" in result.output
    time.sleep(1.0)
    assert not heartbeat.exists(), "background child survived the sandbox run"


def test_fake_api_key_absent_from_visible_proc_environ_and_stdin_empty(tmp_path, monkeypatch):
    _, work = _make_work(tmp_path)
    fake = "fake-gemini-key-do-not-use-987654"
    monkeypatch.setenv("GEMINI_API_KEY", fake)
    host_env = dict(os.environ, GEMINI_API_KEY=fake)
    host = subprocess.Popen(["/bin/sleep", "30"], env=host_env)
    try:
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "assert sys.stdin.read() == ''\n"
            f"assert not Path('/proc/{host.pid}').exists()\n"
            f"needle = {fake!r}.encode()\n"
            "for entry in Path('/proc').iterdir():\n"
            "    if not entry.name.isdigit():\n"
            "        continue\n"
            "    try:\n"
            "        data = (entry / 'environ').read_bytes()\n"
            "    except OSError:\n"
            "        continue\n"
            "    assert needle not in data\n"
            "print('NO-KEY-AND-EMPTY-STDIN')\n"
        )
        result = sandbox.run_sandboxed(work, ["/usr/bin/python3", "-c", script], limits=SMALL_LIMITS)
        assert result.exit_code == 0, result.output
        assert "NO-KEY-AND-EMPTY-STDIN" in result.output
    finally:
        host.terminate()
        host.wait()


def test_run_sandboxed_refuses_folder_not_created_by_copy_confirmed_files(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(sandbox.SandboxError, match="copy_confirmed_files"):
        sandbox.run_sandboxed(plain, ["/usr/bin/python3", "-c", "print('x')"], limits=SMALL_LIMITS)


def test_run_sandboxed_refuses_hand_made_provenance_marker(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / ".aura-sandbox-copy").write_text("confirmed-copy-v1\n", encoding="utf-8")
    with pytest.raises(sandbox.SandboxError, match="copy_confirmed_files"):
        sandbox.run_sandboxed(plain, ["/usr/bin/python3", "-c", "print('x')"], limits=SMALL_LIMITS)
