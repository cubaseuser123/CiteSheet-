"""Checkpoint 1 tests: DuckDB lockdown and sqlglot read-only AST enforcement."""

from pathlib import Path

import duckdb
import pytest

from backend.tools.ingest import ingest_file
from backend.tools.sql_tool import run_sql


def _prepare_session_db(tmp_path: Path) -> Path:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\nWest,250\n", encoding="utf-8")
    db_path = tmp_path / "data.duckdb"
    ingest_file(csv_path, db_path, tmp_path / "catalog.sqlite")
    return db_path


@pytest.mark.parametrize(
    "blocked_sql",
    [
        "SELECT * FROM read_csv_auto('/etc/passwd')",
        "SELECT * FROM read_text('secret.txt')",
        "COPY sales TO 'leak.csv'",
        "INSTALL httpfs",
        "ATTACH 'other.duckdb' AS other_db",
        "PRAGMA database_list",
        "DROP TABLE sales",
        "INSERT INTO sales VALUES (1, 'Hack', 999)",
        "SELECT 1; DROP TABLE sales",
    ],
)
def test_duckdb_and_ast_block_unsafe_sql(tmp_path: Path, blocked_sql: str) -> None:
    """Both AST parsing and DuckDB external-access lockdown must reject unsafe queries."""
    db_path = _prepare_session_db(tmp_path)
    with pytest.raises((ValueError, duckdb.Error)):
        run_sql(db_path, blocked_sql)


def test_duckdb_blocks_external_file_functions_even_inside_select(tmp_path: Path) -> None:
    """Even if a SELECT slips past AST checks, DuckDB enable_external_access=False blocks I/O."""
    db_path = _prepare_session_db(tmp_path)
    secret_file = tmp_path / "host_secret.csv"
    secret_file.write_text("secret\nTOP_SECRET_VALUE\n", encoding="utf-8")

    with pytest.raises(duckdb.Error):
        run_sql(db_path, f"SELECT * FROM read_csv('{secret_file.as_posix()}')")
