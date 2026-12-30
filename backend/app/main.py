"""FastAPI server for CiteSheet (upload, tables, cited /ask, /rows, /reverify)."""

import logging
import zipfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel

from backend.agent.graph import run_agent_question
from backend.agent.state import CitedAnswer
from backend.agent.verify import verify_claims
from backend.config import settings, setup_logging
from backend.tools.catalog import list_tables
from backend.tools.ingest import ingest_file
from backend.tools.sql_tool import fetch_source_rows

setup_logging()
logger = logging.getLogger(__name__)

app = FastAPI(title="CiteSheet API", version="0.2.0")

# Allow configured browser origins (Next.js dev server or deployed UI) to call FastAPI
allowed_origins: list[str] = []
for item in settings.cors_origins.split(","):
    trimmed = item.strip()
    if trimmed != "":
        allowed_origins.append(trimmed)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AskRequest(BaseModel):
    """Request body for asking a question about a session's spreadsheets."""

    question: str


class AskResponse(BaseModel):
    """Structured response returned by /ask."""

    intent: str
    answer: str
    sql_query: str
    sql_result: dict
    attempts: int
    error_type: str
    cited_answer: CitedAnswer | None = None


def validate_session_id(session_id: str) -> None:
    """Allow only letters, digits, '-' and '_' so session paths cannot traverse directories."""
    if len(session_id) == 0 or len(session_id) > 64:
        raise HTTPException(status_code=400, detail="Invalid session_id length")
    for ch in session_id:
        if not (ch.isalnum() or ch in ("-", "_")):
            raise HTTPException(status_code=400, detail="Invalid character in session_id")


def get_session_dir(session_id: str) -> Path:
    """Return the local directory storing one session's uploads, SQLite catalog, and DuckDB."""
    validate_session_id(session_id)
    return settings.sessions_dir / session_id


@app.get("/healthz")
def healthz() -> dict:
    """Simple liveness check."""
    return {"status": "ok"}


@app.post("/api/sessions/{session_id}/upload")
def upload_file(session_id: str, file: UploadFile) -> dict:
    """Save an uploaded CSV or .xlsx file and register its tables in DuckDB + SQLite."""
    session_dir = get_session_dir(session_id)
    uploads_dir = session_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    raw_filename = "upload.csv"
    if file.filename is not None and file.filename.strip() != "":
        raw_filename = Path(file.filename).name

    max_bytes = settings.max_upload_mb * 1024 * 1024
    contents = file.file.read()
    if len(contents) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds {settings.max_upload_mb} MB limit",
        )

    saved_path = uploads_dir / raw_filename
    with open(saved_path, "wb") as f:
        f.write(contents)

    try:
        tables = ingest_file(
            file_path=saved_path,
            db_path=session_dir / "data.duckdb",
            catalog_path=session_dir / "catalog.sqlite",
            max_upload_mb=settings.max_upload_mb,
            max_rows=settings.max_rows,
        )
    except (ValueError, OSError, zipfile.BadZipFile, InvalidFileException) as exc:
        saved_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("Session %s uploaded %s (%s table(s))", session_id, raw_filename, len(tables))
    return {"filename": raw_filename, "tables": tables}


@app.get("/api/sessions/{session_id}/tables")
def get_tables(session_id: str) -> dict:
    """List all spreadsheet tables registered in the session catalog."""
    session_dir = get_session_dir(session_id)
    tables = list_tables(session_dir / "catalog.sqlite")
    return {"tables": tables}


@app.get("/api/sessions/{session_id}/rows")
def get_rows(
    session_id: str,
    table: str = Query(..., min_length=1),
    rows: str = Query(default=""),
) -> dict:
    """Fetch original spreadsheet rows (around cited row IDs or from row 1)."""
    session_dir = get_session_dir(session_id)
    parsed_rows: list[int] = []
    if rows.strip() != "":
        for part in rows.split(","):
            trimmed = part.strip()
            if trimmed == "":
                continue
            try:
                parsed_rows.append(int(trimmed))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="rows must be integers") from exc

    try:
        return fetch_source_rows(
            db_path=session_dir / "data.duckdb",
            catalog_path=session_dir / "catalog.sqlite",
            table_name=table,
            source_rows=parsed_rows,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sessions/{session_id}/ask", response_model=AskResponse)
def ask_question(session_id: str, body: AskRequest) -> AskResponse:
    """Run one natural-language question through the LangGraph agent."""
    question = body.question.strip()
    if question == "":
        raise HTTPException(status_code=400, detail="Question cannot be empty")

    session_dir = get_session_dir(session_id)
    catalog_path = session_dir / "catalog.sqlite"
    if len(list_tables(catalog_path)) == 0:
        raise HTTPException(status_code=400, detail="Upload at least one spreadsheet before asking")

    result = run_agent_question(session_dir, question, settings)
    cited_raw = result.get("cited_answer")
    cited_obj = None
    if cited_raw is not None:
        cited_obj = CitedAnswer.model_validate(cited_raw)

    return AskResponse(
        intent=result["intent"],
        answer=result["answer"],
        sql_query=result["sql_query"],
        sql_result=result["sql_result"],
        attempts=result["attempts"],
        error_type=result["error_type"],
        cited_answer=cited_obj,
    )


@app.post("/api/sessions/{session_id}/reverify", response_model=CitedAnswer)
def reverify_answer(session_id: str, body: CitedAnswer) -> CitedAnswer:
    """Deterministically re-run cited SQL and re-check every claim."""
    session_dir = get_session_dir(session_id)
    db_path = session_dir / "data.duckdb"
    if not db_path.exists():
        raise HTTPException(status_code=400, detail="No session database found")

    python_outputs: dict[str, list[dict]] = {}
    if body.table_preview is not None:
        for tag in body.source_tags:
            if tag.code_type == "python":
                python_outputs[tag.tag_id] = body.table_preview

    checked, _ = verify_claims(
        db_path,
        body.claims,
        body.source_tags,
        python_outputs=python_outputs,
    )
    return CitedAnswer(
        summary=body.summary,
        claims=checked,
        source_tags=body.source_tags,
        table_preview=body.table_preview,
        chart_spec=body.chart_spec,
    )
