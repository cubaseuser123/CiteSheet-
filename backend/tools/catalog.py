"""SQLite catalog storing uploaded spreadsheet files, tables, and column metadata."""

import json
import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

def init_catalog(catalog_path:Path) -> None: 
    """Create the three catalog tables if they don't exist yet"""
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(catalog_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS files(
            file_id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            file_type TEXT NOT NULL  
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tables(
                table_id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                sheet_name TEXT NOT NULL,
                duckdb_name TEXT NOT NULL UNIQUE,
                row_count INTEGER NOT NULL,
                header_row INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS columns(
            col_id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_id INTEGER NOT NULL,
            col_name TEXT NOT NULL,
            excel_col TEXT NOT NULL,
            dtype TEXT NOT NULL,
            sample_values TEXT NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def save_table_metadata(
    catalog_path : Path,
    filename: str,
    file_type: str, 
    sheet_name: str,
    duckdb_name: str,
    row_count: int,
    header_row: int,
    columns: list[dict],
) -> int:
    """Insert or replace metadata for one registered DuckDB table."""
    init_catalog(catalog_path)
    conn = sqlite3.connect(catalog_path)
    try:
        old_row = conn.execute(
            "SELECT table_id FROM tables WHERE duckdb_name=?", (duckdb_name,)
        ).fetchone()
        if old_row is not None:
            old_table_id = old_row[0]
            conn.execute("DELETE FROM columns WHERE table_id=?", (old_table_id,))
            conn.execute("DELETE FROM tables WHERE table_id=?", (old_table_id,))

        file_row = conn.execute(
            "SELECT file_id FROM files WHERE filename = ? AND file_type=?", (filename, file_type),
        ).fetchone()
        if file_row is None:
            cursor = conn.execute(
                "INSERT INTO files (filename, file_type) VALUES (?, ?)", (filename, file_type),
            )
            file_id = int(cursor.lastrowid)
        else:
            file_id = int(file_row[0])
        
        cursor = conn.execute(
            """
            INSERT INTO tables (file_id, sheet_name, duckdb_name, row_count, header_row)
            VALUES (?, ?, ?, ?, ?)
            """,
            (file_id, sheet_name, duckdb_name, row_count, header_row),
        )
        table_id = int(cursor.lastrowid)

        for col in columns:
            conn.execute(
                """
                INSERT INTO columns (table_id, col_name, excel_col, dtype, sample_values)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    table_id,
                    col["col_name"],
                    col["excel_col"],
                    col["dtype"],
                    json.dumps(col["sample_values"]),
                ),
            )
        
        conn.commit()
        logger.info("Cataloged table %s (%s rows)", duckdb_name, row_count)
        return table_id 
    finally:
        conn.close()

def list_tables(catalog_path: Path) -> list[dict]:
    """Return all registered tables for the session."""
    if not catalog_path.exists():
        return []
    conn = sqlite3.connect(catalog_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT t.table_id, f.filename, f.file_type, t.sheet_name,
                   t.duckdb_name, t.row_count, t.header_row
            FROM tables t
            JOIN files f ON f.file_id = t.file_id
            ORDER BY t.duckdb_name
            """
        ).fetchall()

        results: list[dict] = []
        for row in rows:
            results.append(dict(row))
        return results 
    finally:
        conn.close()


def describe_table(catalog_path: Path, duckdb_name:str) -> dict | None:
    """Return table metadata plus column detail for one table from DuckDB."""
    if not catalog_path.exists():
        return None

    conn = sqlite3.connect(catalog_path)
    conn.row_factory = sqlite3.Row
    try:
        table_row = conn.execute(
            """
            SELECT t.table_id, f.filename, f.file_type, t.sheet_name,
                   t.duckdb_name, t.row_count, t.header_row
            FROM tables t
            JOIN files f ON f.file_id = t.file_id
            WHERE t.duckdb_name = ?
            """, (duckdb_name,),
        ).fetchone()
        if table_row is None:
            return None 
        
        col_rows = conn.execute(
            """
            SELECT col_name, excel_col, dtype, sample_values
            FROM columns
            WHERE table_id = ?
            ORDER BY col_id
            """,
            (table_row["table_id"],),
        ).fetchall()

        cols: list[dict] = []
        for col_row in col_rows:
            cols.append(
                {
                    "col_name": col_row["col_name"],
                    "excel_col": col_row["excel_col"],
                    "dtype": col_row["dtype"],
                    "sample_values": json.loads(col_row["sample_values"]),
                }
            )
        info = dict(table_row)
        info["columns"] = cols 
        return info 
    finally:
        conn.close()


def get_catalog_summary(catalog_path: Path) -> str:
    """Build a compact text overview of all tables for the LLM prompt."""
    tables = list_tables(catalog_path)
    if len(tables) == 0:
        return "No tables registered yet."

    lines: list[str] = []
    for table in tables:
        details = describe_table(catalog_path, table["duckdb_name"])
        if details is None:
            continue

        col_parts: list[str] = []
        for col in details["columns"]:
            # samples stop the LLM guessing wrong casing like 'NORTH' in WHERE clauses
            samples = ", ".join(col["sample_values"])
            col_parts.append(
                f"{col['col_name']} ({col['dtype']}, col {col['excel_col']}, samples: {samples})"
            )

        # '; ' between columns because sample values themselves contain ', '
        joined_cols = "; ".join(col_parts)
        lines.append(
            f"Table: {details['duckdb_name']} | file: {details['filename']} "
            f"| sheet: {details['sheet_name']} | rows: {details['row_count']} "
            f"| columns: {joined_cols}"
        )

    return "\n".join(lines)


        