import assert from "node:assert/strict";
import { test } from "node:test";
import { documentRefusal, inputMode, referenceRows, sourceLabel } from "../lib/document-view.ts";
import type { DocumentRefView } from "../lib/api-types";

export const REF: DocumentRefView = { system: "mock_clm", document_id: "doc-1", version_id: "v2",
  sha256: "a".repeat(64), byte_size: 1234, file_type: "pdf", pages: 2, hidden_chars: 12,
  hidden_exact: false, tracked_changes: true };

test("input mode follows server configuration, with the old API defaults", () => {
  assert.equal(inputMode("contract_review", { contract_review: "source" }), "source");
  assert.equal(inputMode("contract_review", { contract_review: "upload" }), "upload");
  assert.equal(inputMode("contract_review", null), "upload");
  assert.equal(inputMode("it_access", null), "source");
  assert.equal(inputMode("other", { other: "source" }), "source");
  assert.equal(sourceLabel("contract_review"), "Contract");
  assert.equal(sourceLabel("it_access"), "Ticket");
  assert.equal(sourceLabel("other"), "Source record");
});

test("reference fields are explicitly selected, never spread or stringified", () => {
  const value = { ...REF, text: "PRIVATE_TEXT", file_name: "PRIVATE_FILENAME" };
  const shown = JSON.stringify(referenceRows(value));
  assert.ok(shown.includes(REF.sha256));
  assert.ok(shown.includes("1,234 bytes"));
  assert.ok(!shown.includes("PRIVATE"));
  assert.ok(!referenceRows({ ...REF, pages: null }).some(([label]) => label === "Pages"));
});

for (const code of ["document_not_found", "document_ambiguous", "document_not_linked", "document_not_named",
  "document_too_large", "document_too_long", "document_type_mismatch", "document_encrypted",
  "document_has_no_text", "document_has_images", "document_text_too_sparse", "document_timeout",
  "document_unreadable", "extraction_busy", "source_unavailable", "source_unreadable",
  "source_not_found", "document_changed", "wrong_contract"]) {
  test(`fixed message for ${code}`, () => {
    const message = documentRefusal(code);
    assert.ok(message && !message.includes(code));
    assert.equal(documentRefusal(`source record unavailable: ${code}`), message);
  });
}

test("unknown source errors cannot echo names or content", () => {
  assert.ok(!documentRefusal("source record unavailable: PRIVATE.docx")!.includes("PRIVATE"));
  assert.ok(!documentRefusal("document_PRIVATE")!.includes("PRIVATE"));
  assert.equal(documentRefusal("__proto__"), null);
  assert.equal(documentRefusal("cancelled"), null);
});
