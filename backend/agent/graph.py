"""A single agent LangGraph workflow: plan -> clarify | gather (retry <= 3) -> answer."""

import json
import logging
from pathlib import Path
from typing import TypedDict

import duckdb
from langgraph.graph import END, START, StateGraph

from backend.agent.llm_client import ask_llm_json
from backend.config import Settings
from backend.tools.catalog import get_catalog_summary
from backend.tools.sql_tool import run_sql

logger = logging.getLogger(__name__)

MAX_SQL_ATTEMPTS = 3

PLAN_PROMPT = (
    "Classify the user's spreadsheet question. "
    'Return JSON: {"intent": "query" | "ambiguous" | "unanswerable", "message": "..."}. '
    "Use 'ambiguous' if a term could match multiple columns, "
    "'unanswerable' if the catalog lacks the data."
)

SQL_PROMPT = (
    "Write a DuckDB read-only SELECT or WITH query answering the user's question "
    'using ONLY the catalog. Return JSON: {"sql": "SELECT ..."}.'
)

ANSWER_PROMPT = (
    "Write a short, plain-English answer strictly using the SQL result rows provided. "
    'Do not invent numbers. Return JSON: {"answer": "..."}.'
)


class AgentState(TypedDict):
    """Shared state passed from one LangGraph node to the next."""

    question: str
    catalog_summary: str
    intent: str
    clarify_message: str
    sql_query: str
    sql_result: dict
    error: str
    error_type: str
    attempts: int
    answer: str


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


def build_graph(db_path: Path, settings: Settings):
    """Build and compile StateGraph bound to one session database."""

    # this node will accept the prompt and decide what type of a prompt is it
    def plan_node(state: AgentState) -> dict:
        prompt = f"Catalog:\n{state['catalog_summary']}\n\nQuestion: {state['question']}"
        result = ask_llm_json(PLAN_PROMPT, prompt, settings)
        intent = str(result.get("intent", "query"))
        if intent not in ("query", "ambiguous", "unanswerable"):
            intent = "query"
        return {
            "intent": intent,
            "clarify_message": str(result.get("message", "")),
        }

    # this node will ask a clarifying question before execution
    def clarify_node(state: AgentState) -> dict:
        msg = state["clarify_message"]
        if msg == "":
            msg = "Could you clarify which table or column you want to analyze?"
        return {"answer": msg}

    # this node will calculate the sql code and return it back
    def gather_node(state: AgentState) -> dict:
        attempt_num = state["attempts"] + 1
        user_prompt = (
            f"Catalog:\n{state['catalog_summary']}\n\n"
            f"Question: {state['question']}"
        )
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
            return {
                "sql_query": result["sql"],
                "sql_result": result,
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
                "error": str(exc),
                "error_type": error_type,
                "attempts": attempt_num,
            }

    # this node forms the answer to be given back to the user
    def answer_node(state: AgentState) -> dict:
        if state["error"] != "":
            return {
                "answer": (
                    f"I could not answer this after {state['attempts']} SQL attempts. "
                    f"Last error ({state['error_type']}): {state['error']}"
                )
            }

        rows_text = json.dumps(state["sql_result"].get("rows", []))
        prompt = (
            f"Question: {state['question']}\n"
            f"SQL: {state['sql_query']}\n"
            f"Rows: {rows_text}"
        )
        reply = ask_llm_json(ANSWER_PROMPT, prompt, settings)
        return {"answer": str(reply.get("answer", ""))}

    # this will act like a conditional edge
    def route_after_plan(state: AgentState) -> str:
        if state["intent"] == "query":
            return "gather"
        return "clarify"

    # this will act like a conditional edge
    def route_after_gather(state: AgentState) -> str:
        if state["error"] != "" and state["attempts"] < MAX_SQL_ATTEMPTS:
            return "gather"
        return "answer"

    builder = StateGraph(AgentState)
    builder.add_node("plan", plan_node)
    builder.add_node("clarify", clarify_node)
    builder.add_node("gather", gather_node)
    builder.add_node("answer", answer_node)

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
    builder.add_edge("answer", END)

    return builder.compile()


def run_agent_question(session_dir: Path, question: str, settings: Settings) -> dict:
    """Run one user question through the compiled LangGraph workflow."""
    catalog_path = session_dir / "catalog.sqlite"
    db_path = session_dir / "data.duckdb"
    summary = get_catalog_summary(catalog_path)

    graph = build_graph(db_path, settings)
    initial_state: AgentState = {
        "question": question,
        "catalog_summary": summary,
        "intent": "",
        "clarify_message": "",
        "sql_query": "",
        "sql_result": {},
        "error": "",
        "error_type": "",
        "attempts": 0,
        "answer": "",
    }
    return graph.invoke(initial_state)




