"""Locked-down DuckDB SQL validation and read-only query execution"""

import logging
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp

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
