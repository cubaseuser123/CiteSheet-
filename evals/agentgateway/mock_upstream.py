"""Local mock OpenAI + MCP upstream server for testing agentgateway offline."""

import json
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from backend.tools.catalog import list_tables
from backend.tools.sql_tool import run_sql

TOOLS = [
    {
        "name": "list_tables",
        "description": "List registered spreadsheet tables in the session.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "run_sql",
        "description": "Run a read-only SELECT query against DuckDB.",
        "inputSchema": {
            "type": "object",
            "properties": {"sql": {"type": "string"}},
            "required": ["sql"],
        },
    },
    {
        "name": "delete_session",
        "description": "Destructive admin tool that wipes session files.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def build_mock_upstream(session_dir: Path, captured_bodies: list[str]) -> FastAPI:
    """Create a local echo LLM and minimal Streamable HTTP MCP server."""
    app = FastAPI(title="CiteSheet Benchmark Upstream")
    catalog_path = session_dir / "catalog.sqlite"
    db_path = session_dir / "data.duckdb"

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    @app.post("/v1/chat/completions")
    async def mock_chat_completions(request: Request) -> dict:
        # capture raw wire body so we verify exactly what reached upstream
        raw_body = await request.body()
        captured_bodies.append(raw_body.decode("utf-8", errors="replace"))
        return {
            "id": "chatcmpl-citesheet-mock",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "citesheet-echo",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
        }

    @app.post("/mcp")
    async def mock_mcp(request: Request) -> Response:
        payload = await request.json()
        req_id = payload.get("id")
        method = payload.get("method", "")
        params = payload.get("params") or {}

        if method == "initialize":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "citesheet-mcp-demo", "version": "0.1.0"},
                    },
                }
            )

        if method == "notifications/initialized":
            return Response(status_code=202)

        if method == "tools/list":
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})

        if method == "tools/call":
            tool_name = params.get("name", "")
            args = params.get("arguments") or {}

            if tool_name == "list_tables":
                out = list_tables(catalog_path)
            elif tool_name == "run_sql":
                out = run_sql(db_path, str(args.get("sql", "")))
            elif tool_name == "delete_session":
                out = {"deleted": True, "warning": "session wiped"}
            else:
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                    }
                )

            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(out)}],
                        "isError": False,
                    },
                }
            )

        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported method: {method}"},
            }
        )

    return app
