"""End-to-end M1 API tests using FastAPI TestClient and offline stub LLM."""

from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook

from backend.app.main import app
from backend.config import settings

client = TestClient(app)


def test_healthz() -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_upload_csv_and_xlsx_then_ask(tmp_path: Path) -> None:
    old_dir = settings.sessions_dir
    old_stub = settings.llm_stub_mode
    settings.sessions_dir = tmp_path
    settings.llm_stub_mode = True
    try:
        csv_bytes = b"region,revenue\nNorth,18200\nWest,21500\n"
        r1 = client.post(
            "/api/sessions/demo-1/upload",
            files={"file": ("sales.csv", csv_bytes, "text/csv")},
        )
        assert r1.status_code == 200
        r1_body = r1.json()
        assert r1_body["filename"] == "sales.csv"
        assert len(r1_body["tables"]) == 1

        wb = Workbook()
        sheet = wb.active
        sheet.title = "Targets"
        sheet.append(["region", "target_revenue"])
        sheet.append(["West", 20000])
        buf = BytesIO()
        wb.save(buf)

        xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        r2 = client.post(
            "/api/sessions/demo-1/upload",
            files={"file": ("targets.xlsx", buf.getvalue(), xlsx_mime)},
        )
        assert r2.status_code == 200

        tables_resp = client.get("/api/sessions/demo-1/tables")
        assert tables_resp.status_code == 200
        assert len(tables_resp.json()["tables"]) == 2

        ask_resp = client.post(
            "/api/sessions/demo-1/ask",
            json={"question": "What is the total revenue by region?"},
        )
        assert ask_resp.status_code == 200
        body = ask_resp.json()
        assert body["intent"] == "query"
        assert body["attempts"] == 1
        assert body["sql_result"]["row_count"] == 2
        assert "North" in body["answer"]
        assert "West" in body["answer"]
    finally:
        settings.sessions_dir = old_dir
        settings.llm_stub_mode = old_stub


def test_ask_validation_and_ambiguous_question(tmp_path: Path) -> None:
    old_dir = settings.sessions_dir
    old_stub = settings.llm_stub_mode
    settings.sessions_dir = tmp_path
    settings.llm_stub_mode = True
    try:
        empty_resp = client.post("/api/sessions/demo-2/ask", json={"question": "   "})
        assert empty_resp.status_code == 400

        no_file_resp = client.post(
            "/api/sessions/demo-2/ask",
            json={"question": "Total revenue?"},
        )
        assert no_file_resp.status_code == 400

        csv_bytes = b"region,revenue\nNorth,100\n"
        up = client.post(
            "/api/sessions/demo-2/upload",
            files={"file": ("sales.csv", csv_bytes, "text/csv")},
        )
        assert up.status_code == 200

        amb_resp = client.post(
            "/api/sessions/demo-2/ask",
            json={"question": "This is vague"},
        )
        assert amb_resp.status_code == 200
        body = amb_resp.json()
        assert body["intent"] == "ambiguous"
        assert body["attempts"] == 0
    finally:
        settings.sessions_dir = old_dir
        settings.llm_stub_mode = old_stub


def test_invalid_session_id_and_bad_uploads(tmp_path: Path) -> None:
    old_dir = settings.sessions_dir
    old_stub = settings.llm_stub_mode
    settings.sessions_dir = tmp_path
    settings.llm_stub_mode = True
    try:
        bad_char = client.get("/api/sessions/bad!id/tables")
        assert bad_char.status_code == 400

        too_long = client.get(f"/api/sessions/{'a' * 65}/tables")
        assert too_long.status_code == 400

        bad_ext = client.post(
            "/api/sessions/demo-3/upload",
            files={"file": ("notes.txt", b"hello", "text/plain")},
        )
        assert bad_ext.status_code == 400

        bad_xlsx = client.post(
            "/api/sessions/demo-3/upload",
            files={"file": ("broken.xlsx", b"not-a-valid-zip", "application/octet-stream")},
        )
        assert bad_xlsx.status_code == 400
    finally:
        settings.sessions_dir = old_dir
        settings.llm_stub_mode = old_stub


def test_ask_cited_answer_rows_and_reverify_endpoints(tmp_path: Path) -> None:
    old_dir = settings.sessions_dir
    old_stub = settings.llm_stub_mode
    settings.sessions_dir = tmp_path
    settings.llm_stub_mode = True
    try:
        csv_bytes = b"region,revenue\nNorth,100\nWest,250\n"
        up = client.post(
            "/api/sessions/m2-demo/upload",
            files={"file": ("sales.csv", csv_bytes, "text/csv")},
        )
        assert up.status_code == 200

        ask = client.post(
            "/api/sessions/m2-demo/ask",
            json={"question": "What is revenue by region?"},
        )
        assert ask.status_code == 200
        cited = ask.json()["cited_answer"]
        assert cited is not None
        assert cited["source_tags"][0]["tag_id"] == "t1"
        assert cited["claims"][0]["status"] == "verified"

        rows_resp = client.get("/api/sessions/m2-demo/rows?table=sales&rows=3")
        assert rows_resp.status_code == 200
        assert len(rows_resp.json()["rows"]) == 2
        assert "_source_row" in rows_resp.json()["rows"][0]

        bad_rows = client.get("/api/sessions/m2-demo/rows?table=sales&rows=notanint")
        assert bad_rows.status_code == 400

        missing_tbl = client.get("/api/sessions/m2-demo/rows?table=missing_tbl")
        assert missing_tbl.status_code == 400

        cited["claims"][0]["values"] = ["999999"]
        rev_resp = client.post("/api/sessions/m2-demo/reverify", json=cited)
        assert rev_resp.status_code == 200
        assert rev_resp.json()["claims"][0]["status"] == "unverified"

        no_db_resp = client.post("/api/sessions/no-db-session/reverify", json=cited)
        assert no_db_resp.status_code == 400
    finally:
        settings.sessions_dir = old_dir
        settings.llm_stub_mode = old_stub


def test_cors_preflight_allows_configured_origin() -> None:
    resp = client.options(
        "/healthz",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_reverify_handles_python_cited_answer(tmp_path: Path) -> None:
    old_dir = settings.sessions_dir
    settings.sessions_dir = tmp_path
    try:
        csv_bytes = b"region,revenue\nNorth,100\nWest,250\nSouth,400\n"
        up = client.post(
            "/api/sessions/m3-reverify/upload",
            files={"file": ("sales.csv", csv_bytes, "text/csv")},
        )
        assert up.status_code == 200

        payload = {
            "summary": "Median revenue is 250.0.",
            "claims": [
                {
                    "text": "Median revenue is 250.0.",
                    "values": ["250.0"],
                    "tag_ids": ["t1"],
                    "status": "unverified",
                }
            ],
            "source_tags": [
                {
                    "tag_id": "t1",
                    "file": "sales.csv",
                    "sheet": "csv",
                    "columns": [],
                    "excel_cols": [],
                    "source_rows": [],
                    "total_matching_rows": 1,
                    "code_type": "python",
                    "code": "print(250.0)",
                }
            ],
            "table_preview": [{"metric": "revenue", "median": 250.0}],
        }
        ok_resp = client.post("/api/sessions/m3-reverify/reverify", json=payload)
        assert ok_resp.status_code == 200
        assert ok_resp.json()["claims"][0]["status"] == "verified"

        payload["claims"][0]["values"] = ["999999"]
        bad_resp = client.post("/api/sessions/m3-reverify/reverify", json=payload)
        assert bad_resp.status_code == 200
        assert bad_resp.json()["claims"][0]["status"] == "unverified"
    finally:
        settings.sessions_dir = old_dir

