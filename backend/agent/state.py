"""Citation schemas and LangGraph agent state for CiteSheet."""

from typing import Literal, TypedDict

from pydantic import BaseModel


class SourceTag(BaseModel):
    """Exact spreadsheet coordinates and code behind one tool result."""

    tag_id: str
    file: str
    sheet: str
    columns: list[str]
    excel_cols: list[str]
    source_rows: list[int]
    total_matching_rows: int
    code_type: Literal["sql", "python"]
    code: str


class Claim(BaseModel):
    """One factual sentence with explicit values linked to SourceTags."""

    text: str
    values: list[str]
    tag_ids: list[str]
    status: Literal["verified", "revised", "unverified"] = "unverified"


class CitedAnswer(BaseModel):
    """Structured answer payload rendered by the UI and checked by /reverify."""

    summary: str
    claims: list[Claim]
    source_tags: list[SourceTag]
    table_preview: list[dict] | None = None
    chart_spec: dict | None = None


class AgentState(TypedDict):
    """Shared state passed from one LangGraph node to the next."""

    question: str
    catalog_summary: str
    intent: str
    tool_choice: str 
    clarify_message: str
    sql_query: str
    python_code: str 
    sql_result: dict
    python_outputs: dict 
    error: str
    error_type: str
    attempts: int
    answer: str
    source_tags: list[dict]
    claims: list[dict]
    verify_attempts: int
    verify_error: str
    cited_answer: dict | None

