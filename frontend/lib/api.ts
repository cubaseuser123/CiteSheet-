export interface TableInfo {
  table_id: number;
  filename: string;
  file_type: string;
  sheet_name: string;
  duckdb_name: string;
  row_count: number;
  header_row: number;
}

export interface UploadedTable {
  duckdb_name: string;
  filename: string;
  sheet_name: string;
  row_count: number;
  columns?: unknown[];
}

export interface SqlResult {
  columns?: string[];
  rows?: Record<string, unknown>[];
  row_count?: number;
  sql?: string;
}

export interface AskResponse {
  intent: string;
  answer: string;
  sql_query: string;
  sql_result: SqlResult;
  attempts: number;
  error_type: string;
}

export interface UploadResponse {
  filename: string;
  tables: UploadedTable[];
}

export interface TablesResponse {
  tables: TableInfo[];
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function readError(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail !== "") {
      return body.detail;
    }
    if (body.detail !== undefined) {
      return JSON.stringify(body.detail);
    }
  } catch {
    // fall through to status text
  }
  return res.statusText || `Request failed (${res.status})`;
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url, init);
  } catch {
    throw new ApiError(
      "Cannot reach the CiteSheet API. Is the FastAPI server running on the BACKEND_URL?",
      0,
    );
  }
  if (!res.ok) {
    throw new ApiError(await readError(res), res.status);
  }
  return (await res.json()) as T;
}

function sessionPath(sessionId: string, suffix: string): string {
  return `/api/sessions/${encodeURIComponent(sessionId)}/${suffix}`;
}

export async function getTables(sessionId: string): Promise<TableInfo[]> {
  const data = await request<TablesResponse>(sessionPath(sessionId, "tables"));
  return data.tables;
}

export async function uploadFile(
  sessionId: string,
  file: File,
): Promise<UploadResponse> {
  const form = new FormData();
  form.append("file", file, file.name);
  return request<UploadResponse>(sessionPath(sessionId, "upload"), {
    method: "POST",
    body: form,
  });
}

export async function askQuestion(
  sessionId: string,
  question: string,
): Promise<AskResponse> {
  return request<AskResponse>(sessionPath(sessionId, "ask"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question }),
  });
}

export async function checkHealth(): Promise<boolean> {
  try {
    const res = await fetch("/healthz", { cache: "no-store" });
    return res.ok;
  } catch {
    return false;
  }
}
