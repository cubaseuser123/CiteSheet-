# CiteSheet

Drop a spreadsheet into most chat tools and ask a revenue question, and you get a confident number back with no idea which sheet, column, or rows produced it. You cannot tell if it skipped refunded rows, mixed up two score columns, or guessed the math by eye.

So I started building CiteSheet around one rule: return the exact DuckDB SQL and source metadata behind every answer instead of dumping raw spreadsheets into a prompt. Right now you can upload `.csv` and `.xlsx` files to a FastAPI backend, route questions through a LangGraph loop (offline stub or any OpenAI-compatible model), and inspect the SQL and row count in the response.

## What works today

- **Ingestion (`backend/tools/ingest.py`):** Parses `.csv` (with UTF-8 BOM stripping) and `.xlsx` (`openpyxl` with `data_only=True`), enforces 10 MB and 50,000-row limits, infers `BIGINT`, `DOUBLE`, or `VARCHAR` columns, and writes a 1-based `_source_row` column into DuckDB.
- **Metadata catalog (`backend/tools/catalog.py`):** Tracks `files`, `tables`, and `columns` in per-session SQLite along with Excel letters (`A`, `B`, `C`) and 3 sample cell values per column so the LLM sees actual casing before writing queries.
- **Locked-down SQL runner (`backend/tools/sql_tool.py`):** Checks queries with `sqlglot` to permit a single `SELECT` or `WITH` statement, then connects to DuckDB with `read_only=True`, `enable_external_access=False`, `autoload_known_extensions=False`, and `lock_configuration=True`. Also includes `extract_sql_provenance` and `fetch_source_rows` helpers.
- **LangGraph loop (`backend/agent/graph.py`, `llm_client.py`, `state.py`):** Classifies questions as `query`, `ambiguous`, or `unanswerable`, retries failed SQL up to 3 times with error hints (`syntax_error`, `missing_column`, `disallowed_sql`), and supports `LLM_STUB_MODE=true` for offline runs alongside live endpoints like `gemini-2.5-flash`.
- **FastAPI endpoints (`backend/app/main.py`):** Exposes `/healthz`, `/api/sessions/{session_id}/upload`, `/api/sessions/{session_id}/tables`, and `/api/sessions/{session_id}/ask`, with `session_id` and filename path checks.
- **Fixtures (`data/`):** Five deterministic datasets (`sales.csv`, `targets.xlsx`, `students.csv`, `messy_financials.xlsx`, `event_registrations.csv`) created by `data/generate_datasets.py`.
- **Gateway A/B benchmark (`evals/agentgateway/`):** Standalone OFF vs. ON harness against AAIF `agentgateway` testing PII masking, regex prompt-injection rules, MCP tool allow-lists (`list_tables` and `run_sql` open, `delete_session` blocked), proxy latency, and rate-limit bursts. Raw numbers sit in `evals/agentgateway/results.json`.

## Project layout

```text
CiteSheet/
├── backend/
│   ├── config.py
│   ├── tools/          # framework-free ingestion, SQLite catalog, DuckDB runner
│   ├── agent/          # thin OpenAI-compat client, state schemas, LangGraph workflow
│   ├── app/            # FastAPI routes
│   └── tests/          # 24 pytest unit and API integration tests
├── data/               # 5 CSV/XLSX fixtures + generator script
└── evals/agentgateway/ # standalone AAIF agentgateway A/B benchmark
```

(Side note: I kept `backend/tools/` free of FastAPI and LangGraph imports so unit tests run straight against DuckDB and SQLite in a few seconds.)

## Running it locally

The commands below use PowerShell from the repo root.

```powershell
# install Python dependencies
uv sync

# copy env template (leave LLM_STUB_MODE=true for offline mode, or set false + your API key)
Copy-Item .env.example .env

# run all 24 tests and lint checks
.\.venv\Scripts\pytest.exe -v
.\.venv\Scripts\ruff.exe check --select E,F,I backend evals\agentgateway

# start the API server
.\.venv\Scripts\uvicorn.exe backend.app.main:app --reload
```

Open `http://127.0.0.1:8000/docs` to try the endpoints in Swagger UI, or hit them from a second PowerShell window:

```powershell
curl.exe -X POST "http://127.0.0.1:8000/api/sessions/demo/upload" -F "file=@data\sales.csv"

Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/sessions/demo/ask" `
  -ContentType "application/json" `
  -Body '{"question": "What is the total revenue for Completed orders only?"}'
```

To run the `agentgateway` A/B benchmark, place the `agentgateway` binary at `docker/bin/agentgateway.exe` (or point `AGENTGATEWAY_BIN` at it) and run:

```powershell
.\.venv\Scripts\python.exe evals\agentgateway\run_benchmark.py
```

## Current caveats

- The tracked repo has the backend API only right now, so you test via `/docs` or HTTP calls.
- Ingestion handles clean single-table sheets well, whereas `messy_financials.xlsx` (merged headers, multiple tables on one sheet, footnote rows) trips the current parser.
- `extract_sql_provenance` and the citation schemas in `backend/agent/state.py` pass unit tests, though `/ask` does not attach `SourceTag` rows or run claim verification on answers yet.

If you spot a bug or have a cleaner pattern for tracking row provenance through SQL aggregates, open an issue or send a PR.
