// M37: document metadata and fixed refusal messages. No document text or file names.
import type { DocumentRefView, ProfileInputs } from "./api-types";

export function inputMode(profile: string, modes: ProfileInputs | null): "source" | "upload" {
  // Compatibility with APIs predating the metadata endpoint: only IT access had a source.
  return modes?.[profile] ?? (profile === "it_access" ? "source" : "upload");
}

export function sourceLabel(profile: string): string {
  return profile === "contract_review" ? "Contract" : profile === "it_access" ? "Ticket" : "Source record";
}

export function referenceRows(ref: DocumentRefView): [string, string][] {
  const rows: [string, string][] = [
    ["System", ref.system], ["Document id", ref.document_id], ["Version id", ref.version_id],
    ["File type", ref.file_type], ["Size", `${ref.byte_size.toLocaleString("en-US")} bytes`],
    ["SHA-256", ref.sha256],
  ];
  if (ref.pages !== null) rows.push(["Pages", String(ref.pages)]);
  return rows;
}

const REFUSALS: Readonly<Record<string, string>> = {
  document_not_found: "No document is linked to this contract. Attach a document, then try again.",
  document_ambiguous: "Several files are linked to this contract. Choose its authoritative document, then try again.",
  document_not_linked: "The chosen document is not linked to this contract. Correct the selection, then try again.",
  document_not_named: "This contract's document is not named. Set its GAWE document id to the contract's file, then try again.",
  document_too_large: "The document exceeds a file, page or unpacked-size limit. Use a supported document or request manual review.",
  document_too_long: "The document contains too much text for automated review. Request manual review.",
  document_type_mismatch: "The document type is unsupported or does not match its contents. Use PDF, Word (.docx), text or Markdown.",
  document_encrypted: "The PDF is encrypted. Supply an unencrypted copy or request manual review.",
  document_has_no_text: "No readable text was found in the PDF. Supply a text-based copy or request manual review.",
  document_has_images: "Images cover too much of the document for reliable text extraction. Request manual review or supply a text-based copy.",
  document_text_too_sparse: "Too little text could be extracted from the PDF. Request manual review or supply a text-based copy.",
  document_timeout: "Document extraction took too long. Request manual review or try another supported copy.",
  document_unreadable: "The document could not be read. Request manual review or supply another supported copy.",
  extraction_busy: "Document extraction is busy. Try again in a few seconds.",
  source_unavailable: "The source system is unavailable. Try again later.",
  source_unreadable: "The source record could not be read. Try again later.",
  source_not_found: "The source record was not found. Check its id.",
  document_changed: "The selected document changed after this run read it. Start a new review.",
  wrong_contract: "This run can act only on the contract it started from.",
};

export function documentRefusal(message: string): string | null {
  const code = message.replace(/^source record unavailable: /, "");
  if (Object.hasOwn(REFUSALS, code)) return REFUSALS[code]!;
  if (message.startsWith("source record unavailable:") || message.startsWith("document_")) {
    return "The source document could not be read. Check the document or request manual review.";
  }
  return null;
}
