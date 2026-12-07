import type { DocumentRefView, RunView } from "../lib/api-types";
export const REF: DocumentRefView = { system: "mock_clm", document_id: "doc-1", version_id: "v2",
  sha256: "a".repeat(64), byte_size: 1234, file_type: "pdf", pages: 2, hidden_chars: 12,
  hidden_exact: false, tracked_changes: true };
export const RUN: RunView = { run_id: "r1", objective: "Review C-1001", profile: "contract_review",
  source_id: "C-1001", source_version: REF, status: "completed", error: null, acting_user_id: "alice",
  plan_version: 1, created_at: "2026-12-05T12:00:00Z", completed_at: "2026-12-05T12:01:00Z", steps: [] };
