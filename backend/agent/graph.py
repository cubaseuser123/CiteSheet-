"""Single-agent LangGraph workflow: plan -> clarify | gather (SQL or Python) -> answer -> verify."""

import json
import logging
from pathlib import Path

import duckdb
from langgraph.graph import END, START, StateGraph

from backend.agent.llm_client import ask_llm_json
from backend.agent.state import AgentState, CitedAnswer, Claim, SourceTag
from backend.agent.verify import verify_claims
from backend.config import Settings
from backend.tools.catalog import get_catalog_summary, list_tables
from backend.tools.sandbox import normalize_sandbox_result, run_python
from backend.tools.sql_tool import extract_sql_provenance, run_sql

logger = logging.getLogger(__name__)

MAX_SQL_ATTEMPTS = 3
MAX_VERIFY_REPAIRS = 1

PLAN_PROMPT = (
    "Classify the user's spreadsheet question and pick the best tool. "
    'Return JSON: {"intent": "query" | "ambiguous" | "unanswerable", '
    '"tool": "sql" | "python", "message": "..."}. '
    "Prefer 'sql' for lookups, filters, sums, counts, and group-bys; "
    "use 'python' only for statistics (median, percentiles, correlation, std dev) "
    "or multi-step calculations. Use 'ambiguous' if a term could match multiple columns."
)

SQL_PROMPT = (
    "Write a DuckDB read-only SELECT or WITH query answering the user's question "
    'using ONLY the catalog. Return JSON: {"sql": "SELECT ..."}.'
)

PYTHON_PROMPT = (
    "Write a Python script using pandas/numpy reading spreadsheets from "
    'os.environ.get("CITE_DATA_DIR", "/data") and writing a JSON list of row dicts to '
    'os.environ.get("CITE_OUT_DIR", "/out") + "/result.json" (and printing it). '
    'Return JSON: {"python": "..."}.'
)

ANSWER_PROMPT = (
    "Write a short plain-English summary and extract every factual claim using ONLY the "
    "result rows provided. Every number or category in a claim must be listed in "
    '"values" and cite the provided SourceTag id in "tag_ids". '
    'Return JSON: {"summary": "...", "claims": [{"text": "...", "values": ["..."], '
    '"tag_ids": ["t1"]}]}.'
)


def classify_sql_error(exc: Exception) -> str:
    """Turn a validation or DuckDB error into a short hint for the next retry."""
    message = str(exc).lower()
    if isinstance(exc, ValueError):
        return "disallowed_sql"
    if "not found" in message or "does not have a column" in message or "binder error" in message:
        return "missing_column"
    if "syntax error" in message or "parser error" in message:
        return "syntax_error"
    return "db_error"


def _as_str_list(raw: object) -> list[str]:
    """Convert an untyped JSON list into a list of strings safely."""
    items: list[str] = []
    if isinstance(raw, list):
        for val in raw:
            items.append(str(val))
    return items


def build_python_source_tag(catalog_path: Path, code: str, row_count: int) -> dict:
    """Attach sheet metadata from the first catalog table to a sandbox Python run."""
    tables = list_tables(catalog_path)
    filename = "spreadsheet"
    sheet_name = "sheet"
    if len(tables) > 0:
        filename = str(tables[0]["filename"])
        sheet_name = str(tables[0]["sheet_name"])
    return {
        "tag_id": "t1",
        "file": filename,
        "sheet": sheet_name,
        "columns": [],
        "excel_cols": [],
        "source_rows": [],
        "total_matching_rows": row_count,
        "code_type": "python",
        "code": code,
    }


def build_graph(db_path: Path, catalog_path: Path, settings: Settings):
    """Build and compile the StateGraph bound to one session directory."""
    uploads_dir = db_path.parent / "uploads"

    def plan_node(state: AgentState) -> dict:
        prompt = f"Catalog:\n{state['catalog_summary']}\n\nQuestion: {state['question']}"
        result = ask_llm_json(PLAN_PROMPT, prompt, settings)
        intent = str(result.get("intent", "query"))
        if intent not in ("query", "ambiguous", "unanswerable"):
            intent = "query"
        tool_choice = str(result.get("tool", "sql"))
        if tool_choice not in ("sql", "python"):
            tool_choice = "sql"
        return {
            "intent": intent,
            "tool_choice": tool_choice,
            "clarify_message": str(result.get("message", "")),
        }

    def clarify_node(state: AgentState) -> dict:
        msg = state["clarify_message"]
        if msg == "":
            msg = "Could you clarify which table or column you want to analyze?"
        return {"answer": msg, "cited_answer": None}

    def gather_node(state: AgentState) -> dict:
        attempt_num = state["attempts"] + 1
        user_prompt = (
            f"Catalog:\n{state['catalog_summary']}\n\n"
            f"Question: {state['question']}"
        )

        if state["tool_choice"] == "python":
            if state["error"] != "":
                user_prompt = (
                    user_prompt
                    + f"\n\nPrevious Python failed ({state['error_type']}): {state['error']}\n"
                    + f"Previous Python:\n{state['python_code']}\nFix the script."
                )
            py_reply = ask_llm_json(PYTHON_PROMPT, user_prompt, settings)
            py_text = str(py_reply.get("python", ""))
            try:
                run_res = run_python(
                    py_text,
                    uploads_dir,
                    mode=settings.sandbox_mode,
                    image=settings.sandbox_image,
                    timeout_sec=settings.sandbox_timeout_sec,
                )
                if run_res["timed_out"]:
                    return {
                        "python_code": py_text,
                        "sql_result": {},
                        "source_tags": [],
                        "error": run_res["stderr"] or "Python execution timed out",
                        "error_type": "timeout",
                        "attempts": attempt_num,
                    }
                if run_res["exit_code"] != 0:
                    return {
                        "python_code": py_text,
                        "sql_result": {},
                        "source_tags": [],
                        "error": run_res["stderr"] or "Python script failed",
                        "error_type": "runtime_error",
                        "attempts": attempt_num,
                    }
                rows = normalize_sandbox_result(run_res)
                cols: list[str] = []
                if len(rows) > 0:
                    for key in rows[0]:
                        cols.append(str(key))
                tag = build_python_source_tag(catalog_path, py_text, len(rows))
                return {
                    "python_code": py_text,
                    "sql_result": {
                        "columns": cols,
                        "rows": rows,
                        "row_count": len(rows),
                        "sandbox": run_res,
                    },
                    "python_outputs": {"t1": rows},
                    "source_tags": [tag],
                    "error": "",
                    "error_type": "",
                    "attempts": attempt_num,
                }
            except (ValueError, OSError) as exc:
                return {
                    "python_code": py_text,
                    "sql_result": {},
                    "source_tags": [],
                    "error": str(exc),
                    "error_type": "sandbox_denied",
                    "attempts": attempt_num,
                }

        if state["error"] != "":
            user_prompt = (
                user_prompt
                + f"\n\nPrevious SQL failed ({state['error_type']}): {state['error']}\n"
                + f"Previous SQL: {state['sql_query']}\nFix the query."
            )
        sql_reply = ask_llm_json(SQL_PROMPT, user_prompt, settings)
        sql_text = str(sql_reply.get("sql", ""))

        try:
            result = run_sql(db_path, sql_text)
            tag = extract_sql_provenance(db_path, catalog_path, result["sql"], tag_id="t1")
            tags: list[dict] = []
            if tag is not None:
                tags.append(tag)
            return {
                "sql_query": result["sql"],
                "sql_result": result,
                "source_tags": tags,
                "error": "",
                "error_type": "",
                "attempts": attempt_num,
            }
        except (ValueError, duckdb.Error, FileNotFoundError) as exc:
            error_type = classify_sql_error(exc)
            logger.warning("SQL attempt %s failed (%s): %s", attempt_num, error_type, exc)
            return {
                "sql_query": sql_text,
                "sql_result": {},
                "source_tags": [],
                "error": str(exc),
                "error_type": error_type,
                "attempts": attempt_num,
            }

    def answer_node(state: AgentState) -> dict:
        if state["error"] != "":
            tool_label = "SQL"
            if state["tool_choice"] == "python":
                tool_label = "Python"
            err_msg = (
                f"I could not answer this after {state['attempts']} {tool_label} attempts. "
                f"Last error ({state['error_type']}): {state['error']}"
            )
            return {"answer": err_msg, "claims": [], "cited_answer": None}

        tag_id = "t1"
        if len(state["source_tags"]) > 0:
            tag_id = state["source_tags"][0]["tag_id"]

        rows_text = json.dumps(state["sql_result"].get("rows", []))
        code_used = state["sql_query"]
        if state["tool_choice"] == "python":
            code_used = state["python_code"]
        prompt = (
            f"Question: {state['question']}\n"
            f"SourceTag: {tag_id}\n"
            f"Code: {code_used}\n"
            f"Rows: {rows_text}"
        )
        if state["verify_error"] != "":
            prompt = (
                prompt
                + f"\n\nYour previous claims failed verification: {state['verify_error']}\n"
                + "Fix the numbers or tag_ids so every value matches Rows exactly."
            )

        reply = ask_llm_json(ANSWER_PROMPT, prompt, settings)
        summary = str(reply.get("summary", reply.get("answer", "")))
        raw_claims = reply.get("claims", [])
        if not isinstance(raw_claims, list):
            raw_claims = []

        return {"answer": summary, "claims": raw_claims}

    def verify_node(state: AgentState) -> dict:
        if state["error"] != "":
            return {}

        repair_num = state["verify_attempts"]
        source_tags: list[SourceTag] = []
        for tag_dict in state["source_tags"]:
            source_tags.append(SourceTag.model_validate(tag_dict))

        claims: list[Claim] = []
        for raw_claim in state["claims"]:
            if isinstance(raw_claim, dict):
                claims.append(
                    Claim(
                        text=str(raw_claim.get("text", "")),
                        values=_as_str_list(raw_claim.get("values", [])),
                        tag_ids=_as_str_list(raw_claim.get("tag_ids", [])),
                    )
                )

        is_repair = repair_num > 0
        checked, failures = verify_claims(
            db_path,
            claims,
            source_tags,
            is_repair=is_repair,
            python_outputs=state.get("python_outputs"),
        )

        if len(failures) > 0 and repair_num < MAX_VERIFY_REPAIRS:
            logger.info("Triggering 1 verification repair pass: %s", "; ".join(failures))
            return {
                "verify_attempts": repair_num + 1,
                "verify_error": "; ".join(failures),
            }

        table_preview = state["sql_result"].get("rows", [])
        cited = CitedAnswer(
            summary=state["answer"],
            claims=checked,
            source_tags=source_tags,
            table_preview=table_preview[:20],
        )
        return {
            "verify_error": "",
            "cited_answer": cited.model_dump(),
        }

    def route_after_plan(state: AgentState) -> str:
        if state["intent"] == "query":
            return "gather"
        return "clarify"

    def route_after_gather(state: AgentState) -> str:
        if state["error"] != "" and state["attempts"] < MAX_SQL_ATTEMPTS:
            return "gather"
        return "answer"

    def route_after_verify(state: AgentState) -> str:
        if state["verify_error"] != "":
            return "answer"
        return END

    builder = StateGraph(AgentState)
    builder.add_node("plan", plan_node)
    builder.add_node("clarify", clarify_node)
    builder.add_node("gather", gather_node)
    builder.add_node("answer", answer_node)
    builder.add_node("verify", verify_node)

    builder.add_edge(START, "plan")
    builder.add_conditional_edges(
        "plan",
        route_after_plan,
        {"gather": "gather", "clarify": "clarify"},
    )
    builder.add_edge("clarify", END)
    builder.add_conditional_edges(
        "gather",
        route_after_gather,
        {"gather": "gather", "answer": "answer"},
    )
    builder.add_edge("answer", "verify")
    builder.add_conditional_edges(
        "verify",
        route_after_verify,
        {"answer": "answer", END: END},
    )

    return builder.compile()


def run_agent_question(session_dir: Path, question: str, settings: Settings) -> dict:
    """Run one user question through the compiled LangGraph workflow."""
    catalog_path = session_dir / "catalog.sqlite"
    db_path = session_dir / "data.duckdb"
    summary = get_catalog_summary(catalog_path)

    graph = build_graph(db_path, catalog_path, settings)
    initial_state: AgentState = {
        "question": question,
        "catalog_summary": summary,
        "intent": "",
        "tool_choice": "sql",
        "clarify_message": "",
        "sql_query": "",
        "python_code": "",
        "sql_result": {},
        "python_outputs": {},
        "error": "",
        "error_type": "",
        "attempts": 0,
        "answer": "",
        "source_tags": [],
        "claims": [],
        "verify_attempts": 0,
        "verify_error": "",
        "cited_answer": None,
    }
    return graph.invoke(initial_state)
