"""Thin OpenAI-compatible JSON LLM client with an offline stub mode."""

import json
import logging

from openai import OpenAI

from backend.config import Settings

logger = logging.getLogger(__name__)


def extract_first_table(user_prompt: str) -> tuple[str, list[str]]:
    """Read the first table name and column list from a catalog summary string."""
    for line in user_prompt.splitlines():
        if not line.startswith("Table: "):
            continue

        parts = line.split("|")
        table_name = parts[0].replace("Table:", "").strip()
        col_names: list[str] = []

        for part in parts:
            trimmed = part.strip()
            if trimmed.startswith("columns:"):
                raw_cols = trimmed.replace("columns:", "").strip()
                for item in raw_cols.split("; "):
                    name_only = item.split(" (")[0].strip()
                    if name_only != "":
                        col_names.append(name_only)

        return table_name, col_names

    return "", []


def build_stub_cited_reply(user_prompt: str) -> dict:
    """Build structured summary and claims from the Rows JSON line for offline M2 runs."""
    rows_line = ""
    tag_id = "t1"

    for line in user_prompt.splitlines():
        stripped = line.strip()
        if stripped.startswith("Rows:"):
            rows_line = stripped
        elif stripped.startswith("SourceTag:"):
            candidate = stripped.replace("SourceTag:", "", 1).strip()
            if candidate != "":
                tag_id = candidate
        elif stripped.startswith("[") and "]" in stripped:
            candidate = stripped[1 : stripped.index("]")].strip()
            if candidate != "":
                tag_id = candidate

    if rows_line == "":
        return {"summary": "Query completed.", "claims": [], "answer": "Query completed."}

    raw_json = rows_line[len("Rows:") :].strip()
    try:
        parsed_rows = json.loads(raw_json)
    except json.JSONDecodeError:
        parsed_rows = []

    if not isinstance(parsed_rows, list) or len(parsed_rows) == 0:
        msg = "No matching rows were found."
        return {"summary": msg, "claims": [], "answer": msg}

    first_row = parsed_rows[0]
    values: list[str] = []
    parts: list[str] = []
    if isinstance(first_row, dict):
        for key, val in first_row.items():
            if val is not None:
                values.append(str(val))
                parts.append(f"{key}={val}")

    claim_text = "Top result: " + ", ".join(parts)
    summary = f"Based on the query result, here are the rows: {rows_line}"
    return {
        "summary": summary,
        "claims": [{"text": claim_text, "values": values, "tag_ids": [tag_id]}],
        "answer": summary,
    }


def stub_llm_json(system_prompt: str, user_prompt: str) -> dict:
    """Return deterministic JSON responses so runs and tests work offline."""
    lower_sys = system_prompt.lower()
    lower_user = user_prompt.lower()

    if "classify" in lower_sys:
        if "ambiguous" in lower_user or "vague" in lower_user:
            return {
                "intent": "ambiguous",
                "message": (
                    "Your question is ambiguous. Which column or metric do you want to analyze?"
                ),
            }
        if "stock price" in lower_user or "weather" in lower_user:
            return {
                "intent": "unanswerable",
                "message": "The uploaded spreadsheets do not contain that information.",
            }
        return {"intent": "query", "message": ""}

    if "write a duckdb" in lower_sys:
        table_name, col_names = extract_first_table(user_prompt)
        if table_name == "":
            return {"sql": "SELECT 1 AS ok"}
        if "region" in col_names and "revenue" in col_names:
            return {
                "sql": (
                    f'SELECT region, SUM(revenue) AS total_revenue '
                    f'FROM "{table_name}" GROUP BY region ORDER BY total_revenue DESC'
                )
            }
        return {"sql": f'SELECT * FROM "{table_name}" LIMIT 5'}

    if "claims" in lower_sys:
        return build_stub_cited_reply(user_prompt)

    # final answer step: echo a simple summary including the returned rows
    for line in user_prompt.splitlines():
        if line.startswith("Rows:"):
            return {"answer": f"Based on the query result, here are the rows: {line}"}

    return {"answer": "Query completed."}


def ask_llm_json(system_prompt: str, user_prompt: str, settings: Settings) -> dict:
    """Ask either the offline stub or the configured OpenAI-compatible model for JSON."""
    if settings.llm_stub_mode:
        logger.info("Using offline stub LLM")
        return stub_llm_json(system_prompt, user_prompt)

    # timeout stops a hung free-tier endpoint from freezing the request forever
    client = OpenAI(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        timeout=30.0,
    )
    response = client.chat.completions.create(
        model=settings.llm_model,
        temperature=0,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )

    content = response.choices[0].message.content
    if content is None:
        raise ValueError("LLM returned an empty response")

    text = content.strip()
    # some free-tier models wrap JSON in ```json fences even in json mode
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM did not return valid JSON: {exc}") from exc