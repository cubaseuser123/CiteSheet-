"""Thin OpenAI-compatible JSON LLM client with an offline stub mode."""

import json
import logging

from openai import OpenAI

from backend.config import Settings

logger = logging.getLogger(__name__)


def extract_first_file_and_table(user_prompt: str) -> tuple[str, str, list[str]]:
    """Read the first table name, source filename, and column list from catalog summary."""
    for line in user_prompt.splitlines():
        if not line.startswith("Table: "):
            continue

        parts = line.split("|")
        table_name = parts[0].replace("Table:", "").strip()
        filename = ""
        col_names: list[str] = []

        for part in parts:
            trimmed = part.strip()
            if trimmed.startswith("file:"):
                filename = trimmed.replace("file:", "").strip()
            elif trimmed.startswith("columns:"):
                raw_cols = trimmed.replace("columns:", "").strip()
                for item in raw_cols.split("; "):
                    name_only = item.split(" (")[0].strip()
                    if name_only != "":
                        col_names.append(name_only)

        return table_name, filename, col_names

    return "", "", []


def extract_first_table(user_prompt: str) -> tuple[str, list[str]]:
    """Read the first table name and column list from a catalog summary string."""
    table_name, _, col_names = extract_first_file_and_table(user_prompt)
    return table_name, col_names


def build_stub_python_script(user_prompt: str) -> str:
    """Return an offline script using stdlib/openpyxl that computes a column median."""
    _, filename, col_names = extract_first_file_and_table(user_prompt)
    target_file = filename or "sales.csv"
    metric_col = "revenue"
    if metric_col not in col_names and len(col_names) > 0:
        metric_col = col_names[-1]

    if target_file.lower().endswith(".xlsx"):
        loader_block = (
            "from openpyxl import load_workbook\n"
            "wb = load_workbook(path, data_only=True)\n"
            "ws = wb.active\n"
            "rows_iter = ws.iter_rows(values_only=True)\n"
            "headers = list(next(rows_iter, []))\n"
            "col_idx = len(headers) - 1\n"
            "for i, name in enumerate(headers):\n"
            f"    if str(name) == \"{metric_col}\":\n"
            "        col_idx = i\n"
            "        break\n"
            "for row in rows_iter:\n"
            "    if col_idx >= 0 and col_idx < len(row) and row[col_idx] is not None:\n"
            "        try:\n"
            "            nums.append(float(row[col_idx]))\n"
            "        except (TypeError, ValueError):\n"
            "            pass\n"
        )
    else:
        loader_block = (
            "import csv\n"
            'with open(path, "r", encoding="utf-8") as f:\n'
            "    reader = csv.DictReader(f)\n"
            "    for row in reader:\n"
            f'        raw = row.get("{metric_col}", "")\n'
            '        if raw is not None and str(raw).strip() != "":\n'
            "            try:\n"
            "                nums.append(float(raw))\n"
            "            except ValueError:\n"
            "                pass\n"
        )

    return (
        "import json\n"
        "import os\n"
        "import statistics\n"
        "from pathlib import Path\n\n"
        'data_dir = Path(os.environ.get("CITE_DATA_DIR", "/data"))\n'
        'out_dir = Path(os.environ.get("CITE_OUT_DIR", "/out"))\n'
        f'path = data_dir / "{target_file}"\n'
        "nums = []\n"
        f"{loader_block}"
        "median_val = 0.0\n"
        "if len(nums) > 0:\n"
        "    median_val = round(float(statistics.median(nums)), 2)\n"
        "payload = {\n"
        f'    "metric": "{metric_col}",\n'
        '    "median": median_val,\n'
        '    "row_count": len(nums),\n'
        "}\n"
        '(out_dir / "result.json").write_text(json.dumps([payload]), encoding="utf-8")\n'
        "print(json.dumps([payload]))\n"
    )


def build_stub_cited_reply(user_prompt: str) -> dict:
    """Build structured summary and claims from the Rows JSON line for offline M2/M3 runs."""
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
                "tool": "sql",
                "message": (
                    "Your question is ambiguous. Which column or metric do you want to analyze?"
                ),
            }
        if "stock price" in lower_user or "weather" in lower_user:
            return {
                "intent": "unanswerable",
                "tool": "sql",
                "message": "The uploaded spreadsheets do not contain that information.",
            }
        tool = "sql"
        for keyword in ("median", "correlation", "percentile", "standard deviation", "python"):
            if keyword in lower_user:
                tool = "python"
                break
        return {"intent": "query", "tool": tool, "message": ""}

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

    if "write a python" in lower_sys:
        return {"python": build_stub_python_script(user_prompt)}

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