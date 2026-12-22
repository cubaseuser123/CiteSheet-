"""Plain pytest checks for catalog, ingestion, and locked-down DuckDB SQL."""

import csv
from pathlib import Path

import duckdb
import pytest
from openpyxl import Workbook

from backend.tools.catalog import describe_table, get_catalog_summary, list_tables
from backend.tools.ingest import ingest_file
from backend.tools.sql_tool import run_sql, validate_select_sql


def test_ingest_csv_and_xlsx_preserves_source_row_and_excel_col(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["region", "revenue"])
        writer.writerow(["North", 100])
        writer.writerow(["West", 250])

    xlsx_path = tmp_path / "targets.xlsx"
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Q3_Targets"
    sheet.append(["region", "target"])
    sheet.append(["North", 120])
    wb.save(xlsx_path)

    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"

    ingest_file(csv_path, db_path, catalog_path)
    ingest_file(xlsx_path, db_path, catalog_path)

    result = run_sql(
        db_path,
        'SELECT _source_row, region, revenue FROM "sales" ORDER BY _source_row',
    )
    assert result["rows"][0] == {"_source_row": 2, "region": "North", "revenue": 100}
    assert result["rows"][1] == {"_source_row": 3, "region": "West", "revenue": 250}

    meta = describe_table(catalog_path, "targets_q3_targets")
    assert meta is not None
    assert meta["columns"][0]["excel_col"] == "A"
    assert meta["columns"][1]["excel_col"] == "B"


def test_validate_select_sql_blocks_mutations_and_multi_statements() -> None:
    assert validate_select_sql("SELECT 1") == "SELECT 1"

    with pytest.raises(ValueError):
        validate_select_sql("DELETE FROM sales")

    with pytest.raises(ValueError):
        validate_select_sql("DROP TABLE sales")

    with pytest.raises(ValueError):
        validate_select_sql("SELECT 1; SELECT 2")


def test_run_sql_blocks_external_file_reads(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret.csv"
    secret_file.write_text("secret\nDO_NOT_READ\n", encoding="utf-8")

    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")

    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    ingest_file(csv_path, db_path, catalog_path)

    safe_path = secret_file.as_posix()
    with pytest.raises(duckdb.Error):
        run_sql(db_path, f"SELECT * FROM read_csv_auto('{safe_path}')")


def test_catalog_summary_lists_registered_table(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")

    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    ingest_file(csv_path, db_path, catalog_path)

    summary = get_catalog_summary(catalog_path)
    assert "Table: sales" in summary
    assert "revenue (BIGINT, col B, samples: 100)" in summary


def test_reupload_replaces_existing_table_metadata(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\n", encoding="utf-8")

    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    ingest_file(csv_path, db_path, catalog_path)

    csv_path.write_text("region,revenue\nNorth,100\nWest,250\n", encoding="utf-8")
    ingest_file(csv_path, db_path, catalog_path)

    tables = list_tables(catalog_path)
    assert len(tables) == 1
    meta = describe_table(catalog_path, "sales")
    assert meta is not None
    assert meta["row_count"] == 2


def test_ingest_sample_datasets_and_query_ground_truth(tmp_path: Path) -> None:
    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"

    ingest_file(Path("data/sales.csv"), db_path, catalog_path)
    ingest_file(Path("data/targets.xlsx"), db_path, catalog_path)

    tables = list_tables(catalog_path)
    assert len(tables) == 3

    meta = describe_table(catalog_path, "sales")
    assert meta is not None
    assert meta["row_count"] == 96

    res = run_sql(
        db_path,
        "SELECT SUM(revenue) AS total FROM sales WHERE refund_status = 'Completed'",
    )
    assert res["rows"][0]["total"] == 1392109
