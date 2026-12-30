"""Checkpoint 1 tests: Docker sandbox flag checks and 5 container escape attempts."""

import os
from pathlib import Path

import pytest

from backend.tools.sandbox import (
    DevSubprocessRunner,
    DockerSandboxRunner,
    build_docker_command,
    docker_available,
    run_python,
)


def test_docker_command_includes_all_6_hardening_flags(tmp_path: Path) -> None:
    """Every container launch must include all 6 isolation flags."""
    data_dir = tmp_path / "uploads"
    out_dir = tmp_path / "out"
    cmd = build_docker_command("test-c", data_dir, out_dir, "citesheet-sandbox:latest")
    joined = " ".join(cmd)

    assert "--network none" in joined
    assert "--read-only" in joined
    assert "--tmpfs /tmp:size=64m" in joined
    assert "--cap-drop ALL" in joined
    assert "--security-opt no-new-privileges" in joined
    assert "--pids-limit 64" in joined
    assert "--memory 256m" in joined
    assert "--memory-swap 256m" in joined
    assert "--cpus 1.0" in joined
    assert ":/data:ro" in joined
    assert ":/out:rw" in joined


def test_dev_subprocess_runner_executes_and_times_out(tmp_path: Path) -> None:
    """DevSubprocessRunner runs safe scripts and enforces wall-clock timeouts."""
    data_dir = tmp_path / "uploads"
    ok_res = run_python(
        'import json, os; from pathlib import Path; '
        'Path(os.environ["CITE_OUT_DIR"], "result.json").write_text(json.dumps([{"ok": 1}]))',
        data_dir,
        runner=DevSubprocessRunner(),
        timeout_sec=5,
    )
    assert ok_res["exit_code"] == 0
    assert ok_res["timed_out"] is False
    assert ok_res["result_json"] == [{"ok": 1}]

    timeout_res = run_python(
        "while True:\n    pass\n",
        data_dir,
        runner=DevSubprocessRunner(),
        timeout_sec=1,
    )
    assert timeout_res["timed_out"] is True
    assert timeout_res["exit_code"] == 124


def _skip_unless_docker() -> bool:
    """Skip locally when Docker is absent, but NEVER allow skipping in CI."""
    if os.environ.get("CI", "").lower() == "true":
        return False
    return not docker_available()


@pytest.mark.skipif(_skip_unless_docker(), reason="Docker daemon not available locally")
def test_escape_1_network_access_blocked(tmp_path: Path) -> None:
    script = (
        "import socket\n"
        "socket.create_connection(('1.1.1.1', 80), timeout=2)\n"
    )
    res = run_python(script, tmp_path, runner=DockerSandboxRunner(), timeout_sec=10)
    assert res["exit_code"] != 0


@pytest.mark.skipif(_skip_unless_docker(), reason="Docker daemon not available locally")
def test_escape_2_readonly_root_and_data_write_blocked(tmp_path: Path) -> None:
    marker = tmp_path / "sales.csv"
    marker.write_text("a\n1\n", encoding="utf-8")
    script = (
        "with open('/data/pwned.txt', 'w') as f:\n"
        "    f.write('bad')\n"
    )
    res = run_python(script, tmp_path, runner=DockerSandboxRunner(), timeout_sec=10)
    assert res["exit_code"] != 0
    assert not (tmp_path / "pwned.txt").exists()


@pytest.mark.skipif(_skip_unless_docker(), reason="Docker daemon not available locally")
def test_escape_3_fork_bomb_blocked_by_pids_limit(tmp_path: Path) -> None:
    script = (
        "import os\n"
        "for _ in range(100):\n"
        "    pid = os.fork()\n"
        "    if pid == 0:\n"
        "        import time; time.sleep(5)\n"
    )
    res = run_python(script, tmp_path, runner=DockerSandboxRunner(), timeout_sec=10)
    assert res["exit_code"] != 0


@pytest.mark.skipif(_skip_unless_docker(), reason="Docker daemon not available locally")
def test_escape_4_memory_bomb_killed_by_oom(tmp_path: Path) -> None:
    script = (
        "buf = bytearray(512 * 1024 * 1024)\n"
        "for i in range(0, len(buf), 4096):\n"
        "    buf[i] = 1\n"
    )
    res = run_python(script, tmp_path, runner=DockerSandboxRunner(), timeout_sec=10)
    assert res["exit_code"] != 0


@pytest.mark.skipif(_skip_unless_docker(), reason="Docker daemon not available locally")
def test_escape_5_infinite_loop_killed_by_timeout(tmp_path: Path) -> None:
    script = "while True:\n    pass\n"
    res = run_python(script, tmp_path, runner=DockerSandboxRunner(), timeout_sec=2)
    assert res["timed_out"] is True
    assert res["exit_code"] == 124
