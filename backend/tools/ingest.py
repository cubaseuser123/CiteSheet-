"""CSV and Excel ingestion into DuckDB"""

import csv
import logging
from pathlib import Path

import duckdb
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from backend.tools.catalog import save_table_metadata

logger = logging.getLogger(__name__)

def clean_name(raw_name: str, fallback: str) -> str:
    """Turn non-standard header or filename into a safe lowercase SQL identifier"""
    chars: list[str] = []
    for ch in raw_name.strip().lower():
        if ch.isalnum():
            chars.append(ch)
        else:
            chars.append("_")
        
    cleaned = "".join(chars)
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    cleaned = cleaned.strip("_")

    if len(cleaned) == 0:
        return fallback 
    if cleaned[0].isdigit():
        return "col_" + cleaned 
    return cleaned 

def make_unique_headers(raw_headers: list[object]) -> list[str]:
    """Sanitize header names, append _2, _3 if two headers collide."""
    seen: dict[str, int] = {}
    headers: list[str] = []

    for index, raw in enumerate(raw_headers, start = 1):
        if raw is None: 
            base = f"col_{index}"
        else:
            base = clean_name(str(raw), f"col_{index}")
        
        if base == "_source_row":
            base = "source_row_col"
        
        if base in seen:
            seen[base] = seen[base] + 1
            headers.append(f"{base}_{seen[base]}")
        else:
            seen[base] = 1 
            headers.append(base)
    return headers 

def infer_dtype(values: list[object]) -> str:
    """Get the DuckDB column type (BIGINT, DOUBLE, or VARCHAR) from non-empty values."""
    saw_value = False 
    all_int = True 
    all_float = True 

    for value in values:
        if value is None:
            continue 
        text = str(value).strip()
        if text == "":
            continue 

        saw_value = True 

        if isinstance(value, bool):
            return "VARCHAR"
        
        if isinstance(value, int):
            continue 

        if isinstance(value, float):
            all_int = False
            continue

        try:
            int(text)
        except ValueError:
            all_int = False
            try:
                float(text)
            except ValueError:
                all_float = False

    if not saw_value:
        return "VARCHAR"
    if all_int:
        return "BIGINT"
    if all_float:
        return "DOUBLE"
    return "VARCHAR"


def convert_value(value: object, dtype:str) -> object:
    """Convert one cell value to match the taken DuckDB column type."""
    if value is None:
        return None 
    text = str(value).strip()
    if text == "":
        return None 
    if dtype == "BIGINT":
        return int(float(text))
    if dtype == "DOUBLE":
        return float(text)
    return text 

def row_is_empty(row: list[object]) -> bool:
    """Return True when every cell is None or blank."""
    for cell in row:
        if cell is not None and str(cell).strip() != "":
            return False
    return True

def register_sheet(
    db_path: Path,
    catalog_path: Path,
    filename: str,
    file_type: str,
    sheet_name: str,
    duckdb_name: str,
    raw_headers: list[object],
    data_rows: list[tuple[int, list[object]]],
    header_row: int,
) -> dict:
    """Create a DuckDB table with _source_row and save its metadata to SQLite."""
    headers = make_unique_headers(raw_headers)
    col_count = len(headers)

    column_meta: list[dict] = []
    dtypes: list[str] = []
    for col_idx in range(col_count):
        col_values: list[object] = []
        samples: list[str] = []
        for _, row in data_rows:
            cell = None
            if col_idx < len(row):
                cell = row[col_idx]
            col_values.append(cell)
            if cell is not None and str(cell).strip() != "" and len(samples) < 3:
                samples.append(str(cell).strip())

        dtype = infer_dtype(col_values)
        dtypes.append(dtype)
        column_meta.append(
            {
                "col_name": headers[col_idx],
                "excel_col": get_column_letter(col_idx + 1),
                "dtype": dtype,
                "sample_values": samples,
            }
        )

    col_defs: list[str] = ['"_source_row" BIGINT']
    for col_idx in range(col_count):
        col_defs.append(f'"{headers[col_idx]}" {dtypes[col_idx]}')

    placeholders_list: list[str] = ["?"]
    for _ in range(col_count):
        placeholders_list.append("?")
    placeholders = ", ".join(placeholders_list)

    prepared_rows: list[tuple] = []
    for source_row_num, row in data_rows:
        converted: list[object] = [source_row_num]
        for col_idx in range(col_count):
            cell = None
            if col_idx < len(row):
                cell = row[col_idx]
            converted.append(convert_value(cell, dtypes[col_idx]))
        prepared_rows.append(tuple(converted))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path))
    try:
        con.execute(f'CREATE OR REPLACE TABLE "{duckdb_name}" ({", ".join(col_defs)})')
        if len(prepared_rows) > 0:
            # parameterized executemany prevents broken quotes or SQL injection from cell text
            con.executemany(
                f'INSERT INTO "{duckdb_name}" VALUES ({placeholders})',
                prepared_rows,
            )
    finally:
        con.close()

    save_table_metadata(
        catalog_path=catalog_path,
        filename=filename,
        file_type=file_type,
        sheet_name=sheet_name,
        duckdb_name=duckdb_name,
        row_count=len(prepared_rows),
        header_row=header_row,
        columns=column_meta,
    )

    return {
        "duckdb_name": duckdb_name,
        "filename": filename,
        "sheet_name": sheet_name,
        "row_count": len(prepared_rows),
        "columns": column_meta,
    }


def ingest_file(
    file_path: Path,
    db_path: Path,
    catalog_path: Path,
    max_upload_mb: int = 10,
    max_rows: int = 50000,
) -> list[dict]:
    """Validate and load a CSV or .xlsx file into DuckDB and the SQLite catalog."""
    if not file_path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    max_bytes = max_upload_mb * 1024 * 1024
    if file_path.stat().st_size > max_bytes:
        raise ValueError(f"File exceeds {max_upload_mb} MB limit")

    ext = file_path.suffix.lower()
    if ext not in (".csv", ".xlsx"):
        raise ValueError(f"Unsupported file type: {ext}. Only .csv and .xlsx are allowed.")

    base_name = clean_name(file_path.stem, "sheet")
    registered: list[dict] = []

    if ext == ".csv":
        # shortcut: holds one sheet in memory before insert; chunk past ~50k rows
        raw_headers: list[object] = []
        data_rows: list[tuple[int, list[object]]] = []
        with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            for line_num, row in enumerate(reader, start=1):
                if line_num == 1:
                    raw_headers = list(row)
                    continue
                if row_is_empty(list(row)):
                    continue
                if len(data_rows) >= max_rows:
                    raise ValueError(f"CSV exceeds {max_rows} row limit")
                data_rows.append((line_num, list(row)))

        if len(raw_headers) == 0:
            raise ValueError("CSV file is empty")

        info = register_sheet(
            db_path=db_path,
            catalog_path=catalog_path,
            filename=file_path.name,
            file_type="csv",
            sheet_name="csv",
            duckdb_name=base_name,
            raw_headers=raw_headers,
            data_rows=data_rows,
            header_row=1,
        )
        registered.append(info)
        return registered

    # data_only=True reads cached formula results instead of raw '=SUM(...)' text
    wb = load_workbook(file_path, data_only=True, read_only=True)
    try:
        for sheet_name in wb.sheetnames:
            sheet = wb[sheet_name]
            raw_headers = []
            data_rows = []
            header_row_num = 1

            for row_num, values in enumerate(sheet.iter_rows(values_only=True), start=1):
                row_list = list(values)
                if len(raw_headers) == 0:
                    if row_is_empty(row_list):
                        continue
                    raw_headers = row_list
                    header_row_num = row_num
                    continue
                if row_is_empty(row_list):
                    continue
                if len(data_rows) >= max_rows:
                    raise ValueError(f"Sheet '{sheet_name}' exceeds {max_rows} row limit")
                data_rows.append((row_num, row_list))

            if len(raw_headers) == 0:
                logger.warning("Skipping empty sheet %s in %s", sheet_name, file_path.name)
                continue

            table_name = f"{base_name}_{clean_name(sheet_name, 'sheet')}"
            info = register_sheet(
                db_path=db_path,
                catalog_path=catalog_path,
                filename=file_path.name,
                file_type="xlsx",
                sheet_name=sheet_name,
                duckdb_name=table_name,
                raw_headers=raw_headers,
                data_rows=data_rows,
                header_row=header_row_num,
            )
            registered.append(info)
    finally:
        wb.close()

    if len(registered) == 0:
        raise ValueError("Excel file has no non-empty sheets")

    return registered