"""Minimal FastAPI server."""

import logging
import zipfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import BaseModel

from backend.agent.graph import run_agent_question
from backend.config import settings, setup_logging
from backend.tools.catalog import list_tables
from backend.tools.ingest import ingest_file

setup_logging()
logger = logging.getLogger(__name__)

app = FastAPI(title="CiteSheet API", version="0.1.0")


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
    return AskResponse(
        intent=result["intent"],
        answer=result["answer"],
        sql_query=result["sql_query"],
        sql_result=result["sql_result"],
        attempts=result["attempts"],
        error_type=result["error_type"],
    )
        




