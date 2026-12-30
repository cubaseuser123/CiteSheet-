import type { AskResponse, TableInfo } from "./api";

export type ArtifactTab = "proof" | "sheet" | "sql";

export interface ChatTurn {
  id: string;
  question: string;
  response?: AskResponse;
  error?: string;
  seconds?: number;
  fileName?: string;
}

export interface WorkspaceFile {
  filename: string;
  fileType: string;
  rowCount: number;
  tables: TableInfo[];
}

export interface RecentSession {
  id: string;
  title: string;
  updatedAt: number;
}
