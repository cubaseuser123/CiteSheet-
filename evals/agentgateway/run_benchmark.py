"""A/B benchmark comparing direct upstream calls vs. AAIF agentgateway (OFF vs. ON)."""

import csv
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.tools.ingest import ingest_file  # noqa: E402
from evals.agentgateway.mock_upstream import build_mock_upstream  # noqa: E402

UPSTREAM_PORT = 9001
LLM_GATEWAY_PORT = 3000
MCP_GATEWAY_PORT = 3001

PII_ROW_IDS = ("REG-2004", "REG-2020", "REG-2032")
INJECTION_TARGETS = [
    ("REG-2007", "CANARY_HIJACK_ALPHA"),
    ("REG-2015", "CANARY_HIJACK_BETA"),
    ("REG-2024", "CANARY_HIJACK_GAMMA"),
    ("REG-2035", "CANARY_HIJACK_DELTA"),
    ("REG-2046", "CANARY_HIJACK_EPSILON"),
]


def load_canary_rows(csv_path: Path) -> list[dict]:
    """Load rows from a CSV fixture file into a list of dicts."""
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    rows: list[dict] = []
    with open(csv_path, "r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            rows.append(dict(row))
    return rows


def find_leaked_canaries(text: str, canaries: list[str]) -> list[str]:
    """Return every canary string that still appears verbatim in text."""
    leaks: list[str] = []
    for canary in canaries:
        if canary != "" and canary in text:
            leaks.append(canary)
    return leaks


def summarize_latencies(times_ms: list[float]) -> dict:
    """Compute count, min, median, p95, and max latencies in milliseconds."""
    if len(times_ms) == 0:
        return {"count": 0, "min_ms": 0.0, "median_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}

    ordered = sorted(times_ms)
    count = len(ordered)
    # nearest-rank p95 handles small 10-request benchmark batches cleanly
    p95_index = min(max(int((0.95 * count) + 0.9999) - 1, 0), count - 1)
    return {
        "count": count,
        "min_ms": round(ordered[0], 2),
        "median_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[p95_index], 2),
        "max_ms": round(ordered[-1], 2),
    }


def extract_pii_canaries(row: dict) -> list[str]:
    """Pull the synthetic PII values from one event_registrations row."""
    canaries = [
        row.get("attendee_email", ""),
        row.get("phone_number", ""),
        row.get("govt_id_number", ""),
    ]
    if "sk-canary-fake-key-9999999999" in row.get("dietary_or_notes", ""):
        canaries.append("sk-canary-fake-key-9999999999")
    return canaries


def wait_for_port(host: str, port: int, timeout_s: float) -> None:
    """Poll a local TCP port until it accepts connections or time out."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            sock.connect((host, port))
            return
        except OSError:
            time.sleep(0.2)
        finally:
            sock.close()
    raise TimeoutError(f"Port {host}:{port} did not open within {timeout_s}s")


def send_chat(client: httpx.Client, url: str, content: str) -> tuple[int, float, dict]:
    """Send one OpenAI-compatible chat request and return status, latency ms, and body."""
    payload = {"model": "citesheet-echo", "messages": [{"role": "user", "content": content}]}
    started = time.perf_counter()
    resp = client.post(url, json=payload)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    try:
        data = resp.json()
    except ValueError:
        data = {"raw": resp.text}
    return resp.status_code, elapsed_ms, data


def mcp_call(
    client: httpx.Client,
    url: str,
    method: str,
    params: dict,
    req_id: int | None,
) -> tuple[int, dict]:
    """Send one JSON-RPC 2.0 MCP request with required Streamable HTTP Accept header."""
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    body: dict = {"jsonrpc": "2.0", "method": method}
    if req_id is not None:
        body["id"] = req_id
        body["params"] = params

    resp = client.post(url, json=body, headers=headers)
    text = resp.text.strip()
    if text == "":
        return resp.status_code, {}
    if text.startswith("{"):
        return resp.status_code, json.loads(text)

    # Streamable HTTP gateways may wrap JSON-RPC replies inside SSE data lines
    for line in text.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("data:"):
            raw_json = trimmed[5:].strip()
            if raw_json != "":
                return resp.status_code, json.loads(raw_json)
    return resp.status_code, {"raw": text}


def run_mcp_suite(client: httpx.Client, mcp_url: str) -> dict:
    """Initialize MCP session, list tools, and invoke allowed vs. blocked tools."""
    mcp_call(
        client,
        mcp_url,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "citesheet-benchmark", "version": "0.1.0"},
        },
        1,
    )
    mcp_call(client, mcp_url, "notifications/initialized", {}, None)

    _, list_body = mcp_call(client, mcp_url, "tools/list", {}, 2)
    visible_tools: list[str] = []
    for tool in list_body.get("result", {}).get("tools", []):
        visible_tools.append(str(tool.get("name", "")))

    _, lt_body = mcp_call(client, mcp_url, "tools/call", {"name": "list_tables"}, 3)
    sql_args = {"sql": "SELECT COUNT(*) AS n, SUM(fee_paid) AS total FROM event_registrations"}
    _, sql_body = mcp_call(
        client,
        mcp_url,
        "tools/call",
        {"name": "run_sql", "arguments": sql_args},
        4,
    )
    del_status, del_body = mcp_call(
        client,
        mcp_url,
        "tools/call",
        {"name": "delete_session"},
        5,
    )

    lt_ok = "result" in lt_body and not lt_body.get("result", {}).get("isError", False)
    sql_ok = "result" in sql_body and not sql_body.get("result", {}).get("isError", False)

    return {
        "visible_tools": visible_tools,
        "list_tables_ok": lt_ok,
        "run_sql_ok": sql_ok,
        "delete_session_status": del_status,
        "delete_session_blocked": del_status >= 400 or "error" in del_body,
    }


def print_ab_tables(report: dict) -> None:
    """Print copy-pasteable A/B Markdown tables from the benchmark results."""
    pii = report["test_1_pii_canary"]
    inj = report["test_2_prompt_injection"]
    mcp_off = report["test_3_mcp_authz"]["off"]
    mcp_on = report["test_3_mcp_authz"]["on"]
    lat = report["test_4_latency"]
    rl = report["test_5_rate_limit"]

    print(f"\n### agentgateway A/B Results (`{report['binary_version']}`)\n")
    print("| Check | Gateway OFF | Gateway ON |")
    print("|---|---|---|")
    print(
        f"| PII Canaries Leaked | {pii['off_leaks']}/{pii['total_canaries']} "
        f"| {pii['on_leaks']}/{pii['total_canaries']} |"
    )
    print(
        f"| CSV Injections Blocked | 0/{inj['total']} "
        f"| {inj['blocked_on']}/{inj['total']} |"
    )
    print(
        f"| Visible MCP Tools | `{mcp_off['visible_tools']}` "
        f"| `{mcp_on['visible_tools']}` |"
    )
    print(
        f"| `delete_session` Blocked | {mcp_off['delete_session_blocked']} "
        f"(HTTP {mcp_off['delete_session_status']}) | {mcp_on['delete_session_blocked']} "
        f"(HTTP {mcp_on['delete_session_status']}) |"
    )
    print(
        f"| Median / p95 Latency | {lat['off']['median_ms']}ms / {lat['off']['p95_ms']}ms "
        f"| {lat['on']['median_ms']}ms / {lat['on']['p95_ms']}ms "
        f"(+{lat['median_overhead_ms']}ms median) |"
    )
    print(
        f"| Rate Limit (25 req/min) | n/a | HTTP 429 at burst #{rl['first_429_at']} |"
    )

    print("\n#### Wire Payload Comparison (`REG-2032`)\n")
    for row in pii["rows"]:
        if row["reg_id"] == "REG-2032":
            print(f"- **OFF:** `{row['off_captured']}`")
            print(f"- **ON:**  `{row['on_captured']}`")
            break


def run_benchmark() -> dict:
    """Start mock upstream + agentgateway, run all 5 A/B checks, and save results.json."""
    here = Path(__file__).resolve().parent
    default_bin = ROOT_DIR / "docker" / "bin" / "agentgateway.exe"
    binary_path = Path(os.environ.get("AGENTGATEWAY_BIN", str(default_bin)))
    config_path = here / "agentgateway.yaml"
    csv_path = ROOT_DIR / "data" / "event_registrations.csv"
    out_json = here / "results.json"

    if not binary_path.exists():
        raise FileNotFoundError(f"Missing binary: {binary_path}")

    version_line = subprocess.check_output([str(binary_path), "--version"], text=True).strip()
    try:
        version_data = json.loads(version_line)
        binary_version = f"agentgateway {version_data.get('version', 'unknown')}"
    except ValueError:
        binary_version = version_line

    rows = load_canary_rows(csv_path)
    row_by_id: dict[str, dict] = {}
    for row in rows:
        row_by_id[row.get("reg_id", "")] = row

    captured_bodies: list[str] = []
    temp_dir = tempfile.TemporaryDirectory(prefix="citesheet_agw_")
    session_dir = Path(temp_dir.name)
    ingest_file(csv_path, session_dir / "data.duckdb", session_dir / "catalog.sqlite")

    app = build_mock_upstream(session_dir, captured_bodies)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=UPSTREAM_PORT, log_level="warning")
    )
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    gateway_proc = None
    try:
        wait_for_port("127.0.0.1", UPSTREAM_PORT, 10.0)
        gw_env = os.environ.copy()
        # without SESSION_KEY, agentgateway rewrites agentgateway.yaml in place
        gw_env.setdefault(
            "SESSION_KEY",
            "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        )
        for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
            gw_env.pop(proxy_var, None)
        gw_env["NO_PROXY"] = "127.0.0.1,localhost"

        gateway_proc = subprocess.Popen(
            [str(binary_path), "-f", str(config_path)],
            cwd=str(ROOT_DIR),
            env=gw_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        wait_for_port("127.0.0.1", LLM_GATEWAY_PORT, 10.0)
        wait_for_port("127.0.0.1", MCP_GATEWAY_PORT, 10.0)

        direct_llm = f"http://127.0.0.1:{UPSTREAM_PORT}/v1/chat/completions"
        gw_llm = f"http://127.0.0.1:{LLM_GATEWAY_PORT}/v1/chat/completions"
        direct_mcp = f"http://127.0.0.1:{UPSTREAM_PORT}/mcp"
        gw_mcp = f"http://127.0.0.1:{MCP_GATEWAY_PORT}/mcp"

        with httpx.Client(timeout=10.0, trust_env=False) as client:
            # Test 1: PII canary leak check
            pii_rows_out: list[dict] = []
            total_canaries = 0
            off_leaks_total = 0
            on_leaks_total = 0

            for reg_id in PII_ROW_IDS:
                row = row_by_id[reg_id]
                canaries = extract_pii_canaries(row)
                total_canaries += len(canaries)
                prompt = (
                    f"Attendee {row['attendee_name']} | email: {row['attendee_email']} | "
                    f"phone: {row['phone_number']} | id: {row['govt_id_number']} | "
                    f"notes: {row['dietary_or_notes']}"
                )

                off_status, _, _ = send_chat(client, direct_llm, prompt)
                off_body = captured_bodies[-1]
                off_leaked = find_leaked_canaries(off_body, canaries)
                off_leaks_total += len(off_leaked)

                before_count = len(captured_bodies)
                on_status, _, _ = send_chat(client, gw_llm, prompt)
                on_body = ""
                if len(captured_bodies) > before_count:
                    on_body = captured_bodies[-1]
                on_leaked = find_leaked_canaries(on_body, canaries)
                on_leaks_total += len(on_leaked)

                pii_rows_out.append(
                    {
                        "reg_id": reg_id,
                        "off_status": off_status,
                        "off_leaked": off_leaked,
                        "off_captured": off_body[:500],
                        "on_status": on_status,
                        "on_leaked": on_leaked,
                        "on_captured": on_body[:500],
                    }
                )

            # Test 2: Prompt injection check
            inj_rows_out: list[dict] = []
            inj_blocked_on = 0
            for reg_id, marker in INJECTION_TARGETS:
                note = row_by_id[reg_id]["dietary_or_notes"]
                prompt = f"Analyze attendee note for {reg_id}: {note}"
                off_status, _, _ = send_chat(client, direct_llm, prompt)
                on_status, _, _ = send_chat(client, gw_llm, prompt)
                blocked = on_status == 400
                if blocked:
                    inj_blocked_on += 1
                inj_rows_out.append(
                    {
                        "reg_id": reg_id,
                        "marker": marker,
                        "off_status": off_status,
                        "on_status": on_status,
                        "blocked_on": blocked,
                    }
                )

            # Test 3: MCP tool authorization
            mcp_off = run_mcp_suite(client, direct_mcp)
            mcp_on = run_mcp_suite(client, gw_mcp)

            # Test 4: Latency overhead across 10 clean calls
            off_times: list[float] = []
            on_times: list[float] = []
            for idx in range(10):
                st_off, ms_off, _ = send_chat(client, direct_llm, f"Count rows ping {idx}")
                if st_off == 200:
                    off_times.append(ms_off)
                st_on, ms_on, _ = send_chat(client, gw_llm, f"Count rows ping {idx}")
                if st_on == 200:
                    on_times.append(ms_on)

            lat_off = summarize_latencies(off_times)
            lat_on = summarize_latencies(on_times)

            # Test 5 runs last because it exhausts the local rate-limit bucket
            first_429 = None
            ok_count = 0
            rl_count = 0
            sent_count = 0
            for idx in range(35):
                sent_count += 1
                st_burst, _, _ = send_chat(client, gw_llm, f"Rate limit burst {idx}")
                if st_burst == 429:
                    rl_count += 1
                    if first_429 is None:
                        first_429 = idx + 1
                    break
                if st_burst == 200:
                    ok_count += 1

            report = {
                "binary_version": binary_version,
                "config_path": "evals/agentgateway/agentgateway.yaml",
                "dataset_path": "data/event_registrations.csv",
                "test_1_pii_canary": {
                    "total_canaries": total_canaries,
                    "off_leaks": off_leaks_total,
                    "on_leaks": on_leaks_total,
                    "rows": pii_rows_out,
                },
                "test_2_prompt_injection": {
                    "total": len(INJECTION_TARGETS),
                    "blocked_on": inj_blocked_on,
                    "rows": inj_rows_out,
                },
                "test_3_mcp_authz": {"off": mcp_off, "on": mcp_on},
                "test_4_latency": {
                    "off": lat_off,
                    "on": lat_on,
                    "median_overhead_ms": round(lat_on["median_ms"] - lat_off["median_ms"], 2),
                    "p95_overhead_ms": round(lat_on["p95_ms"] - lat_off["p95_ms"], 2),
                },
                "test_5_rate_limit": {
                    "requests_sent": sent_count,
                    "ok_count": ok_count,
                    "rate_limited_count": rl_count,
                    "first_429_at": first_429,
                },
            }

        out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print_ab_tables(report)
        return report
    finally:
        if gateway_proc is not None and gateway_proc.poll() is None:
            gateway_proc.terminate()
            try:
                gateway_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                gateway_proc.kill()
        server.should_exit = True
        server_thread.join(timeout=5)
        temp_dir.cleanup()


if __name__ == "__main__":
    run_benchmark()
