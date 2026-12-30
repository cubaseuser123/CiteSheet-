"""Tests for deterministic claim and citation verification."""

from pathlib import Path

import pytest
from openpyxl import Workbook

from backend.agent.state import Claim, SourceTag
from backend.agent.verify import (
    extract_result_values,
    normalize_number_text,
    value_matches_result,
    verify_claims,
)
from backend.tools.ingest import ingest_file


def _make_sales_workbook(path: Path) -> None:
    """Create a small two-row workbook for verification tests."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["region", "revenue"])
    ws.append(["West", 142500])
    ws.append(["East", 85000])
    wb.save(path)


def test_normalize_number_text_and_matching() -> None:
    """Number parser and value matcher should handle currency, suffixes, percents, and labels."""
    assert normalize_number_text("$142.5k") == 142500.0
    assert normalize_number_text("2.5M") == 2500000.0
    assert normalize_number_text("1.2b") == 1200000000.0
    assert normalize_number_text("14.3%") == pytest.approx(0.143)
    assert normalize_number_text("not a number") is None

    numbers = [142500.0, 14.3]
    texts = ["west", "east"]
    assert value_matches_result("$142.5k", numbers, texts) is True
    assert value_matches_result("14.3%", numbers, texts) is True
    assert value_matches_result("West", numbers, texts) is True
    assert value_matches_result("East", numbers, texts) is True
    assert value_matches_result("North", numbers, texts) is False
    assert value_matches_result("999999", numbers, texts) is False


def test_extract_result_values_handles_bool_and_numbers() -> None:
    """Booleans should be extracted as lowercase text, not coerced into 1.0 or 0.0."""
    rows = [
        {"region": "West", "revenue": 100, "active": True, "note": None, "tag": "Q1"},
    ]
    numbers, texts = extract_result_values(rows)
    assert numbers == [100.0]
    assert texts == ["west", "true", "q1"]


def test_verify_claims_statuses_and_failures(tmp_path: Path) -> None:
    """verify_claims should re-run SQL and mark verified, revised, or unverified accurately."""
    xlsx_path = tmp_path / "sales.xlsx"
    db_path = tmp_path / "session.duckdb"
    catalog_path = tmp_path / "catalog.sqlite"
    _make_sales_workbook(xlsx_path)
    tables = ingest_file(xlsx_path, db_path, catalog_path)
    table_name = tables[0]["duckdb_name"]

    tag = SourceTag(
        tag_id="t1",
        file="sales.xlsx",
        sheet="Sales",
        columns=["region", "revenue"],
        excel_cols=["A", "B"],
        source_rows=[2, 3],
        total_matching_rows=2,
        code_type="sql",
        code=f'SELECT region, revenue FROM "{table_name}"',
    )

    claims = [
        Claim(text="West had 142.5k revenue.", values=["West", "$142.5k"], tag_ids=["t1"]),
        Claim(text="Uncited claim.", values=["85000"], tag_ids=[]),
        Claim(text="Unknown tag.", values=["West"], tag_ids=["t99"]),
        Claim(text="Wrong figure.", values=["999000"], tag_ids=["t1"]),
    ]

    checked, failures = verify_claims(db_path, claims, [tag], is_repair=False)
    assert checked[0].status == "verified"
    assert checked[1].status == "unverified"
    assert checked[2].status == "unverified"
    assert checked[3].status == "unverified"
    assert len(failures) == 4

    repaired, repair_failures = verify_claims(
        db_path,
        [Claim(text="East had 85000.", values=["East", "85000"], tag_ids=["t1"])],
        [tag],
        is_repair=True,
    )
    assert repaired[0].status == "revised"
    assert repair_failures == []


def test_verify_claims_handles_python_tag_without_rerunning(tmp_path: Path) -> None:
    """Python tags should verify against recorded python_outputs without running Docker."""
    db_path = tmp_path / "missing.duckdb"
    py_tag = SourceTag(
        tag_id="t1",
        file="sales.csv",
        sheet="csv",
        columns=[],
        excel_cols=[],
        source_rows=[],
        total_matching_rows=1,
        code_type="python",
        code="print(125.5)",
    )
    ok_claim = Claim(text="Median revenue is 125.5.", values=["125.5"], tag_ids=["t1"])
    bad_claim = Claim(text="Median revenue is 999.", values=["999"], tag_ids=["t1"])

    checked, failures = verify_claims(
        db_path,
        [ok_claim, bad_claim],
        [py_tag],
        python_outputs={"t1": [{"median": 125.5}]},
    )
    assert checked[0].status == "verified"
    assert checked[1].status == "unverified"
    assert len(failures) == 1

    missing_checked, missing_failures = verify_claims(
        db_path,
        [ok_claim],
        [py_tag],
        python_outputs={},
    )
    assert missing_checked[0].status == "unverified"
    assert len(missing_failures) == 2
