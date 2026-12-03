/** What a preview tab needs to know about a file before any renderer exists: which format it is, and where a
 * citation or a reveal points (a printed page, or a slide of a deck). */
import type { OfficeKind } from "./api";

const EXTENSIONS: Record<string, OfficeKind> = { docx: "docx", xlsx: "xlsx", pptx: "pptx", pdf: "pdf" };

export function officeKind(filename: string): OfficeKind | null {
  return EXTENSIONS[filename.toLowerCase().match(/\.([a-z]+)$/)?.[1] ?? ""] ?? null;
}

/** The model pointing at places in a document: page/slide anchors, and optionally the text it quoted there. */
export type OfficeReveal = { seq: number; targets: { at: string; quote?: string }[]; note?: string | null };
