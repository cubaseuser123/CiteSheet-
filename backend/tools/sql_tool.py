"""Locked-down DuckDB SQL validation and read-only query execution"""

import logging
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp

from backend.tools.catalog import describe_table

logger = logging.getLogger(__name__)

BLOCKED_NODE_TYPES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Create,
    exp.Drop,
    exp.Command,
    exp.Pragma,
    exp.Copy,
    exp.Set,
)

def to_json_safe(value: object) -> object:
    """Turn dates and decimals into values json.dumps can handle"""
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value 

def validate_select_sql(sql: str) -> str:
    """Allow only a single read-only SELECT or WITH query."""
    cleaned = sql.strip()
    if cleaned == "":
        raise ValueError("SQL query is empty")
    
    try:
        statements = sqlglot.parse(cleaned, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        raise ValueError(f"Invalid SQL syntax: {exc}") from exc 
    
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("Only a single SQL statement is allowed")
    statement = statements[0]
    if not isinstance(statement, exp.Query):
        raise ValueError("Only read-only SELECT/WITH queries are allowed")

    found_blocked = statement.find(*BLOCKED_NODE_TYPES)
    if found_blocked is not None:
        raise ValueError(f"Disallowed SQL clause: {type(found_blocked).__name__}")
    return cleaned 

def run_sql(db_path: Path, sql: str, row_limit: int = 200) -> dict:
    """Execute one validated read-only SQL query against a locked-down DuckDB file."""
    safe_sql = validate_select_sql(sql)

    if not db_path.exists():
        raise FileNotFoundError(f"Session database not found: {db_path}")

    con = duckdb.connect(
        str(db_path),
        read_only = True, 
        config = {
            "enable_external_access" : False,
            "autoinstall_known_extensions" : False,
            "autoload_known_extensions" : False,
            "lock_configuration" : True,
        },
    )
    try:
        cursor = con.execute(safe_sql)
        columns : list[str] = []
        if cursor.description is not None:
            for col in cursor.description:
                columns.append(col[0])
        
        raw_rows = cursor.fetchall()
        total_rows = len(raw_rows)

        rows: list[dict] = []
        for raw_row in raw_rows[:row_limit]:
            row_dict: dict = {}
            for idx, col_name in enumerate(columns):
                row_dict[col_name] = to_json_safe(raw_row[idx])
            rows.append(row_dict)
        
        logger.info("Executed SQL (%s total rows): %s", total_rows, safe_sql)
        return {
            "columns": columns,
            "rows": rows,
            "row_count": total_rows,
            "sql": safe_sql,
        }
    finally:
        con.close()

def extract_sql_provenance(
    db_path: Path, 
    catalog_path: Path, 
    sql: str,
    tag_id: str = "t1",
    row_limit : int = 200,
) -> dict | None:
    """Recover file, sheet, Excel columns, and _source_row IDs for a SQL query."""
    safe_sql = validate_select_sql(sql)
    parsed = sqlglot.parse_one(safe_sql, read="duckdb")

    table_node = parsed.find(exp.Table)
    if table_node is None:
        return None 
    
    table_name = table_node.name 
    meta = describe_table(catalog_path, table_name)
    if meta is None:
        return None 
    
    col_lookup: dict[str, dict] = {}
    all_col_names: list[str] = []
    all_excel_cols: list[str] = []
    for col in meta["columns"]: 
        col_lookup[col["col_name"].lower()] = col 
        all_col_names.append(col["col_name"])
        all_excel_cols.append(col["excel_col"])

    used_cols: list[str] = []
    used_excel_cols: list[str] = []
    for col_node in parsed.find_all(exp.Column):
        lower_col = col_node.name.lower()
        if lower_col == "_source_row":
            continue
        if lower_col in col_lookup:
            entry = col_lookup[lower_col]
            if entry["col_name"] not in used_cols:
                used_cols.append(entry["col_name"])
                used_excel_cols.append(entry["excel_col"])

    # queries like SELECT COUNT(*) FROM sales have no Column nodes, so fall back to all columns
    if len(used_cols) == 0:
        used_cols = all_col_names
        used_excel_cols = all_excel_cols

    # shortcut: extracts single-table WHERE clause; complex JOIN provenance falls back to all rows
    where_node = parsed.find(exp.Where)
    if where_node is not None and len(list(parsed.find_all(exp.Table))) == 1:
        where_sql = where_node.sql(dialect="duckdb")
        row_sql = (
            f'SELECT "_source_row" FROM "{table_name}" {where_sql} ORDER BY "_source_row"'
        )
    else:
        row_sql = f'SELECT "_source_row" FROM "{table_name}" ORDER BY "_source_row"'

    source_rows: list[int] = []
    total_matching = 0
    try:
        row_res = run_sql(db_path, row_sql, row_limit=row_limit)
        total_matching = row_res["row_count"]
        for row in row_res["rows"]:
            if row.get("_source_row") is not None:
                source_rows.append(int(row["_source_row"]))
    except (ValueError, duckdb.Error) as exc:
        logger.warning("Provenance row lookup skipped for %s: %s", table_name, exc)

    return {
        "tag_id": tag_id,
        "file": meta["filename"],
        "sheet": str(meta["sheet_name"]),
        "columns": used_cols,
        "excel_cols": used_excel_cols,
        "source_rows": source_rows,
        "total_matching_rows": total_matching,
        "code_type": "sql",
        "code": safe_sql,
    }


def fetch_source_rows(
    db_path: Path,
    catalog_path: Path,
    table_name: str,
    source_rows: list[int] | None = None,
    window: int = 5,
    max_rows: int = 200,
) -> dict:
    """Return original spreadsheet rows (around cited _source_row IDs or from row 1)."""
    meta = describe_table(catalog_path, table_name)
    if meta is None:
        raise ValueError(f"Unknown table: {table_name}")

    safe_table = meta["duckdb_name"]
    if source_rows is not None and len(source_rows) > 0:
        min_row = min(source_rows) - window
        if min_row < 1:
            min_row = 1
        max_row = max(source_rows) + window
        query = (
            f'SELECT * FROM "{safe_table}" '
            f'WHERE "_source_row" BETWEEN {int(min_row)} AND {int(max_row)} '
            f'ORDER BY "_source_row" LIMIT {int(max_rows)}'
        )
    else:
        query = f'SELECT * FROM "{safe_table}" ORDER BY "_source_row" LIMIT {int(max_rows)}'

    result = run_sql(db_path, query, row_limit=max_rows)
    return {
        "table": meta,
        "rows": result["rows"],
        "total_rows": meta["row_count"],
    }