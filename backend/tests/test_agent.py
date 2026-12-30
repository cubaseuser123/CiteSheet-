"""Tests for the thin LLM client, offline stub, and LangGraph agent workflow."""

from pathlib import Path

from backend.agent.graph import classify_sql_error, run_agent_question
from backend.agent.llm_client import ask_llm_json, extract_first_table
from backend.config import Settings
from backend.tools.ingest import ingest_file


def test_extract_first_table_parses_catalog_summary() -> None:
    summary = (
        "Table: sales | file: sales.csv | sheet: csv | rows: 96 | "
        "columns: order_id (VARCHAR, col A, samples: ORD-1); "
        "region (VARCHAR, col B, samples: North, West)\n"
        "Table: targets | file: targets.xlsx | sheet: Q3 | rows: 4 | "
        "columns: region (VARCHAR, col A, samples: North)"
    )
    table_name, cols = extract_first_table(summary)
    assert table_name == "sales"
    assert cols == ["order_id", "region"]

    empty_table, empty_cols = extract_first_table("No tables registered yet.")
    assert empty_table == ""
    assert empty_cols == []


def test_stub_llm_json_classify_sql_and_answer() -> None:
    stub_settings = Settings(llm_stub_mode=True)

    q_reply = ask_llm_json("Classify the question", "Total revenue?", stub_settings)
    assert q_reply["intent"] == "query"

    a_reply = ask_llm_json("Classify the question", "Something vague", stub_settings)
    assert a_reply["intent"] == "ambiguous"

    u_reply = ask_llm_json("Classify the question", "What is today's weather?", stub_settings)
    assert u_reply["intent"] == "unanswerable"

    sales_summary = (
        "Table: sales | file: sales.csv | sheet: csv | rows: 2 | "
        "columns: region (VARCHAR, col A, samples: North); "
        "revenue (BIGINT, col B, samples: 100)"
    )
    sql_reply = ask_llm_json("Write a DuckDB SQL query", sales_summary, stub_settings)
    assert 'FROM "sales"' in sql_reply["sql"]
    assert "SUM(revenue)" in sql_reply["sql"]

    other_summary = (
        "Table: items | file: items.csv | sheet: csv | rows: 2 | "
        "columns: name (VARCHAR, col A, samples: Widget)"
    )
    other_sql = ask_llm_json("Write a DuckDB SQL query", other_summary, stub_settings)
    assert other_sql["sql"] == 'SELECT * FROM "items" LIMIT 5'

    ans_reply = ask_llm_json("Summarize answer", 'Rows: [{"total": 100}]', stub_settings)
    assert "100" in ans_reply["answer"]


def test_classify_sql_error_labels() -> None:
    assert classify_sql_error(ValueError("bad sql")) == "disallowed_sql"
    assert classify_sql_error(Exception("Binder Error: column missing")) == "missing_column"
    assert classify_sql_error(Exception("Parser Error: syntax error near X")) == "syntax_error"
    assert classify_sql_error(Exception("Unknown connection issue")) == "db_error"


def test_run_agent_question_query_end_to_end(tmp_path: Path) -> None:
    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    ingest_file(Path("data/sales.csv"), db_path, catalog_path)

    result = run_agent_question(
        tmp_path,
        "What is total revenue by region?",
        Settings(llm_stub_mode=True),
    )
    assert result["intent"] == "query"
    assert result["error"] == ""
    assert result["attempts"] == 1
    assert result["sql_result"]["row_count"] == 4
    assert "North" in result["answer"]
    assert "West" in result["answer"]


def test_run_agent_question_ambiguous_and_unanswerable(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")
    ingest_file(csv_path, tmp_path / "data.duckdb", tmp_path / "catalog.sqlite")

    stub_settings = Settings(llm_stub_mode=True)

    ambiguous = run_agent_question(tmp_path, "This is vague", stub_settings)
    assert ambiguous["intent"] == "ambiguous"
    assert ambiguous["attempts"] == 0
    assert ambiguous["sql_query"] == ""
    assert ambiguous["answer"] != ""

    unanswerable = run_agent_question(tmp_path, "What is the weather today?", stub_settings)
    assert unanswerable["intent"] == "unanswerable"
    assert unanswerable["attempts"] == 0
    assert unanswerable["sql_query"] == ""
    assert unanswerable["answer"] != ""


def test_graph_retries_sql_error_and_recovers(tmp_path: Path, monkeypatch) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")
    ingest_file(csv_path, tmp_path / "data.duckdb", tmp_path / "catalog.sqlite")

    sql_calls: list[str] = []

    def fake_ask_llm_json(system_prompt: str, user_prompt: str, settings: Settings) -> dict:
        lower_sys = system_prompt.lower()
        if "classify" in lower_sys:
            return {"intent": "query", "message": ""}
        if "write a duckdb" in lower_sys:
            sql_calls.append(user_prompt)
            if len(sql_calls) == 1:
                return {"sql": "SELECT missing_col FROM sales"}
            assert "Previous SQL failed (missing_column)" in user_prompt
            return {"sql": "SELECT region, revenue FROM sales"}
        return {"answer": "Recovered on retry."}

    monkeypatch.setattr("backend.agent.graph.ask_llm_json", fake_ask_llm_json)

    result = run_agent_question(tmp_path, "Show region revenue", Settings(llm_stub_mode=True))
    assert result["attempts"] == 2
    assert result["error"] == ""
    assert result["sql_result"]["row_count"] == 1
    assert result["answer"] == "Recovered on retry."


def test_graph_stops_after_max_sql_attempts(tmp_path: Path, monkeypatch) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")
    ingest_file(csv_path, tmp_path / "data.duckdb", tmp_path / "catalog.sqlite")

    def fake_ask_llm_json(system_prompt: str, user_prompt: str, settings: Settings) -> dict:
        lower_sys = system_prompt.lower()
        if "classify" in lower_sys:
            return {"intent": "query", "message": ""}
        if "write a duckdb" in lower_sys:
            return {"sql": "DROP TABLE sales"}
        return {"answer": "Should not reach LLM answer."}

    monkeypatch.setattr("backend.agent.graph.ask_llm_json", fake_ask_llm_json)

    result = run_agent_question(tmp_path, "Drop it", Settings(llm_stub_mode=True))
    assert result["attempts"] == 3
    assert result["error_type"] == "disallowed_sql"
    assert result["error"] != ""
    assert "3 SQL attempts" in result["answer"]


def test_stub_llm_json_returns_structured_claims() -> None:
    """Offline stub should return summary and claims when the prompt asks for claims."""
    from backend.agent.llm_client import stub_llm_json

    result = stub_llm_json(
        "Answer the question and return JSON with summary and claims.",
        '[t1] sales.xlsx / Sales\nRows: [{"region": "West", "total_revenue": 500}]',
    )
    assert "West" in result["summary"]
    assert len(result["claims"]) == 1
    assert result["claims"][0]["tag_ids"] == ["t1"]
    assert result["claims"][0]["values"] == ["West", "500"]


def test_graph_produces_verified_cited_answer(tmp_path: Path) -> None:
    """Graph should extract SourceTags, verify claims, and return a CitedAnswer."""
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\nWest,250\n", encoding="utf-8")
    ingest_file(csv_path, tmp_path / "data.duckdb", tmp_path / "catalog.sqlite")

    result = run_agent_question(
        tmp_path,
        "What is revenue by region?",
        Settings(llm_stub_mode=True),
    )
    cited = result["cited_answer"]
    assert cited is not None
    assert result["source_tags"][0]["tag_id"] == "t1"
    assert len(result["source_tags"][0]["excel_cols"]) > 0
    assert len(result["source_tags"][0]["source_rows"]) > 0
    assert cited["claims"][0]["status"] == "verified"
    assert len(cited["table_preview"]) > 0


def test_graph_repair_pass_revises_or_marks_unverified(tmp_path: Path, monkeypatch) -> None:
    """Verifier should allow 1 repair pass to fix claims, or mark them unverified."""
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")
    ingest_file(csv_path, tmp_path / "data.duckdb", tmp_path / "catalog.sqlite")

    answer_prompts: list[str] = []

    def fake_recover_llm(system_prompt: str, user_prompt: str, settings: Settings) -> dict:
        lower_sys = system_prompt.lower()
        if "classify" in lower_sys:
            return {"intent": "query", "message": ""}
        if "write a duckdb" in lower_sys:
            return {"sql": "SELECT region, revenue FROM sales"}
        answer_prompts.append(user_prompt)
        if len(answer_prompts) == 1:
            return {
                "summary": "North revenue was 999999.",
                "claims": [{"text": "North is 999999", "values": ["999999"], "tag_ids": ["t1"]}],
            }
        assert "failed verification" in user_prompt
        return {
            "summary": "North revenue was 100.",
            "claims": [{"text": "North is 100", "values": ["100"], "tag_ids": ["t1"]}],
        }

    monkeypatch.setattr("backend.agent.graph.ask_llm_json", fake_recover_llm)
    recovered = run_agent_question(tmp_path, "Show revenue", Settings(llm_stub_mode=True))
    assert recovered["verify_attempts"] == 1
    assert recovered["cited_answer"]["claims"][0]["status"] == "revised"

    persistent_calls = 0

    def fake_always_wrong_llm(system_prompt: str, user_prompt: str, settings: Settings) -> dict:
        nonlocal persistent_calls
        lower_sys = system_prompt.lower()
        if "classify" in lower_sys:
            return {"intent": "query", "message": ""}
        if "write a duckdb" in lower_sys:
            return {"sql": "SELECT region, revenue FROM sales"}
        persistent_calls += 1
        return {
            "summary": "North revenue was 999999.",
            "claims": [{"text": "North is 999999", "values": ["999999"], "tag_ids": ["t1"]}],
        }

    monkeypatch.setattr("backend.agent.graph.ask_llm_json", fake_always_wrong_llm)
    unverified = run_agent_question(tmp_path, "Show revenue", Settings(llm_stub_mode=True))
    assert persistent_calls == 2
    assert unverified["verify_attempts"] == 1
    assert unverified["cited_answer"]["claims"][0]["status"] == "unverified"


def test_graph_python_tool_end_to_end(tmp_path: Path) -> None:
    """Statistical questions should route through run_python and verify cleanly."""
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    csv_path = uploads_dir / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\nWest,250\nSouth,400\n", encoding="utf-8")
    ingest_file(csv_path, tmp_path / "data.duckdb", tmp_path / "catalog.sqlite")

    result = run_agent_question(
        tmp_path,
        "What is the median revenue?",
        Settings(llm_stub_mode=True, sandbox_mode="subprocess_dev"),
    )
    assert result["tool_choice"] == "python"
    assert result["error"] == ""
    assert result["source_tags"][0]["code_type"] == "python"
    cited = result["cited_answer"]
    assert cited is not None
    assert cited["claims"][0]["status"] == "verified"
    assert "250.0" in cited["claims"][0]["values"]



