"""Plain pytest checks for catalog, ingestion, and locked-down DuckDB SQL."""

import csv
from pathlib import Path

import duckdb
import pytest
from openpyxl import Workbook

from backend.agent.state import CitedAnswer, Claim, SourceTag
from backend.config import Settings
from backend.tools.catalog import describe_table, get_catalog_summary, list_tables
from backend.tools.ingest import ingest_file
from backend.tools.sql_tool import (
    extract_sql_provenance,
    fetch_source_rows,
    run_sql,
    validate_select_sql,
)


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


def test_config_has_default_cors_origins() -> None:
    cfg = Settings()
    assert "http://localhost:3000" in cfg.cors_origins
    assert "http://127.0.0.1:3000" in cfg.cors_origins


def test_state_models_validate_cited_answer() -> None:
    tag = SourceTag(
        tag_id="t1",
        file="sales.csv",
        sheet="csv",
        columns=["region", "revenue"],
        excel_cols=["A", "B"],
        source_rows=[2, 3],
        total_matching_rows=2,
        code_type="sql",
        code="SELECT * FROM sales",
    )
    claim = Claim(text="Total is 350", values=["350"], tag_ids=["t1"])
    cited = CitedAnswer(summary="Total is 350", claims=[claim], source_tags=[tag])

    assert cited.source_tags[0].tag_id == "t1"
    assert cited.source_tags[0].source_rows == [2, 3]
    assert cited.claims[0].status == "unverified"


def test_extract_sql_provenance_tracks_where_and_count_star(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\nWest,250\nWest,50\n", encoding="utf-8")
    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    ingest_file(csv_path, db_path, catalog_path)

    sql = "SELECT SUM(revenue) AS total FROM sales WHERE region = 'West'"
    tag = extract_sql_provenance(db_path, catalog_path, sql, tag_id="t1")
    assert tag is not None
    assert tag["columns"] == ["revenue", "region"]
    assert tag["excel_cols"] == ["B", "A"]
    assert tag["source_rows"] == [3, 4]
    assert tag["total_matching_rows"] == 2

    count_tag = extract_sql_provenance(
        db_path,
        catalog_path,
        "SELECT COUNT(*) AS n FROM sales",
        tag_id="t2",
    )
    assert count_tag is not None
    assert count_tag["columns"] == ["region", "revenue"]
    assert count_tag["excel_cols"] == ["A", "B"]
    assert count_tag["source_rows"] == [2, 3, 4]
    assert count_tag["total_matching_rows"] == 3


def test_fetch_source_rows_window_and_unknown_table(tmp_path: Path) -> None:
    csv_path = tmp_path / "sales.csv"
    csv_path.write_text("region,revenue\nNorth,100\nWest,250\nWest,50\n", encoding="utf-8")
    db_path = tmp_path / "data.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    ingest_file(csv_path, db_path, catalog_path)

    fetched = fetch_source_rows(db_path, catalog_path, "sales", source_rows=[3], window=1)
    assert fetched["total_rows"] == 3
    row_nums: list[int] = []
    for row in fetched["rows"]:
        row_nums.append(int(row["_source_row"]))
    assert row_nums == [2, 3, 4]

    with pytest.raises(ValueError):
        fetch_source_rows(db_path, catalog_path, "nonexistent")
