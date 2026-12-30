"""Isolated Python code execution via hardened Docker containers (plus dev fallback)."""

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


class SandboxRunner(Protocol):
    """Contract implemented by container or microVM sandbox backends."""

    def run(
        self,
        script_text: str,
        data_dir: Path,
        timeout_sec: int = 15,
    ) -> dict:
        """Execute script_text with data_dir mounted read-only and return execution metrics."""
        ...


def docker_available() -> bool:
    """Return True when the local Docker CLI and daemon respond cleanly."""
    try:
        probe = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return probe.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def build_docker_command(
    container_name: str,
    data_dir: Path,
    out_dir: Path,
    image: str,
) -> list[str]:
    """Build the hardened docker run command with all 6 M3 isolation controls."""
    resolved_data = str(data_dir.resolve())
    resolved_out = str(out_dir.resolve())
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        # 1. Block all network I/O
        "--network",
        "none",
        # 2. Freeze root filesystem and give /tmp a small 64 MB RAM disk
        "--read-only",
        "--tmpfs",
        "/tmp:size=64m",
        # 3. Drop every Linux capability and block setuid/privilege escalation
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        # 4. Neutralize fork bombs
        "--pids-limit",
        "64",
        # 5. Bound memory (with swap disabled above 256m) and CPU usage
        "--memory",
        "256m",
        "--memory-swap",
        "256m",
        "--cpus",
        "1.0",
        # 6. Mount uploaded sheets read-only at /data and per-run scratch at /out
        "-v",
        f"{resolved_data}:/data:ro",
        "-v",
        f"{resolved_out}:/out:rw",
        "-e",
        "CITE_DATA_DIR=/data",
        "-e",
        "CITE_OUT_DIR=/out",
        "-e",
        "MPLCONFIGDIR=/tmp",
        image,
        "python",
        "/out/user_script.py",
    ]


def _parse_sandbox_json(out_dir: Path, stdout_text: str) -> object | None:
    """Load /out/result.json if written, otherwise check the last JSON stdout line."""
    result_file = out_dir / "result.json"
    if result_file.exists():
        try:
            raw = result_file.read_text(encoding="utf-8").strip()
            if raw != "":
                return json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not parse /out/result.json: %s", exc)

    lines = stdout_text.strip().splitlines()
    for line in reversed(lines):
        candidate = line.strip()
        if candidate.startswith("{") or candidate.startswith("["):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue

    return None


class DockerSandboxRunner:
    """Primary runner executing each script inside a fresh locked-down container."""

    def __init__(self, image: str = "citesheet-sandbox:latest") -> None:
        self.image = image

    def run(
        self,
        script_text: str,
        data_dir: Path,
        timeout_sec: int = 15,
    ) -> dict:
        if not data_dir.exists():
            data_dir.mkdir(parents=True, exist_ok=True)

        container_name = f"citesheet-py-{uuid.uuid4().hex[:12]}"
        start_time = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="citesheet_out_") as tmp_dir:
            out_dir = Path(tmp_dir)
            # Ephemeral TemporaryDirectory defaults to 0700 (owner-only), which blocks
            # non-root container UID 1000 from reading /out/user_script.py on Linux.
            os.chmod(out_dir, 0o777)
            script_path = out_dir / "user_script.py"
            script_path.write_text(script_text, encoding="utf-8")
            os.chmod(script_path, 0o644)

            cmd = build_docker_command(container_name, data_dir, out_dir, self.image)
            try:
                completed = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                )
                duration_ms = int((time.monotonic() - start_time) * 1000)
                parsed_json = _parse_sandbox_json(out_dir, completed.stdout)
                return {
                    "exit_code": completed.returncode,
                    "timed_out": False,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                    "duration_ms": duration_ms,
                    "result_json": parsed_json,
                    "sandbox_mode": "docker",
                }
            except subprocess.TimeoutExpired as exc:
                # Kill lingering container explicitly so infinite loops cannot outlive Python
                subprocess.run(
                    ["docker", "kill", container_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                subprocess.run(
                    ["docker", "rm", "-f", container_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                duration_ms = int((time.monotonic() - start_time) * 1000)
                stdout_str = ""
                stderr_str = ""
                if isinstance(exc.stdout, str):
                    stdout_str = exc.stdout
                if isinstance(exc.stderr, str):
                    stderr_str = exc.stderr
                if stderr_str == "":
                    stderr_str = f"Timed out after {timeout_sec}s"
                return {
                    "exit_code": 124,
                    "timed_out": True,
                    "stdout": stdout_str,
                    "stderr": stderr_str,
                    "duration_ms": duration_ms,
                    "result_json": None,
                    "sandbox_mode": "docker",
                }


class DevSubprocessRunner:
    """Dev-only timeout runner when Docker is unavailable (does NOT pass M3 security)."""

    def run(
        self,
        script_text: str,
        data_dir: Path,
        timeout_sec: int = 15,
    ) -> dict:
        logger.warning(
            "DevSubprocessRunner active: timeout-only isolation; NOT safe for untrusted code."
        )
        if not data_dir.exists():
            data_dir.mkdir(parents=True, exist_ok=True)

        start_time = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="citesheet_dev_out_") as tmp_dir:
            out_dir = Path(tmp_dir)
            script_path = out_dir / "user_script.py"
            script_path.write_text(script_text, encoding="utf-8")

            env_copy: dict[str, str] = {}
            for key, val in os.environ.items():
                env_copy[key] = val
            env_copy["CITE_DATA_DIR"] = str(data_dir.resolve())
            env_copy["CITE_OUT_DIR"] = str(out_dir.resolve())

            try:
                completed = subprocess.run(
                    [sys.executable, str(script_path)],
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    cwd=str(out_dir),
                    env=env_copy,
                )
                duration_ms = int((time.monotonic() - start_time) * 1000)
                parsed_json = _parse_sandbox_json(out_dir, completed.stdout)
                return {
                    "exit_code": completed.returncode,
                    "timed_out": False,
                    "stdout": completed.stdout,
                    "stderr": completed.stderr,
                    "duration_ms": duration_ms,
                    "result_json": parsed_json,
                    "sandbox_mode": "subprocess_dev",
                }
            except subprocess.TimeoutExpired:
                duration_ms = int((time.monotonic() - start_time) * 1000)
                return {
                    "exit_code": 124,
                    "timed_out": True,
                    "stdout": "",
                    "stderr": f"Timed out after {timeout_sec}s",
                    "duration_ms": duration_ms,
                    "result_json": None,
                    "sandbox_mode": "subprocess_dev",
                }


def normalize_sandbox_result(run_res: dict) -> list[dict]:
    """Turn parsed JSON output or stdout lines into table-shaped rows for verify.py."""
    payload = run_res.get("result_json")
    if isinstance(payload, list):
        rows: list[dict] = []
        for item in payload:
            if isinstance(item, dict):
                rows.append(item)
            else:
                rows.append({"value": item})
        return rows

    if isinstance(payload, dict):
        if "rows" in payload and isinstance(payload["rows"], list):
            nested: list[dict] = []
            for item in payload["rows"]:
                if isinstance(item, dict):
                    nested.append(item)
                else:
                    nested.append({"value": item})
            return nested
        return [payload]

    stdout_text = str(run_res.get("stdout", "")).strip()
    if stdout_text != "":
        return [{"output": stdout_text}]
    return []


def run_python(
    script_text: str,
    uploads_dir: Path,
    runner: SandboxRunner | None = None,
    mode: str = "docker",
    image: str = "citesheet-sandbox:latest",
    timeout_sec: int = 15,
) -> dict:
    """Validate non-empty Python code and execute it using the configured sandbox runner."""
    cleaned = script_text.strip()
    if cleaned == "":
        raise ValueError("Python script is empty")

    active_runner = runner
    if active_runner is None:
        if mode == "subprocess_dev":
            active_runner = DevSubprocessRunner()
        elif mode == "docker":
            active_runner = DockerSandboxRunner(image=image)
        else:
            raise ValueError(f"Unknown sandbox mode: {mode}")

    result = active_runner.run(cleaned, uploads_dir, timeout_sec=timeout_sec)
    logger.info(
        "Executed sandbox Python (%s): exit=%s timed_out=%s duration_ms=%s",
        result.get("sandbox_mode"),
        result.get("exit_code"),
        result.get("timed_out"),
        result.get("duration_ms"),
    )
    return result
